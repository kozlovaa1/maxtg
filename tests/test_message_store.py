import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from message_store import FutureSchemaVersionError, MessageStore, SCHEMA_VERSION


class MessageStoreTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "nested" / "message-map.sqlite3"
        self.now = 1000
        self.store = MessageStore(self.db_path, now_ms=lambda: self.now)
        self.store._log_level = "ERROR"
        self.store.initialize()

    def tearDown(self):
        self.temp_dir.cleanup()

    def reserve_active_message(self, revision=100):
        reservation = self.store.reserve_create(
            10,
            "max-1",
            "-10020",
            revision,
            "content-hash",
            "media-hash",
        )
        self.assertTrue(reservation.reserved)
        self.assertTrue(
            self.store.checkpoint_create(
                reservation.operation_id,
                [501],
                editable_message_id=501,
                editable_kind="text",
                telegram_sent_at=900,
                final=True,
            )
        )
        return self.store.get(10, "max-1")

    def test_initialize_and_reopen_are_idempotent(self):
        reopened = MessageStore(self.db_path, now_ms=lambda: self.now)
        reopened._log_level = "ERROR"

        reopened.initialize()

        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(SCHEMA_VERSION, connection.execute("PRAGMA user_version").fetchone()[0])

    def test_v1_database_is_migrated_without_losing_lifecycle_schema(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute("ALTER TABLE message_map DROP COLUMN source_chat_type")
            connection.execute("PRAGMA user_version = 1")

        migrated = MessageStore(self.db_path, now_ms=lambda: self.now)
        migrated._log_level = "ERROR"
        migrated.initialize()

        with closing(sqlite3.connect(self.db_path)) as connection:
            columns = [row[1] for row in connection.execute("PRAGMA table_info(message_map)")]
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        self.assertIn("source_chat_type", columns)
        self.assertEqual(SCHEMA_VERSION, version)

    def test_create_persists_source_chat_type_without_message_content(self):
        reservation = self.store.reserve_create(
            10,
            "max-dialog",
            "-10020",
            100,
            "content-hash",
            "media-hash",
            source_chat_type="dialog",
        )

        record = self.store.get(10, "max-dialog")

        self.assertTrue(reservation.reserved)
        self.assertEqual("DIALOG", record.source_chat_type)

    def test_future_schema_is_rejected_without_wiping_database(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute("PRAGMA user_version = 99")
            connection.execute("CREATE TABLE keep_me (value TEXT)")

        with self.assertRaises(FutureSchemaVersionError):
            self.store.initialize()

        with closing(sqlite3.connect(self.db_path)) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        self.assertIn("keep_me", tables)
        self.assertIn("message_map", tables)

    def test_failed_migration_rolls_back_schema_and_version(self):
        rollback_path = Path(self.temp_dir.name) / "rollback.sqlite3"
        store = MessageStore(rollback_path, now_ms=lambda: self.now)
        store._log_level = "ERROR"

        def fail_after_ddl(connection):
            connection.execute("CREATE TABLE partial_schema (value TEXT)")
            raise RuntimeError("migration failed")

        with mock.patch.object(MessageStore, "_create_schema_v2", side_effect=fail_after_ddl):
            with self.assertRaises(RuntimeError):
                store.initialize()

        with closing(sqlite3.connect(rollback_path)) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            partial_table = connection.execute(
                "SELECT name FROM sqlite_master WHERE name = 'partial_schema'"
            ).fetchone()
        self.assertEqual(0, version)
        self.assertIsNone(partial_table)

    def test_create_checkpoints_preserve_order_across_chunks(self):
        reservation = self.store.reserve_create(
            10, "max-1", "-10020", 100, "content-hash", "media-hash"
        )

        self.assertTrue(self.store.checkpoint_create(reservation.operation_id, [501, 502]))
        self.assertTrue(
            self.store.checkpoint_create(
                reservation.operation_id,
                [503],
                editable_message_id=501,
                editable_kind="caption",
                telegram_sent_at=900,
                final=True,
            )
        )

        record = self.store.get(10, "max-1")
        self.assertEqual((501, 502, 503), record.tg_message_ids)
        self.assertEqual("active", record.sync_state)
        self.assertIsNone(record.pending_chunk)
        self.assertEqual(501, record.editable_tg_message_id)

    def test_duplicate_create_is_not_reserved(self):
        self.reserve_active_message()

        duplicate = self.store.reserve_create(
            10, "max-1", "-10020", 100, "content-hash", "media-hash"
        )

        self.assertEqual("duplicate", duplicate.decision)

    def test_tombstone_prevents_resurrection(self):
        self.reserve_active_message()
        deletion = self.store.reserve_delete(10, "max-1", 120)
        self.assertTrue(self.store.complete_delete(deletion.operation_id))

        replay = self.store.reserve_create(
            10, "max-1", "-10020", 100, "content-hash", "media-hash"
        )

        self.assertEqual("tombstone", replay.decision)

    def test_out_of_order_edit_is_skipped(self):
        self.reserve_active_message(revision=200)

        edit = self.store.reserve_edit(10, "max-1", 150, "new-content", "media-hash")

        self.assertEqual("stale", edit.decision)

    def test_same_revision_with_different_content_is_skipped(self):
        self.reserve_active_message(revision=200)

        edit = self.store.reserve_edit(10, "max-1", 200, "new-content", "media-hash")

        self.assertEqual("stale", edit.decision)

    def test_newer_revision_with_same_fingerprint_advances_without_edit(self):
        self.reserve_active_message(revision=100)

        edit = self.store.reserve_edit(10, "max-1", 120, "content-hash", "media-hash")

        self.assertEqual("duplicate", edit.decision)
        self.assertEqual(120, edit.record.max_revision)

    def test_failed_same_revision_edit_can_be_retried(self):
        self.reserve_active_message(revision=100)
        edit = self.store.reserve_edit(10, "max-1", 120, "new-content", "media-hash")
        self.assertTrue(
            self.store.mark_edit_failed(edit.operation_id, "telegram_500", retry_count=1)
        )
        failed = self.store.get(10, "max-1")
        self.assertEqual("content-hash", failed.content_fingerprint)
        self.assertEqual("new-content", failed.pending_content_fingerprint)

        retry = self.store.reserve_edit(10, "max-1", 120, "new-content", "media-hash")

        self.assertTrue(retry.reserved)

    def test_successful_edit_promotes_pending_fingerprints(self):
        self.reserve_active_message(revision=100)
        edit = self.store.reserve_edit(10, "max-1", 120, "new-content", "media-hash")

        self.assertTrue(self.store.complete_edit(edit.operation_id))

        completed = self.store.get(10, "max-1")
        self.assertEqual("new-content", completed.content_fingerprint)
        self.assertIsNone(completed.pending_content_fingerprint)

    def test_rejected_edit_advances_revision_without_changing_applied_fingerprint(self):
        self.reserve_active_message(revision=100)

        rejected = self.store.record_rejected_edit(
            10, "max-1", 120, "unsupported_media_change"
        )

        self.assertEqual("recorded", rejected.decision)
        self.assertEqual(120, rejected.record.max_revision)
        self.assertEqual("content-hash", rejected.record.content_fingerprint)
        self.assertEqual("edit_unsupported", rejected.record.sync_state)

    def test_edit_without_revision_preserves_last_known_revision(self):
        self.reserve_active_message(revision=100)

        reservation = self.store.reserve_edit(
            10, "max-1", None, "changed-content", "media-hash"
        )

        self.assertTrue(reservation.reserved)
        self.assertEqual(100, reservation.record.max_revision)

    def test_compare_and_set_rejects_stale_operation(self):
        self.reserve_active_message()
        edit = self.store.reserve_edit(10, "max-1", 120, "new-content", "media-hash")

        self.assertFalse(self.store.complete_edit("not-the-operation"))
        self.assertTrue(self.store.complete_edit(edit.operation_id))

    def test_recovery_marks_create_uncertain_and_delete_retryable(self):
        create = self.store.reserve_create(
            10, "max-create", "-10020", 100, "content-hash", "media-hash"
        )
        self.assertTrue(self.store.checkpoint_create(create.operation_id, [601]))
        self.reserve_active_message()
        self.store.reserve_delete(10, "max-1", 120)

        recovered = MessageStore(self.db_path, now_ms=lambda: 2000)
        recovered._log_level = "ERROR"
        counts = recovered.initialize()

        self.assertEqual(1, counts["create"])
        self.assertEqual(1, counts["delete"])
        self.assertEqual("uncertain_create", recovered.get(10, "max-create").sync_state)
        self.assertEqual("delete_failed", recovered.get(10, "max-1").sync_state)
        self.assertEqual(1, len(recovered.list_due_deletes(now_ms=2000)))

    def test_terminal_delete_failure_is_not_due_or_reserved_again(self):
        self.reserve_active_message()
        deletion = self.store.reserve_delete(10, "max-1", 120)
        self.assertTrue(
            self.store.mark_delete_failed(
                deletion.operation_id,
                "message_cannot_be_deleted",
                retry_count=3,
                next_retry_at=None,
            )
        )

        self.assertEqual([], self.store.list_due_deletes(now_ms=5000))
        replay = self.store.reserve_delete(10, "max-1", 120)
        self.assertEqual("terminal", replay.decision)
        retry = self.store.reserve_delete_retry(10, "max-1")
        self.assertEqual("terminal", retry.decision)

    def test_scheduled_delete_retry_only_reserves_when_due(self):
        self.reserve_active_message()
        deletion = self.store.reserve_delete(10, "max-1", 120)
        self.assertTrue(
            self.store.mark_delete_failed(
                deletion.operation_id,
                "telegram_500",
                retry_count=3,
                next_retry_at=2000,
            )
        )

        early = self.store.reserve_delete_retry(10, "max-1")
        self.assertEqual("retry_scheduled", early.decision)
        self.now = 2000
        due = self.store.reserve_delete_retry(10, "max-1")
        self.assertTrue(due.reserved)
        self.assertEqual(3, due.record.retry_count)

    def test_connections_can_be_used_from_different_threads(self):
        self.reserve_active_message()
        results = []

        thread = threading.Thread(target=lambda: results.append(self.store.get(10, "max-1")))
        thread.start()
        thread.join()

        self.assertEqual("max-1", results[0].max_message_id)

    def test_schema_and_values_do_not_store_message_content(self):
        secret_text = "private message body"
        reservation = self.store.reserve_create(
            10, "max-secret", "-10020", 100, "sha256-only", "media-hash"
        )
        self.store.mark_create_failed(reservation.operation_id, secret_text)

        with closing(sqlite3.connect(self.db_path)) as connection:
            columns = [row[1] for row in connection.execute("PRAGMA table_info(message_map)")]
            stored = connection.execute(
                "SELECT last_error_code, content_fingerprint FROM message_map "
                "WHERE max_message_id = 'max-secret'"
            ).fetchone()

        self.assertNotIn("text", columns)
        self.assertNotIn("caption", columns)
        self.assertIn("source_chat_type", columns)
        self.assertEqual("unclassified_error", stored[0])
        self.assertNotIn(secret_text, json.dumps(stored))


if __name__ == "__main__":
    unittest.main()
