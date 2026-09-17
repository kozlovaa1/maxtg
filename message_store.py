from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Callable
from uuid import uuid4


SCHEMA_VERSION = 2
_ERROR_CODE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_SOURCE_CHAT_TYPES = frozenset(("DIALOG", "CHAT", "CHANNEL", "UNKNOWN"))


class MessageStoreError(RuntimeError):
    pass


class FutureSchemaVersionError(MessageStoreError):
    pass


class StoreCorruptionError(MessageStoreError):
    pass


@dataclass(frozen=True)
class MessageRecord:
    max_chat_id: int
    max_message_id: str
    tg_chat_id: str
    tg_message_ids: tuple[int, ...]
    editable_tg_message_id: int | None
    editable_kind: str | None
    telegram_sent_at: int | None
    max_revision: int | None
    content_fingerprint: str | None
    media_fingerprint: str | None
    source_chat_type: str
    pending_content_fingerprint: str | None
    pending_media_fingerprint: str | None
    source_state: str
    sync_state: str
    pending_action: str | None
    pending_chunk: int | None
    operation_id: str | None
    retry_count: int
    next_retry_at: int | None
    last_error_code: str | None
    created_at: int
    updated_at: int


@dataclass(frozen=True)
class Reservation:
    decision: str
    operation_id: str | None
    record: MessageRecord | None

    @property
    def reserved(self):
        return self.decision == "reserved"


class MessageStore:
    _LOG_LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40}

    def __init__(self, path: str | os.PathLike[str], now_ms: Callable[[], int] | None = None):
        self.path = str(path)
        if self.path == ":memory:":
            raise ValueError(":memory: is incompatible with per-operation SQLite connections")
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        configured_log_level = os.getenv("LOG_LEVEL", "INFO").upper()
        self._log_level = configured_log_level if configured_log_level in self._LOG_LEVELS else "INFO"
        self._bot_name = os.getenv("BOT_NAME", os.getenv("HOSTNAME", "maxtg"))

    def _log(self, level: str, event: str, **metadata):
        level = level.upper()
        if self._LOG_LEVELS.get(level, 20) < self._LOG_LEVELS[self._log_level]:
            return
        details = " ".join(f"{key}={value}" for key, value in sorted(metadata.items()))
        suffix = f" {details}" if details else ""
        print(
            f"[{self._bot_name}] level={level} component=message_store event={event}{suffix}",
            flush=True,
        )

    def _log_sqlite_error(self, event, error):
        self._log(
            "ERROR",
            event,
            error_class=error.__class__.__name__,
            error_code=getattr(error, "sqlite_errorname", "sqlite_error"),
        )

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def initialize(self):
        parent = Path(self.path).expanduser().resolve().parent
        parent.mkdir(parents=True, exist_ok=True)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            current_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if current_version > SCHEMA_VERSION:
                raise FutureSchemaVersionError(
                    f"message store schema {current_version} is newer than supported {SCHEMA_VERSION}"
                )
            if current_version == 0:
                self._create_schema_v2(connection)
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            elif current_version == 1:
                self._migrate_v1_to_v2(connection)
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            connection.commit()
        except sqlite3.Error as error:
            connection.rollback()
            self._log_sqlite_error("initialize_failed", error)
            raise
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

        recovered = self.recover_stale_operations()
        self._log(
            "INFO",
            "initialized",
            path=self.path,
            recovered_create=recovered["create"],
            recovered_delete=recovered["delete"],
            recovered_edit=recovered["edit"],
            schema=SCHEMA_VERSION,
        )
        return recovered

    @staticmethod
    def _create_schema_v2(connection):
        connection.execute(
            """
            CREATE TABLE message_map (
                max_chat_id INTEGER NOT NULL,
                max_message_id TEXT NOT NULL,
                tg_chat_id TEXT NOT NULL,
                tg_message_ids_json TEXT NOT NULL DEFAULT '[]',
                editable_tg_message_id INTEGER,
                editable_kind TEXT CHECK (editable_kind IS NULL OR editable_kind IN ('text', 'caption')),
                telegram_sent_at INTEGER,
                max_revision INTEGER,
                content_fingerprint TEXT,
                media_fingerprint TEXT,
                source_chat_type TEXT NOT NULL DEFAULT 'UNKNOWN',
                pending_content_fingerprint TEXT,
                pending_media_fingerprint TEXT,
                source_state TEXT NOT NULL,
                sync_state TEXT NOT NULL,
                pending_action TEXT,
                pending_chunk INTEGER,
                operation_id TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0,
                next_retry_at INTEGER,
                last_error_code TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (max_chat_id, max_message_id)
            )
            """
        )
        connection.execute(
            "CREATE INDEX message_map_due_delete_idx "
            "ON message_map(source_state, sync_state, next_retry_at)"
        )

    @staticmethod
    def _migrate_v1_to_v2(connection):
        connection.execute(
            "ALTER TABLE message_map "
            "ADD COLUMN source_chat_type TEXT NOT NULL DEFAULT 'UNKNOWN'"
        )

    @staticmethod
    def _normalize_message_id(max_message_id):
        if max_message_id is None:
            raise ValueError("max_message_id is required")
        return str(max_message_id)

    @staticmethod
    def _normalize_revision(revision):
        return int(revision) if revision is not None else None

    @staticmethod
    def _safe_error_code(error_code):
        if error_code is None:
            return None
        error_code = str(error_code)
        return error_code if _ERROR_CODE_RE.fullmatch(error_code) else "unclassified_error"

    @staticmethod
    def _decode_message_ids(raw_value):
        try:
            decoded = json.loads(raw_value)
        except (TypeError, json.JSONDecodeError) as error:
            raise StoreCorruptionError("invalid tg_message_ids_json") from error
        if not isinstance(decoded, list) or any(
            isinstance(value, bool) or not isinstance(value, int) for value in decoded
        ):
            raise StoreCorruptionError("tg_message_ids_json must contain integer IDs")
        return tuple(decoded)

    @classmethod
    def _row_to_record(cls, row):
        if row is None:
            return None
        return MessageRecord(
            max_chat_id=row["max_chat_id"],
            max_message_id=row["max_message_id"],
            tg_chat_id=row["tg_chat_id"],
            tg_message_ids=cls._decode_message_ids(row["tg_message_ids_json"]),
            editable_tg_message_id=row["editable_tg_message_id"],
            editable_kind=row["editable_kind"],
            telegram_sent_at=row["telegram_sent_at"],
            max_revision=row["max_revision"],
            content_fingerprint=row["content_fingerprint"],
            media_fingerprint=row["media_fingerprint"],
            source_chat_type=row["source_chat_type"],
            pending_content_fingerprint=row["pending_content_fingerprint"],
            pending_media_fingerprint=row["pending_media_fingerprint"],
            source_state=row["source_state"],
            sync_state=row["sync_state"],
            pending_action=row["pending_action"],
            pending_chunk=row["pending_chunk"],
            operation_id=row["operation_id"],
            retry_count=row["retry_count"],
            next_retry_at=row["next_retry_at"],
            last_error_code=row["last_error_code"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def get(self, max_chat_id: int, max_message_id):
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM message_map WHERE max_chat_id = ? AND max_message_id = ?",
                (int(max_chat_id), self._normalize_message_id(max_message_id)),
            ).fetchone()
            return self._row_to_record(row)
        except sqlite3.Error as error:
            self._log_sqlite_error("read_failed", error)
            raise
        finally:
            connection.close()

    def _transaction(self, callback):
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            result = callback(connection)
            connection.commit()
            return result
        except sqlite3.Error as error:
            connection.rollback()
            self._log_sqlite_error("transaction_failed", error)
            raise
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def reserve_create(
        self,
        max_chat_id: int,
        max_message_id,
        tg_chat_id,
        revision,
        content_fingerprint,
        media_fingerprint,
        source_chat_type="UNKNOWN",
    ):
        max_chat_id = int(max_chat_id)
        max_message_id = self._normalize_message_id(max_message_id)
        revision = self._normalize_revision(revision)
        source_chat_type = str(source_chat_type).upper()
        if source_chat_type not in _SOURCE_CHAT_TYPES:
            source_chat_type = "UNKNOWN"
        now = self._now_ms()

        def reserve(connection):
            row = connection.execute(
                "SELECT * FROM message_map WHERE max_chat_id = ? AND max_message_id = ?",
                (max_chat_id, max_message_id),
            ).fetchone()
            record = self._row_to_record(row)
            if record is not None:
                if record.source_state == "deleted":
                    return Reservation("tombstone", None, record)
                if (
                    revision is not None
                    and record.max_revision is not None
                    and revision < record.max_revision
                ):
                    return Reservation("stale", None, record)
                if record.sync_state != "create_failed":
                    return Reservation("duplicate", None, record)

            operation_id = str(uuid4())
            if record is None:
                connection.execute(
                    """
                    INSERT INTO message_map (
                        max_chat_id, max_message_id, tg_chat_id, tg_message_ids_json,
                        max_revision, content_fingerprint, media_fingerprint, source_chat_type,
                        source_state, sync_state, pending_action, pending_chunk,
                        operation_id, retry_count, created_at, updated_at
                    ) VALUES (?, ?, ?, '[]', ?, ?, ?, ?, 'present', 'creating', 'create', 0, ?, 0, ?, ?)
                    """,
                    (
                        max_chat_id,
                        max_message_id,
                        str(tg_chat_id),
                        revision,
                        content_fingerprint,
                        media_fingerprint,
                        source_chat_type,
                        operation_id,
                        now,
                        now,
                    ),
                )
            else:
                connection.execute(
                    """
                    UPDATE message_map
                    SET sync_state = 'creating', pending_action = 'create', pending_chunk = 0,
                        operation_id = ?, retry_count = retry_count + 1,
                        next_retry_at = NULL, last_error_code = NULL, updated_at = ?
                    WHERE max_chat_id = ? AND max_message_id = ?
                    """,
                    (operation_id, now, max_chat_id, max_message_id),
                )
            reserved_row = connection.execute(
                "SELECT * FROM message_map WHERE max_chat_id = ? AND max_message_id = ?",
                (max_chat_id, max_message_id),
            ).fetchone()
            return Reservation("reserved", operation_id, self._row_to_record(reserved_row))

        result = self._transaction(reserve)
        self._log(
            "DEBUG",
            "create_reserved",
            chat_id=max_chat_id,
            decision=result.decision,
            message_id=max_message_id,
        )
        return result

    def checkpoint_create(
        self,
        operation_id: str,
        message_ids,
        editable_message_id=None,
        editable_kind=None,
        telegram_sent_at=None,
        final=False,
    ):
        message_ids = tuple(int(value) for value in message_ids)
        if editable_kind not in (None, "text", "caption"):
            raise ValueError("editable_kind must be text, caption, or None")
        now = self._now_ms()

        def checkpoint(connection):
            row = connection.execute(
                "SELECT * FROM message_map WHERE operation_id = ? AND pending_action = 'create'",
                (operation_id,),
            ).fetchone()
            record = self._row_to_record(row)
            if record is None:
                return False
            ordered_ids = list(record.tg_message_ids)
            for message_id in message_ids:
                if message_id not in ordered_ids:
                    ordered_ids.append(message_id)
            next_state = "active" if final else "partial_create"
            next_action = None if final else "create"
            next_chunk = None if final else record.pending_chunk + 1
            next_operation = None if final else operation_id
            cursor = connection.execute(
                """
                UPDATE message_map
                SET tg_message_ids_json = ?, editable_tg_message_id = COALESCE(?, editable_tg_message_id),
                    editable_kind = COALESCE(?, editable_kind),
                    telegram_sent_at = COALESCE(telegram_sent_at, ?),
                    sync_state = ?, pending_action = ?, pending_chunk = ?,
                    operation_id = ?, last_error_code = NULL, updated_at = ?
                WHERE max_chat_id = ? AND max_message_id = ? AND operation_id = ?
                """,
                (
                    json.dumps(ordered_ids, separators=(",", ":")),
                    editable_message_id,
                    editable_kind,
                    telegram_sent_at,
                    next_state,
                    next_action,
                    next_chunk,
                    next_operation,
                    now,
                    record.max_chat_id,
                    record.max_message_id,
                    operation_id,
                ),
            )
            return cursor.rowcount == 1

        completed = self._transaction(checkpoint)
        self._log(
            "DEBUG",
            "create_checkpointed",
            final=final,
            ids=len(message_ids),
            success=completed,
        )
        return completed

    def mark_create_uncertain(self, operation_id: str, error_code):
        return self._complete_operation(
            operation_id,
            "create",
            "uncertain_create",
            error_code=error_code,
        )

    def mark_create_failed(self, operation_id: str, error_code):
        return self._complete_operation(
            operation_id,
            "create",
            "create_failed",
            error_code=error_code,
        )

    def reserve_edit(
        self,
        max_chat_id: int,
        max_message_id,
        revision,
        content_fingerprint,
        media_fingerprint,
    ):
        max_chat_id = int(max_chat_id)
        max_message_id = self._normalize_message_id(max_message_id)
        revision = self._normalize_revision(revision)
        now = self._now_ms()

        def reserve(connection):
            row = connection.execute(
                "SELECT * FROM message_map WHERE max_chat_id = ? AND max_message_id = ?",
                (max_chat_id, max_message_id),
            ).fetchone()
            record = self._row_to_record(row)
            if record is None:
                return Reservation("missing", None, None)
            if record.source_state == "deleted":
                return Reservation("tombstone", None, record)
            if (
                revision is not None
                and record.max_revision is not None
                and revision < record.max_revision
            ):
                return Reservation("stale", None, record)
            same_applied_fingerprint = (
                content_fingerprint == record.content_fingerprint
                and media_fingerprint == record.media_fingerprint
            )
            same_pending_fingerprint = (
                content_fingerprint == record.pending_content_fingerprint
                and media_fingerprint == record.pending_media_fingerprint
            )
            same_revision = revision is not None and revision == record.max_revision
            retry_failed_revision = (
                same_revision and same_pending_fingerprint and record.sync_state == "edit_failed"
            )
            if same_revision and not retry_failed_revision:
                decision = "duplicate" if same_applied_fingerprint else "stale"
                return Reservation(decision, None, record)
            if same_applied_fingerprint:
                if revision is not None:
                    connection.execute(
                        "UPDATE message_map SET max_revision = ?, sync_state = 'active', "
                        "pending_action = NULL, pending_chunk = NULL, operation_id = NULL, "
                        "pending_content_fingerprint = NULL, pending_media_fingerprint = NULL, "
                        "next_retry_at = NULL, last_error_code = NULL, updated_at = ? "
                        "WHERE max_chat_id = ? AND max_message_id = ?",
                        (revision, now, max_chat_id, max_message_id),
                    )
                    row = connection.execute(
                        "SELECT * FROM message_map WHERE max_chat_id = ? AND max_message_id = ?",
                        (max_chat_id, max_message_id),
                    ).fetchone()
                    record = self._row_to_record(row)
                return Reservation("duplicate", None, record)
            if record.sync_state in ("creating", "partial_create", "uncertain_create"):
                return Reservation("create_not_confirmed", None, record)

            operation_id = str(uuid4())
            next_revision = record.max_revision if revision is None else revision
            next_retry_count = record.retry_count if same_revision else 0
            connection.execute(
                """
                UPDATE message_map
                SET max_revision = ?, pending_content_fingerprint = ?,
                    pending_media_fingerprint = ?,
                    sync_state = 'editing', pending_action = 'edit', pending_chunk = NULL,
                    operation_id = ?, retry_count = ?, next_retry_at = NULL,
                    last_error_code = NULL,
                    updated_at = ?
                WHERE max_chat_id = ? AND max_message_id = ?
                """,
                (
                    next_revision,
                    content_fingerprint,
                    media_fingerprint,
                    operation_id,
                    next_retry_count,
                    now,
                    max_chat_id,
                    max_message_id,
                ),
            )
            updated = connection.execute(
                "SELECT * FROM message_map WHERE max_chat_id = ? AND max_message_id = ?",
                (max_chat_id, max_message_id),
            ).fetchone()
            return Reservation("reserved", operation_id, self._row_to_record(updated))

        return self._transaction(reserve)

    def complete_edit(self, operation_id: str):
        now = self._now_ms()

        def complete(connection):
            cursor = connection.execute(
                """
                UPDATE message_map
                SET content_fingerprint = pending_content_fingerprint,
                    media_fingerprint = pending_media_fingerprint,
                    pending_content_fingerprint = NULL, pending_media_fingerprint = NULL,
                    sync_state = 'active', pending_action = NULL, pending_chunk = NULL,
                    operation_id = NULL, retry_count = 0, next_retry_at = NULL,
                    last_error_code = NULL, updated_at = ?
                WHERE operation_id = ? AND pending_action = 'edit'
                """,
                (now, operation_id),
            )
            return cursor.rowcount == 1

        return self._transaction(complete)

    def record_rejected_edit(self, max_chat_id: int, max_message_id, revision, error_code):
        max_chat_id = int(max_chat_id)
        max_message_id = self._normalize_message_id(max_message_id)
        revision = self._normalize_revision(revision)
        safe_error_code = self._safe_error_code(error_code)
        now = self._now_ms()

        def reject(connection):
            row = connection.execute(
                "SELECT * FROM message_map WHERE max_chat_id = ? AND max_message_id = ?",
                (max_chat_id, max_message_id),
            ).fetchone()
            record = self._row_to_record(row)
            if record is None:
                return Reservation("missing", None, None)
            if record.source_state == "deleted":
                return Reservation("tombstone", None, record)
            if (
                revision is not None
                and record.max_revision is not None
                and revision <= record.max_revision
            ):
                return Reservation("stale", None, record)
            next_revision = record.max_revision if revision is None else revision
            connection.execute(
                """
                UPDATE message_map
                SET max_revision = ?, sync_state = 'edit_unsupported',
                    pending_action = NULL, pending_chunk = NULL, operation_id = NULL,
                    pending_content_fingerprint = NULL, pending_media_fingerprint = NULL,
                    next_retry_at = NULL, last_error_code = ?, updated_at = ?
                WHERE max_chat_id = ? AND max_message_id = ?
                """,
                (next_revision, safe_error_code, now, max_chat_id, max_message_id),
            )
            updated = connection.execute(
                "SELECT * FROM message_map WHERE max_chat_id = ? AND max_message_id = ?",
                (max_chat_id, max_message_id),
            ).fetchone()
            return Reservation("recorded", None, self._row_to_record(updated))

        return self._transaction(reject)

    def mark_edit_failed(self, operation_id: str, error_code, retry_count=0, next_retry_at=None):
        return self._complete_operation(
            operation_id,
            "edit",
            "edit_failed",
            error_code=error_code,
            retry_count=retry_count,
            next_retry_at=next_retry_at,
        )

    def reserve_delete(self, max_chat_id: int, max_message_id, revision):
        max_chat_id = int(max_chat_id)
        max_message_id = self._normalize_message_id(max_message_id)
        revision = self._normalize_revision(revision)
        now = self._now_ms()

        def reserve(connection):
            row = connection.execute(
                "SELECT * FROM message_map WHERE max_chat_id = ? AND max_message_id = ?",
                (max_chat_id, max_message_id),
            ).fetchone()
            record = self._row_to_record(row)
            if record is None:
                return Reservation("missing", None, None)
            if record.sync_state == "deleted":
                return Reservation("duplicate", None, record)
            if record.sync_state == "deleting" and record.operation_id:
                return Reservation("duplicate", None, record)
            if (
                revision is not None
                and record.max_revision is not None
                and revision < record.max_revision
            ):
                return Reservation("stale", None, record)
            if record.source_state == "deleted" and record.sync_state == "delete_failed":
                if record.next_retry_at is None:
                    return Reservation("terminal", None, record)
                if record.next_retry_at > now:
                    return Reservation("retry_scheduled", None, record)
            operation_id = str(uuid4())
            next_revision = record.max_revision
            if revision is not None and (next_revision is None or revision > next_revision):
                next_revision = revision
            next_retry_count = record.retry_count if record.source_state == "deleted" else 0
            connection.execute(
                """
                UPDATE message_map
                SET max_revision = ?, source_state = 'deleted', sync_state = 'deleting',
                    pending_action = 'delete', pending_chunk = NULL, operation_id = ?,
                    pending_content_fingerprint = NULL, pending_media_fingerprint = NULL,
                    retry_count = ?, next_retry_at = NULL, last_error_code = NULL,
                    updated_at = ?
                WHERE max_chat_id = ? AND max_message_id = ?
                """,
                (
                    next_revision,
                    operation_id,
                    next_retry_count,
                    now,
                    max_chat_id,
                    max_message_id,
                ),
            )
            updated = connection.execute(
                "SELECT * FROM message_map WHERE max_chat_id = ? AND max_message_id = ?",
                (max_chat_id, max_message_id),
            ).fetchone()
            return Reservation("reserved", operation_id, self._row_to_record(updated))

        return self._transaction(reserve)

    def reserve_delete_retry(self, max_chat_id: int, max_message_id):
        max_chat_id = int(max_chat_id)
        max_message_id = self._normalize_message_id(max_message_id)
        now = self._now_ms()

        def reserve(connection):
            row = connection.execute(
                "SELECT * FROM message_map WHERE max_chat_id = ? AND max_message_id = ?",
                (max_chat_id, max_message_id),
            ).fetchone()
            record = self._row_to_record(row)
            if record is None or record.source_state != "deleted":
                return Reservation("missing", None, record)
            if record.sync_state == "deleted":
                return Reservation("duplicate", None, record)
            if record.sync_state != "delete_failed":
                return Reservation("not_retryable", None, record)
            if record.next_retry_at is None:
                return Reservation("terminal", None, record)
            if record.next_retry_at > now:
                return Reservation("retry_scheduled", None, record)
            operation_id = str(uuid4())
            connection.execute(
                """
                UPDATE message_map
                SET sync_state = 'deleting', pending_action = 'delete', operation_id = ?,
                    next_retry_at = NULL, last_error_code = NULL, updated_at = ?
                WHERE max_chat_id = ? AND max_message_id = ?
                """,
                (operation_id, now, max_chat_id, max_message_id),
            )
            updated = connection.execute(
                "SELECT * FROM message_map WHERE max_chat_id = ? AND max_message_id = ?",
                (max_chat_id, max_message_id),
            ).fetchone()
            return Reservation("reserved", operation_id, self._row_to_record(updated))

        return self._transaction(reserve)

    def complete_delete(self, operation_id: str):
        return self._complete_operation(operation_id, "delete", "deleted", retry_count=0)

    def mark_delete_failed(self, operation_id: str, error_code, retry_count=0, next_retry_at=None):
        return self._complete_operation(
            operation_id,
            "delete",
            "delete_failed",
            error_code=error_code,
            retry_count=retry_count,
            next_retry_at=next_retry_at,
        )

    def _complete_operation(
        self,
        operation_id,
        expected_action,
        sync_state,
        error_code=None,
        retry_count=None,
        next_retry_at=None,
    ):
        now = self._now_ms()
        safe_error_code = self._safe_error_code(error_code)

        def complete(connection):
            cursor = connection.execute(
                """
                UPDATE message_map
                SET sync_state = ?, pending_action = NULL, pending_chunk = NULL,
                    operation_id = NULL, retry_count = COALESCE(?, retry_count),
                    next_retry_at = ?, last_error_code = ?, updated_at = ?
                WHERE operation_id = ? AND pending_action = ?
                """,
                (
                    sync_state,
                    retry_count,
                    next_retry_at,
                    safe_error_code,
                    now,
                    operation_id,
                    expected_action,
                ),
            )
            return cursor.rowcount == 1

        result = self._transaction(complete)
        self._log(
            "DEBUG",
            "operation_completed",
            action=expected_action,
            state=sync_state,
            success=result,
        )
        return result

    def list_due_deletes(self, now_ms=None, limit=100):
        now_ms = self._now_ms() if now_ms is None else int(now_ms)
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT * FROM message_map
                WHERE source_state = 'deleted'
                  AND sync_state = 'delete_failed'
                  AND next_retry_at IS NOT NULL
                  AND next_retry_at <= ?
                ORDER BY COALESCE(next_retry_at, 0), updated_at
                LIMIT ?
                """,
                (now_ms, int(limit)),
            ).fetchall()
            return [self._row_to_record(row) for row in rows]
        except sqlite3.Error as error:
            self._log_sqlite_error("due_delete_read_failed", error)
            raise
        finally:
            connection.close()

    def recover_stale_operations(self):
        now = self._now_ms()

        def recover(connection):
            create_cursor = connection.execute(
                """
                UPDATE message_map
                SET sync_state = 'uncertain_create', pending_action = NULL,
                    operation_id = NULL, last_error_code = 'interrupted_create', updated_at = ?
                WHERE pending_action = 'create' AND operation_id IS NOT NULL
                """,
                (now,),
            )
            edit_cursor = connection.execute(
                """
                UPDATE message_map
                SET sync_state = 'edit_failed', pending_action = NULL,
                    operation_id = NULL, last_error_code = 'interrupted_edit', updated_at = ?
                WHERE pending_action = 'edit' AND operation_id IS NOT NULL
                """,
                (now,),
            )
            delete_cursor = connection.execute(
                """
                UPDATE message_map
                SET sync_state = 'delete_failed', pending_action = NULL,
                    operation_id = NULL, next_retry_at = ?,
                    last_error_code = 'interrupted_delete', updated_at = ?
                WHERE pending_action = 'delete' AND operation_id IS NOT NULL
                """,
                (now, now),
            )
            return {
                "create": create_cursor.rowcount,
                "edit": edit_cursor.rowcount,
                "delete": delete_cursor.rowcount,
            }

        return self._transaction(recover)
