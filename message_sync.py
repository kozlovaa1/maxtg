from __future__ import annotations

from dataclasses import dataclass
from functools import partial
import hashlib
from html import escape
import json
import os
import threading
import time
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

from classes import downloadable_attachment_reference
from telegram import (
    TELEGRAM_PHOTO_LIMIT,
    TELEGRAM_UPLOAD_LIMIT,
    TelegramReceipt,
    TelegramUpload,
    delete_telegram_messages,
    edit_telegram_caption,
    edit_telegram_text,
    fits_telegram_message,
    get_telegram_chat_type,
    iter_send_to_telegram,
)


@dataclass(frozen=True)
class RenderedMessage:
    html: str
    attachments: tuple[dict, ...]
    content_fingerprint: str
    media_fingerprint: str
    has_source_content: bool
    legacy_media_fingerprint: str | None = None
    forwarded_source: tuple[int, str] | None = None


@dataclass(frozen=True)
class SyncResult:
    event_type: str
    action: str
    sync_state: str
    mapping_found: bool
    tg_parts: int = 0
    tg_route: str = "not_applicable"
    error_code: str | None = None


@dataclass(frozen=True)
class _StoredDeleteEvent:
    chat_id: int
    message_id: str
    revision: int | None
    event_type: str = "removed"


def classify_telegram_failure(receipt: TelegramReceipt) -> str:
    if receipt.ok or receipt.error_code in ("message_not_found", "message_not_modified"):
        return "converged"
    error_code = receipt.error_code or ""
    if receipt.error_kind == "transport" or receipt.ambiguous:
        return "transient"
    if error_code == "telegram_429":
        return "transient"
    if error_code.startswith("telegram_5") or error_code.startswith("http_5"):
        return "transient"
    return "permanent"


def _contact_name(user):
    if not user:
        return "MAX канал"
    if user.contact.names:
        return user.contact.names[0].name
    return str(user.contact.id)


def _same_contact_id(left, right) -> bool:
    return left is not None and right is not None and str(left) == str(right)


def _dialog_header(client, message, sender_name: str) -> str:
    me = getattr(client, "me", None)
    if not me:
        return sender_name

    me_id = getattr(getattr(me, "contact", None), "id", None)
    if not _same_contact_id(getattr(message, "sender", None), me_id):
        return f"От: {sender_name} → Кому: {_contact_name(me)}"

    chat_id = getattr(getattr(message, "chat", None), "id", None)
    if chat_id is None:
        return sender_name

    peer_names = getattr(client, "_dialog_peer_names", None)
    if not isinstance(peer_names, dict):
        peer_names = {}
        client._dialog_peer_names = peer_names
    peer_name = peer_names.get(chat_id)
    if peer_name is None:
        try:
            peer_name = _contact_name(client.get_user(chat_id=chat_id, _f=1))
        except Exception:
            return sender_name
        peer_names[chat_id] = peer_name
    return f"От: {sender_name} → Кому: {peer_name}"


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _photo_identity(attachment: dict) -> dict:
    identity = {"_type": attachment.get("_type")}
    for key in ("photoId", "photoToken", "token"):
        value = attachment.get(key)
        if value not in (None, "", 0):
            identity[key] = value
            return identity

    base_url = attachment.get("baseUrl")
    if base_url:
        parsed = urlsplit(str(base_url))
        identity["baseUrl"] = urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, "", "")
        )
        return identity
    return attachment


def _media_fingerprint(attachments, *, legacy=False):
    identities = []
    for attachment in attachments:
        kind = attachment.get("_type")
        reference = downloadable_attachment_reference(attachment) if not legacy else None
        if kind == "PHOTO":
            identity = _photo_identity(attachment)
        elif reference:
            resolved_kind, id_field, media_id = reference
            identity = {"_type": resolved_kind, id_field: media_id}
        else:
            identity = attachment
        identities.append(identity)
    return _fingerprint(json.dumps(
        identities, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
    ))


def render_max_message(client, message, chat_type="UNKNOWN") -> RenderedMessage:
    message_text = message.text or ""
    message_attachments = list(message.attaches or [])
    name = _contact_name(message.user)
    forwarded_header = ""
    forwarded_source = None
    link = message.kwargs.get("link") if isinstance(message.kwargs, dict) else None
    if isinstance(link, dict) and link.get("type") == "FORWARD":
        forwarded_message = link.get("message")
        forwarded_message = forwarded_message if isinstance(forwarded_message, dict) else {}
        message_text = forwarded_message.get("text", message_text) or ""
        message_attachments = forwarded_message.get("attaches", message_attachments) or []
        source_chat_id = link.get("chatId", forwarded_message.get("chatId"))
        source_message_id = forwarded_message.get("id")
        if ("attaches" in forwarded_message and type(source_chat_id) is int
                and type(source_message_id) in (str, int)):
            forwarded_source = (source_chat_id, str(source_message_id))
        forwarded_name = "MAX канал"
        forwarded_sender = forwarded_message.get("sender")
        if forwarded_sender:
            try:
                forwarded_name = _contact_name(client.get_user(id=forwarded_sender, _f=1))
            except Exception:
                forwarded_name = "MAX канал"
        forwarded_header = f"\n(Переслано: {forwarded_name})"

    if chat_type == "DIALOG":
        name = _dialog_header(client, message, name + forwarded_header)
        forwarded_header = ""

    has_source_content = bool(message_text or message_attachments)
    body = f"\n{message_text}" if message_text else ""
    rendered_html = f"<b>{name}{forwarded_header}</b>{body}"
    if chat_type != "DIALOG":
        chat_id = getattr(getattr(message, "chat", None), "id", None)
        get_title = getattr(client, "get_cached_chat_title", None)
        title = get_title(chat_id) if get_title is not None else None
        if title:
            with_title = f"<b>{name} · {escape(title)}{forwarded_header}</b>{body}"
            if fits_telegram_message(with_title, message_attachments):
                rendered_html = with_title
    return RenderedMessage(
        html=rendered_html,
        attachments=tuple(message_attachments),
        content_fingerprint=_fingerprint(rendered_html),
        media_fingerprint=_media_fingerprint(message_attachments),
        has_source_content=has_source_content,
        legacy_media_fingerprint=_media_fingerprint(message_attachments, legacy=True),
        forwarded_source=forwarded_source,
    )


class MessageSynchronizer:
    _LOG_LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40}
    _MAX_INLINE_ATTEMPTS = 3
    _MAX_INLINE_DELAY_SECONDS = 5
    _MAX_SCHEDULE_DELAY_SECONDS = 3600
    _DELETE_WINDOW_MS = 48 * 60 * 60 * 1000
    _ALERT_COOLDOWN_MS = 5 * 60 * 1000

    def __init__(
        self,
        store,
        bot_token: str,
        resolve_target: Callable[[object, object], tuple[str | None, str]],
        hydrate_message: Callable = lambda client, event: event.to_message(client),
        render_message: Callable[[object, object, str], RenderedMessage] = render_max_message,
        send_iter: Callable = iter_send_to_telegram,
        edit_text: Callable = edit_telegram_text,
        edit_caption: Callable = edit_telegram_caption,
        delete_messages: Callable = delete_telegram_messages,
        monitor_callback: Callable | None = None,
        debug_callback: Callable | None = None,
        now_ms: Callable[[], int] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        get_chat_type: Callable = get_telegram_chat_type,
        manual_delete_callback: Callable | None = None,
    ):
        self.store = store
        self.bot_token = bot_token
        self.resolve_target = resolve_target
        self.hydrate_message = hydrate_message
        self.render_message = render_message
        self.send_iter = send_iter
        self.edit_text = edit_text
        self.edit_caption = edit_caption
        self.delete_messages = delete_messages
        self.monitor_callback = monitor_callback
        self.debug_callback = debug_callback
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.sleep = sleep
        self.get_chat_type = get_chat_type
        self.manual_delete_callback = manual_delete_callback
        self._alert_last = {}
        self._reconciliation_stop = threading.Event()
        self._reconciliation_thread = None
        configured_log_level = os.getenv("LOG_LEVEL", "INFO").upper()
        self._log_level = configured_log_level if configured_log_level in self._LOG_LEVELS else "INFO"
        self._bot_name = os.getenv("BOT_NAME", os.getenv("HOSTNAME", "maxtg"))

    def _log(self, level: str, event: str, **metadata):
        if self._LOG_LEVELS[level] < self._LOG_LEVELS[self._log_level]:
            return
        details = " ".join(f"{key}={value}" for key, value in sorted(metadata.items()))
        print(
            f"[{self._bot_name}] level={level} component=message_sync event={event} {details}",
            flush=True,
        )

    def _log_fix(self, level: str, event: str, **metadata):
        if self._LOG_LEVELS[level] < self._LOG_LEVELS[self._log_level]:
            return
        details = " ".join(f"{key}={value}" for key, value in sorted(metadata.items()))
        print(
            f"[{self._bot_name}] [FIX:caption-media-identity] "
            f"level={level} component=message_sync event={event} {details}",
            flush=True,
        )

    def _result(
        self,
        event,
        action,
        sync_state,
        mapping_found,
        tg_parts=0,
        tg_route="not_applicable",
        error_code=None,
    ):
        result = SyncResult(
            event_type=event.event_type,
            action=action,
            sync_state=sync_state,
            mapping_found=mapping_found,
            tg_parts=tg_parts,
            tg_route=tg_route,
            error_code=error_code,
        )
        level = "WARN" if error_code else "INFO" if action in ("created", "edited", "deleted") else "DEBUG"
        metadata = {
            "action": action,
            "chat_id": event.chat_id,
            "chat_type": getattr(event, "chat_type", "not_available"),
            "chat_type_source": getattr(event, "chat_type_source", "not_available"),
            "error_code": error_code or "none",
            "event_type": event.event_type,
            "mapping_found": mapping_found,
            "message_id": event.message_id,
            "revision": event.revision,
            "sync_state": sync_state,
            "tg_parts": tg_parts,
            "tg_route": tg_route,
        }
        self._log(level, "lifecycle_result", **metadata)
        if self.debug_callback:
            self.debug_callback(
                "[debug] Message sync: "
                + ", ".join(f"{key}={value}" for key, value in metadata.items())
            )
        return result

    def _alert_failure(self, event, action, error_code):
        if not self.monitor_callback:
            return
        alert_key = (action, event.chat_id, error_code)
        now = self.now_ms()
        last_alert = self._alert_last.get(alert_key)
        if last_alert is not None and now - last_alert < self._ALERT_COOLDOWN_MS:
            self._log(
                "DEBUG",
                "monitor_alert_throttled",
                action=action,
                chat_id=event.chat_id,
                error_code=error_code,
            )
            return
        self._alert_last[alert_key] = now
        try:
            self.monitor_callback(
                "Telegram не нашёл сообщение для редактирования"
                if error_code == "edit_target_not_found" else "Telegram sync failed",
                f"action={action}, chat_id={event.chat_id}, message_id={event.message_id}, "
                f"error_code={error_code}",
            )
        except Exception as error:
            self._log(
                "WARN",
                "monitor_callback_failed",
                action=action,
                error_class=error.__class__.__name__,
            )

    @staticmethod
    def _error_code(receipt: TelegramReceipt):
        return receipt.error_code or receipt.error_kind or "telegram_error"

    def _inline_retry_delay(self, receipt, attempt):
        if receipt is not None and receipt.retry_after is not None:
            return min(max(receipt.retry_after, 0), self._MAX_INLINE_DELAY_SECONDS)
        return min(2 ** (attempt - 1), self._MAX_INLINE_DELAY_SECONDS)

    def _can_retry_inline(self, receipt, attempt):
        if attempt >= self._MAX_INLINE_ATTEMPTS:
            return False
        return not (
            receipt is not None
            and receipt.retry_after is not None
            and receipt.retry_after > self._MAX_INLINE_DELAY_SECONDS
        )

    def _scheduled_retry_delay(self, receipt, retry_count):
        if receipt is not None and receipt.retry_after is not None:
            return min(max(receipt.retry_after, 1), self._MAX_SCHEDULE_DELAY_SECONDS)
        return min(30 * (2 ** min(retry_count, 7)), self._MAX_SCHEDULE_DELAY_SECONDS)

    def _log_attempt(self, action, event, attempt, classification, error_code="none"):
        self._log(
            "INFO" if classification == "converged" else "WARN",
            "telegram_attempt",
            action=action,
            attempt=attempt,
            chat_id=event.chat_id,
            classification=classification,
            error_code=error_code,
            message_id=event.message_id,
        )

    def _reject_edit(self, event, mapping, error_code):
        rejected = self.store.record_rejected_edit(
            event.chat_id,
            event.message_id,
            event.revision,
            error_code,
        )
        if rejected.decision != "recorded":
            return self._result(
                event,
                f"ignored_{rejected.decision}",
                rejected.record.sync_state if rejected.record else "not_tracked",
                rejected.record is not None,
                tg_parts=len(rejected.record.tg_message_ids) if rejected.record else 0,
                tg_route="stored",
            )
        return self._result(
            event,
            "edit_rejected",
            rejected.record.sync_state,
            True,
            tg_parts=len(mapping.tg_message_ids),
            tg_route="stored",
            error_code=error_code,
        )

    def handle_event(self, client, event):
        if event.chat_id is None or event.message_id is None or event.event_type == "unknown":
            return self._result(event, "ignored_unknown", "not_tracked", False)
        try:
            mapping = self.store.get(event.chat_id, event.message_id)
            if event.event_type == "created":
                return self._handle_create(client, event, mapping)
            if event.event_type == "edited":
                return self._handle_edit(client, event, mapping)
            if event.event_type == "removed":
                return self._handle_remove(event, mapping)
            return self._result(event, "ignored_unknown", "not_tracked", bool(mapping))
        except Exception as error:
            error_code = f"internal_{error.__class__.__name__}"
            self._log(
                "ERROR",
                "lifecycle_exception",
                action=event.event_type,
                chat_id=event.chat_id,
                error_code=error_code,
                message_id=event.message_id,
            )
            self._alert_failure(event, event.event_type, error_code)
            return self._result(
                event,
                "failed_internal",
                "failed",
                False,
                error_code=error_code,
            )

    def _handle_create(self, client, event, mapping):
        if mapping and mapping.sync_state != "create_failed":
            action = "ignored_tombstone" if mapping.source_state == "deleted" else "ignored_duplicate"
            return self._result(
                event,
                action,
                mapping.sync_state,
                True,
                tg_parts=len(mapping.tg_message_ids),
                tg_route="stored",
            )

        if mapping:
            target, tg_route = mapping.tg_chat_id, "stored_retry"
        else:
            target, tg_route = self.resolve_target(client, event)
        if target is None:
            return self._result(event, "ignored_no_route", "not_tracked", False, tg_route=tg_route)

        render_chat_type = (
            "DIALOG"
            if tg_route == "private_dialog"
            or (mapping is not None and mapping.source_chat_type == "DIALOG")
            else event.chat_type
        )
        rendered = self.render_message(
            client,
            self.hydrate_message(client, event),
            render_chat_type,
        )
        if not rendered.has_source_content:
            return self._result(event, "ignored_empty", "not_tracked", False, tg_route=tg_route)
        reservation = self.store.reserve_create(
            event.chat_id,
            event.message_id,
            target,
            event.revision,
            rendered.content_fingerprint,
            rendered.media_fingerprint,
            source_chat_type=render_chat_type,
        )
        if not reservation.reserved:
            return self._result(
                event,
                f"ignored_{reservation.decision}",
                reservation.record.sync_state if reservation.record else "not_tracked",
                reservation.record is not None,
                tg_parts=len(reservation.record.tg_message_ids) if reservation.record else 0,
                tg_route=tg_route,
            )

        attachments = self._prepare_uploads(client, event, rendered)
        deliver = partial(self._deliver_create, event, rendered.html, attachments, reservation, tg_route)
        if any(isinstance(item, TelegramUpload) for item in attachments):
            return client.transfer_while_receiving(deliver)
        return deliver()

    def _prepare_uploads(self, client, event, rendered):
        resolve = getattr(client, "resolve_attachment_url", None)
        open_file = getattr(client, "open_attachment", None)
        received = (event.chat_id, event.message_id)
        prepared = []
        for attachment in rendered.attachments:
            if attachment.get("_type") == "PHOTO" and attachment.get("baseUrl") and open_file:
                prepared.append(TelegramUpload(
                    filename="photo.jpg",
                    open_file=partial(open_file, attachment["baseUrl"], TELEGRAM_PHOTO_LIMIT, "PHOTO"),
                    field="photo",
                ))
                continue
            reference = downloadable_attachment_reference(attachment)
            if reference is None or resolve is None:
                prepared.append(attachment)
                continue
            kind = reference[0]
            size = attachment.get("size")
            if type(size) is int and size > TELEGRAM_UPLOAD_LIMIT:
                self._log("WARN", "attachment_download_skipped", attachment_type=kind,
                          error_code="attachment_too_large")
                prepared.append(attachment)
                continue
            # MAX grants file access through the received copy, even when the original chat is private.
            source = received if kind == "FILE" else rendered.forwarded_source or received
            url = resolve(*source, reference)
            if not url:
                prepared.append(attachment)
                continue
            filename = str(attachment.get("name") or "").replace("\\", "/").rsplit("/", 1)[-1]
            filename = "".join(char for char in filename if char.isprintable()).strip()
            field, default_name = {
                "FILE": ("document", "attachment.bin"),
                "VIDEO": ("video", "video.mp4"),
                "VOICE": ("voice", "voice.ogg"),
            }[kind]
            if kind == "FILE" and filename.lower().endswith((".mp3", ".m4a")):
                field = "audio"
            prepared.append(TelegramUpload(
                filename=filename or default_name,
                open_file=partial(client.open_attachment, url, TELEGRAM_UPLOAD_LIMIT, kind),
                field=field,
            ))
        return prepared

    def _deliver_create(self, event, html, attachments, reservation, tg_route):
        confirmed_parts = 0
        receipt_count = 0
        for receipt in self.send_iter(
            self.bot_token,
            reservation.record.tg_chat_id,
            html,
            attachments,
        ):
            receipt_count += 1
            if receipt.message_ids:
                editable_kind = "text" if receipt.method == "sendMessage" else "caption"
                editable_message_id = receipt.message_ids[0] if confirmed_parts == 0 else None
                checkpointed = self.store.checkpoint_create(
                    reservation.operation_id,
                    receipt.message_ids,
                    editable_message_id=editable_message_id,
                    editable_kind=editable_kind if editable_message_id else None,
                    telegram_sent_at=receipt.telegram_sent_at,
                )
                if not checkpointed:
                    raise RuntimeError("create_checkpoint_conflict")
                confirmed_parts += len(receipt.message_ids)
            if not receipt.ok:
                error_code = self._error_code(receipt)
                uncertain = receipt.ambiguous or receipt.partial or confirmed_parts > 0
                if uncertain:
                    self.store.mark_create_uncertain(reservation.operation_id, error_code)
                    sync_state = "uncertain_create"
                else:
                    self.store.mark_create_failed(reservation.operation_id, error_code)
                    sync_state = "create_failed"
                self._alert_failure(event, "create", error_code)
                return self._result(
                    event,
                    "create_failed",
                    sync_state,
                    True,
                    tg_parts=confirmed_parts,
                    tg_route=tg_route,
                    error_code=error_code,
                )

        if receipt_count == 0:
            self.store.mark_create_failed(reservation.operation_id, "no_receipt")
            self._alert_failure(event, "create", "no_receipt")
            return self._result(
                event,
                "create_failed",
                "create_failed",
                True,
                tg_route=tg_route,
                error_code="no_receipt",
            )
        if not self.store.checkpoint_create(reservation.operation_id, (), final=True):
            raise RuntimeError("create_completion_conflict")
        return self._result(
            event,
            "created",
            "active",
            True,
            tg_parts=confirmed_parts,
            tg_route=tg_route,
        )

    def _handle_edit(self, client, event, mapping):
        if mapping is None:
            return self._result(event, "ignored_missing_mapping", "not_tracked", False)
        if mapping.source_state == "deleted":
            return self._result(
                event,
                "ignored_tombstone",
                mapping.sync_state,
                True,
                tg_parts=len(mapping.tg_message_ids),
                tg_route="stored",
            )
        if mapping.sync_state in ("creating", "partial_create", "uncertain_create"):
            return self._result(
                event,
                "ignored_create_not_confirmed",
                mapping.sync_state,
                True,
                tg_parts=len(mapping.tg_message_ids),
                tg_route="stored",
            )
        if (
            event.revision is not None
            and mapping.max_revision is not None
            and event.revision < mapping.max_revision
        ):
            return self._result(
                event,
                "ignored_stale",
                mapping.sync_state,
                True,
                tg_parts=len(mapping.tg_message_ids),
                tg_route="stored",
            )
        if (
            event.revision is not None
            and event.revision == mapping.max_revision
            and mapping.sync_state != "edit_failed"
        ):
            return self._result(
                event,
                "ignored_duplicate",
                mapping.sync_state,
                True,
                tg_parts=len(mapping.tg_message_ids),
                tg_route="stored",
            )
        if mapping.editable_tg_message_id is None or mapping.editable_kind not in ("text", "caption"):
            return self._reject_edit(event, mapping, "missing_edit_target")

        render_chat_type = (
            "DIALOG"
            if mapping.source_chat_type == "DIALOG" or event.chat_type == "DIALOG"
            else "UNKNOWN"
        )
        rendered = self.render_message(
            client,
            self.hydrate_message(client, event),
            render_chat_type,
        )
        media_identity_matches = mapping.media_fingerprint == rendered.media_fingerprint or (
            rendered.legacy_media_fingerprint is not None
            and mapping.media_fingerprint == rendered.legacy_media_fingerprint
        )
        if mapping.editable_kind == "caption":
            self._log_fix(
                "INFO",
                "caption_edit_input",
                attaches=len(rendered.attachments),
                chat_id=event.chat_id,
                media_identity_matches=media_identity_matches,
                message_id=event.message_id,
            )
        if not media_identity_matches:
            if mapping.editable_kind == "caption":
                self._log_fix(
                    "WARN",
                    "caption_edit_rejected",
                    chat_id=event.chat_id,
                    error_code="unsupported_media_change",
                    message_id=event.message_id,
                )
            return self._reject_edit(event, mapping, "unsupported_media_change")
        if mapping.editable_kind == "text" and not rendered.has_source_content:
            return self._reject_edit(event, mapping, "empty_text")

        reservation = self.store.reserve_edit(
            event.chat_id,
            event.message_id,
            event.revision,
            rendered.content_fingerprint,
            rendered.media_fingerprint,
        )
        if not reservation.reserved:
            return self._result(
                event,
                f"ignored_{reservation.decision}",
                reservation.record.sync_state if reservation.record else "not_tracked",
                reservation.record is not None,
                tg_parts=len(reservation.record.tg_message_ids) if reservation.record else 0,
                tg_route="stored",
            )

        record = reservation.record
        attempt = 0
        while True:
            attempt += 1
            if record.editable_kind == "text":
                receipt = self.edit_text(
                    self.bot_token,
                    record.tg_chat_id,
                    record.editable_tg_message_id,
                    rendered.html,
                )
            else:
                receipt = self.edit_caption(
                    self.bot_token,
                    record.tg_chat_id,
                    record.editable_tg_message_id,
                    rendered.html,
                )
            classification = classify_telegram_failure(receipt)
            error_code = "none" if classification == "converged" else self._error_code(receipt)
            self._log_attempt("edit", event, attempt, classification, error_code)
            if classification == "converged":
                if not self.store.complete_edit(reservation.operation_id):
                    raise RuntimeError("edit_completion_conflict")
                if record.editable_kind == "caption":
                    self._log_fix(
                        "INFO",
                        "caption_edit_success",
                        attempt=attempt,
                        chat_id=event.chat_id,
                        message_id=event.message_id,
                    )
                return self._result(
                    event,
                    "edited",
                    "active",
                    True,
                    tg_parts=len(record.tg_message_ids),
                    tg_route="stored",
                )
            if classification != "transient" or not self._can_retry_inline(receipt, attempt):
                break
            self.sleep(self._inline_retry_delay(receipt, attempt))

        total_attempts = record.retry_count + attempt
        next_retry_at = None
        if classification == "transient":
            delay = self._scheduled_retry_delay(receipt, total_attempts)
            next_retry_at = self.now_ms() + delay * 1000
        self.store.mark_edit_failed(
            reservation.operation_id,
            error_code,
            retry_count=total_attempts,
            next_retry_at=next_retry_at,
        )
        self._alert_failure(event, "edit", error_code)
        return self._result(
            event,
            "edit_failed",
            "edit_failed",
            True,
            tg_parts=len(record.tg_message_ids),
            tg_route="stored",
            error_code=error_code,
        )

    def _handle_remove(self, event, mapping):
        if mapping is None:
            return self._result(event, "ignored_missing_mapping", "not_tracked", False)
        reservation = self.store.reserve_delete(event.chat_id, event.message_id, event.revision)
        if not reservation.reserved:
            return self._result(
                event,
                f"ignored_{reservation.decision}",
                reservation.record.sync_state if reservation.record else "not_tracked",
                reservation.record is not None,
                tg_parts=len(reservation.record.tg_message_ids) if reservation.record else 0,
                tg_route="stored",
            )

        return self._execute_delete(event, reservation)

    def _delete_deadline(self, record):
        if record.telegram_sent_at is not None:
            started_at = record.telegram_sent_at * 1000
        else:
            started_at = record.created_at
        return started_at + self._DELETE_WINDOW_MS

    def _delete_outcome(self, record, receipts):
        confirmed_ids = {
            message_id
            for receipt in receipts
            if classify_telegram_failure(receipt) == "converged"
            for message_id in receipt.message_ids
        }
        failed_receipts = [
            receipt
            for receipt in receipts
            if classify_telegram_failure(receipt) != "converged"
        ]
        all_confirmed = set(record.tg_message_ids).issubset(confirmed_ids)
        if not failed_receipts and all_confirmed:
            return "converged", None, "none"
        transient_receipts = [
            receipt
            for receipt in failed_receipts
            if classify_telegram_failure(receipt) == "transient"
        ]
        if transient_receipts:
            receipt = max(
                transient_receipts,
                key=lambda item: item.retry_after if item.retry_after is not None else -1,
            )
            return "transient", receipt, self._error_code(receipt)
        if failed_receipts:
            return "permanent", failed_receipts[0], self._error_code(failed_receipts[0])
        return "transient", None, "delete_incomplete"

    def _execute_delete(self, event, reservation):
        record = reservation.record
        deadline = self._delete_deadline(record)
        attempt = 0
        receipt_for_delay = None
        receipts = ()
        channel_confirmed = False
        while True:
            if self.now_ms() >= deadline and not channel_confirmed:
                chat_type, lookup_error = self.get_chat_type(self.bot_token, record.tg_chat_id)
                if lookup_error is not None:
                    classification = classify_telegram_failure(lookup_error)
                    receipt_for_delay = lookup_error
                    error_code = self._error_code(lookup_error)
                    break
                if chat_type != "channel":
                    classification = "permanent"
                    error_code = "delete_deadline_expired"
                    break
                channel_confirmed = True
            attempt += 1
            receipts = self.delete_messages(
                self.bot_token,
                record.tg_chat_id,
                record.tg_message_ids,
            )
            classification, receipt_for_delay, error_code = self._delete_outcome(record, receipts)
            self._log_attempt("delete", event, attempt, classification, error_code)
            if classification == "converged":
                if not self.store.complete_delete(reservation.operation_id):
                    raise RuntimeError("delete_completion_conflict")
                return self._result(
                    event,
                    "deleted",
                    "deleted",
                    True,
                    tg_parts=len(record.tg_message_ids),
                    tg_route="stored",
                )
            if classification != "transient" or not self._can_retry_inline(
                receipt_for_delay, attempt
            ):
                break
            self.sleep(self._inline_retry_delay(receipt_for_delay, attempt))

        total_attempts = record.retry_count + attempt
        next_retry_at = None
        if classification == "transient":
            delay = self._scheduled_retry_delay(receipt_for_delay, total_attempts)
            next_retry_at = self.now_ms() + delay * 1000
            if self.now_ms() < deadline:
                next_retry_at = min(next_retry_at, deadline)
        self.store.mark_delete_failed(
            reservation.operation_id,
            error_code,
            retry_count=total_attempts,
            next_retry_at=next_retry_at,
        )
        self._alert_failure(event, "delete", error_code)
        if classification == "permanent" and self.manual_delete_callback:
            confirmed_ids = {
                message_id for receipt in receipts
                if classify_telegram_failure(receipt) == "converged"
                for message_id in receipt.message_ids
            }
            remaining_ids = tuple(
                message_id for message_id in record.tg_message_ids
                if message_id not in confirmed_ids
            )
            if remaining_ids:
                try:
                    self.manual_delete_callback(record.tg_chat_id, remaining_ids)
                except Exception as error:
                    self._log("ERROR", "manual_delete_notification_failed",
                              error_class=error.__class__.__name__)
        return self._result(
            event,
            "delete_failed",
            "delete_failed",
            True,
            tg_parts=len(record.tg_message_ids),
            tg_route="stored",
            error_code=error_code,
        )

    def reconcile_pending_deletes(self, limit=100):
        results = []
        for record in self.store.list_due_deletes(now_ms=self.now_ms(), limit=limit):
            event = _StoredDeleteEvent(
                chat_id=record.max_chat_id,
                message_id=record.max_message_id,
                revision=record.max_revision,
            )
            try:
                reservation = self.store.reserve_delete_retry(
                    record.max_chat_id,
                    record.max_message_id,
                )
                if reservation.reserved:
                    results.append(self._execute_delete(event, reservation))
            except Exception as error:
                error_code = f"internal_{error.__class__.__name__}"
                self._log(
                    "ERROR",
                    "delete_reconciliation_failed",
                    chat_id=record.max_chat_id,
                    error_code=error_code,
                    message_id=record.max_message_id,
                )
                self._alert_failure(event, "delete_reconciliation", error_code)
        return tuple(results)

    def start_reconciliation(self, interval_seconds=60):
        if self._reconciliation_thread and self._reconciliation_thread.is_alive():
            return self._reconciliation_thread

        def reconcile_loop():
            self.reconcile_pending_deletes()
            while not self._reconciliation_stop.wait(interval_seconds):
                self.reconcile_pending_deletes()

        self._reconciliation_thread = threading.Thread(
            target=reconcile_loop,
            name="TelegramDeleteReconciliation",
            daemon=True,
        )
        self._reconciliation_thread.start()
        return self._reconciliation_thread

    def stop_reconciliation(self):
        self._reconciliation_stop.set()
