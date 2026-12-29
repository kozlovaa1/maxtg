from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from html import escape, unescape
import json
import os
import re
import time
from traceback import walk_tb
from typing import Any, BinaryIO, Callable, ContextManager, Iterable

import requests
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError


TELEGRAM_HTTP_TIMEOUT = (5, 30)
TELEGRAM_MEDIA_TIMEOUT = (5, 60)
TELEGRAM_PHOTO_LIMIT = 10_000_000
_CONNECT_RETRY_DELAYS = (0.5, 1.5)
TELEGRAM_UPLOAD_LIMIT = 50_000_000


@dataclass(frozen=True)
class TelegramUpload:
    filename: str
    open_file: Callable[[], ContextManager[BinaryIO]]
    field: str = "document"


def telegram_post_link(chat_id, message_id):
    target = str(chat_id).strip()
    if isinstance(message_id, bool) or not isinstance(message_id, int) or message_id <= 0:
        return None
    if re.fullmatch(r"-100[1-9][0-9]*", target):
        return f"https://t.me/c/{target[4:]}/{message_id}"
    if re.fullmatch(r"@[A-Za-z0-9_]{5,32}", target):
        return f"https://t.me/{target[1:]}/{message_id}"
    return None


@dataclass(frozen=True)
class TelegramReceipt:
    method: str
    ok: bool
    partial: bool = False
    message_ids: tuple[int, ...] = ()
    telegram_sent_at: int | None = None
    error_kind: str | None = None
    error_code: str | None = None
    retry_after: int | None = None
    ambiguous: bool = False


@dataclass(frozen=True)
class _TelegramResponse:
    method: str
    ok: bool
    result: Any = None
    error_kind: str | None = None
    error_code: str | None = None
    retry_after: int | None = None
    ambiguous: bool = False


def _known_api_error(method: str, description: object) -> str | None:
    normalized = str(description or "").lower()
    if method in ("editMessageText", "editMessageCaption") and (
        "message to edit not found" in normalized or "message_id_invalid" in normalized
    ):
        return "edit_target_not_found"
    if "message to delete not found" in normalized or "message_id_invalid" in normalized:
        return "message_not_found"
    if "message is not modified" in normalized:
        return "message_not_modified"
    if "message can't be deleted" in normalized or "message cannot be deleted" in normalized:
        return "message_cannot_be_deleted"
    return None


def _log_transport(level, event, method, attempt, started, **details):
    levels = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40}
    if levels[level] < levels.get(os.getenv("LOG_LEVEL", "INFO").upper(), 20):
        return
    bot_name = os.getenv("BOT_NAME", os.getenv("HOSTNAME", "maxtg"))
    elapsed_ms = round((time.monotonic() - started) * 1000)
    metadata = " ".join(f"{key}={value}" for key, value in details.items())
    print(
        f"[{bot_name}] [FIX:telegram-connect] level={level} component=telegram "
        f"event={event} method={method} attempt={attempt} elapsed_ms={elapsed_ms} {metadata}",
        flush=True,
    )


class _TelegramHTTPSPool(HTTPSConnectionPool):
    def _validate_conn(self, conn):
        # urllib3 finishes this step before conn.request() can send any HTTP data.
        try:
            super()._validate_conn(conn)
        except ConnectionResetError as error:
            raise NewConnectionError(conn, "HTTPS reset before request") from error


def _telegram_post(url, **kwargs):
    with requests.Session() as session:
        manager = session.get_adapter(url).poolmanager
        # The default pool class mapping is shared across urllib3 clients.
        manager.pool_classes_by_scheme = {
            **manager.pool_classes_by_scheme, "https": _TelegramHTTPSPool,
        }
        return session.post(url, **kwargs)


def _transport_failure(error):
    if isinstance(error, requests.Timeout):
        code = "timeout"
    elif isinstance(error, requests.ConnectionError):
        code = "connection_error"
    else:
        code = "request_error"

    # requests also wraps failures after transmission in ConnectionError.
    wrapped = error.args[0] if error.args else None
    reason = wrapped.reason if isinstance(wrapped, MaxRetryError) else wrapped
    unconnected = isinstance(error, requests.ConnectTimeout) or (
        type(error) is requests.ConnectionError
        and isinstance(wrapped, MaxRetryError)
        and isinstance(reason, NewConnectionError)
    )
    return code, unconnected, reason if isinstance(reason, BaseException) else None


def _transport_diagnostics(reason):
    cause = reason.__cause__ if reason is not None else None
    if isinstance(reason, ProtocolError) and cause is None:
        # urllib3 wraps socket and HTTP errors as ProtocolError(message, error).
        if len(reason.args) == 2 and isinstance(reason.args[1], BaseException):
            cause = reason.args[1]

    # Best-effort diagnostics only. Never infer retry safety from stack frames.
    stage = "unknown"
    if cause is not None:
        for frame, _ in walk_tb(cause.__traceback__):
            module = frame.f_globals.get("__name__")
            name = frame.f_code.co_name
            if module == "urllib3.connectionpool" and name == "_validate_conn":
                stage = "connect"
            elif module == "urllib3.connection" and name in ("request", "getresponse"):
                stage = "send" if name == "request" else "read"
            elif module == "ssl" and name == "do_handshake":
                stage = "tls"
    return cause, stage


def _telegram_request(
    bot_token: str,
    method: str,
    data: dict,
    timeout=TELEGRAM_HTTP_TIMEOUT,
    *,
    files=None,
) -> _TelegramResponse:
    api_url = f"https://api.telegram.org/bot{bot_token}/{method}"
    # Edits and deletes have their own bounded retry policy in message_sync.
    delays = _CONNECT_RETRY_DELAYS if method.startswith("send") else ()
    rate_retries = 3 if method.startswith("send") else 0
    options = {"files": files} if files is not None else {}
    try:
        positions = [(stream, stream.tell()) for _, stream in (files or {}).values()]
    except (AttributeError, OSError, ValueError):
        positions = []
        delays = ()
        rate_retries = 0

    connect_delays = iter(delays)
    attempt = 0
    while True:
        attempt += 1
        started = time.monotonic()
        try:
            # A failed connection after a redirect says nothing about the first POST.
            response = _telegram_post(
                api_url, data=data, timeout=timeout, allow_redirects=False, **options,
            )
        except requests.RequestException as error:
            code, unconnected, reason = _transport_failure(error)
            delay = next(connect_delays, None) if unconnected else None
            retry = delay is not None
            if retry:
                # requests consumes multipart streams before opening the connection.
                try:
                    for stream, position in positions:
                        stream.seek(position)
                except (AttributeError, OSError, ValueError):
                    retry = False
            cause, stage = _transport_diagnostics(reason)
            _log_transport(
                "WARN", "transport_failed", method, attempt, started,
                error_code=code, error_class=type(error).__name__,
                reason=type(reason).__name__ if reason is not None else "unknown",
                cause=type(cause).__name__ if cause is not None else "unknown",
                errno=cause.errno if isinstance(cause, OSError) else None, stage=stage,
                retry=retry, unconnected=unconnected,
            )
            if retry:
                time.sleep(delay)
                continue
            return _TelegramResponse(
                method=method, ok=False, error_kind="transport",
                error_code=code, ambiguous=not unconnected,
            )
        _log_transport(
            "INFO" if attempt > 1 or files else "DEBUG", "http_response", method, attempt, started,
            status=response.status_code, file_count=len(files or {}),
        )
        result = _parse_telegram_response(method, response)
        if result.error_code != "telegram_429" or not rate_retries:
            return result
        # Telegram rejected only this request. Earlier chunks are already checkpointed.
        try:
            for stream, position in positions:
                stream.seek(position)
        except (AttributeError, OSError, ValueError):
            return result
        delay = max(1, result.retry_after or 5)
        _log_transport("WARN", "rate_limit_retry", method, attempt, started, delay=delay)
        rate_retries -= 1
        time.sleep(delay)


def _parse_telegram_response(method, response) -> _TelegramResponse:
    try:
        payload = response.json()
    except (TypeError, ValueError):
        status_code = getattr(response, "status_code", None)
        error_code = f"http_{status_code}" if status_code else "invalid_json"
        return _TelegramResponse(
            method=method,
            ok=False,
            error_kind="invalid_result",
            error_code=error_code,
            ambiguous=True,
        )

    if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
        return _TelegramResponse(
            method=method,
            ok=False,
            error_kind="invalid_result",
            error_code="invalid_envelope",
            ambiguous=True,
        )
    if payload["ok"]:
        return _TelegramResponse(method=method, ok=True, result=payload.get("result"))

    parameters = payload.get("parameters")
    retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
    if isinstance(retry_after, bool) or not isinstance(retry_after, int):
        retry_after = None
    known_error = _known_api_error(method, payload.get("description"))
    raw_error_code = payload.get("error_code")
    if known_error:
        error_code = known_error
    elif isinstance(raw_error_code, int) and not isinstance(raw_error_code, bool):
        error_code = f"telegram_{raw_error_code}"
    else:
        error_code = "telegram_api_error"
    return _TelegramResponse(
        method=method,
        ok=False,
        error_kind="api",
        error_code=error_code,
        retry_after=retry_after,
    )


def _failure_receipt(response: _TelegramResponse) -> TelegramReceipt:
    return TelegramReceipt(
        method=response.method,
        ok=False,
        error_kind=response.error_kind,
        error_code=response.error_code,
        retry_after=response.retry_after,
        ambiguous=response.ambiguous,
    )


def get_telegram_chat_type(bot_token: str, chat_id):
    response = _telegram_request(bot_token, "getChat", {"chat_id": chat_id})
    if not response.ok:
        return None, _failure_receipt(response)
    if isinstance(response.result, dict):
        chat_type = response.result.get("type")
        if chat_type in ("private", "group", "supergroup", "channel"):
            return chat_type, None
    return None, TelegramReceipt(
        method="getChat", ok=False, error_kind="invalid_result",
        error_code="invalid_chat_result", ambiguous=True,
    )


def _message_receipt(response: _TelegramResponse, expected_messages: int) -> TelegramReceipt:
    if not response.ok:
        return _failure_receipt(response)

    if expected_messages == 1:
        result_items = [response.result]
    elif isinstance(response.result, list):
        result_items = response.result
    else:
        result_items = []

    message_ids = []
    telegram_sent_at = None
    for item in result_items:
        if not isinstance(item, dict):
            continue
        message_id = item.get("message_id")
        if isinstance(message_id, bool) or not isinstance(message_id, int):
            continue
        message_ids.append(message_id)
        sent_at = item.get("date")
        if telegram_sent_at is None and isinstance(sent_at, int) and not isinstance(sent_at, bool):
            telegram_sent_at = sent_at

    valid_result = len(result_items) == expected_messages and len(message_ids) == expected_messages
    if not valid_result:
        return TelegramReceipt(
            method=response.method,
            ok=False,
            partial=bool(message_ids),
            message_ids=tuple(message_ids),
            telegram_sent_at=telegram_sent_at,
            error_kind="invalid_result",
            error_code="invalid_message_result",
            ambiguous=True,
        )
    return TelegramReceipt(
        method=response.method,
        ok=True,
        message_ids=tuple(message_ids),
        telegram_sent_at=telegram_sent_at,
    )


def handle_attach(attach: dict) -> str:
    if attach.get("_type") == "FILE":
        return str(attach.get("name") or "FILE")
    return str(attach.get("_type") or "UNKNOWN")


def _unhandled_notice(names):
    return "Необработанные файлы: " + ", ".join(escape(name) for name in names)


def _caption_with_unhandled(caption: str, attachments: Iterable[dict | TelegramUpload]):
    photos = []
    unhandled = []
    for attach in attachments:
        if isinstance(attach, TelegramUpload):
            if attach.field == "photo":
                photos.append(attach)
        elif attach.get("_type") == "PHOTO" and attach.get("baseUrl"):
            photos.append(attach)
        else:
            unhandled.append(attach)
    if unhandled:
        suffix = _unhandled_notice(handle_attach(item) for item in unhandled)
        caption = f"{caption}\n\n{suffix}" if caption else suffix
    return caption, photos


def fits_telegram_message(html: str, attachments: Iterable[dict]) -> bool:
    content, photos = _caption_with_unhandled(html, attachments)
    limit = 1024 if photos else 4096
    # Count the HTML and entities too, so the check errs on the side of omitting the title.
    return len(content.encode("utf-16-le", errors="surrogatepass")) // 2 <= limit


def _send_photo_chunk(bot_token, chat_id, caption, photos, failed):
    with ExitStack() as stack:
        media = []
        files = {}
        for photo in photos:
            if isinstance(photo, TelegramUpload):
                try:
                    stream = stack.enter_context(photo.open_file())
                except OSError:
                    failed.append(photo.filename)
                    continue
                key = f"photo{len(media)}"
                files[key] = (photo.filename, stream)
                source = f"attach://{key}"
            else:
                source = photo["baseUrl"]
            media.append({"type": "photo", "media": source})
        if not media:
            return None

        payload = {"chat_id": chat_id}
        if len(media) == 1:
            method = "sendPhoto"
            if files:
                files = {"photo": files["photo0"]}
            else:
                payload["photo"] = media[0]["media"]
            if caption:
                payload.update({"caption": caption, "parse_mode": "HTML"})
        else:
            method = "sendMediaGroup"
            if caption:
                media[0].update({"caption": caption, "parse_mode": "HTML"})
            payload["media"] = json.dumps(media)
        response = _telegram_request(
            bot_token, method, payload, timeout=TELEGRAM_MEDIA_TIMEOUT, files=files or None,
        )
        return _message_receipt(response, len(media))


def _send_text(bot_token, chat_id, text):
    return _message_receipt(_telegram_request(
        bot_token, "sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
    ), 1)


def _upload_field(upload, file):
    if upload.field != "audio":
        return upload.field
    header = file.read(16)
    file.seek(0)
    if (header.startswith(b"ID3") or header[4:8] == b"ftyp"
            or len(header) >= 2 and header[0] == 255 and header[1] & 224 == 224):
        return "audio"
    return "document"


def _send_upload(bot_token, chat_id, caption, upload):
    payload = {"chat_id": chat_id}
    if caption:
        payload.update({"caption": caption, "parse_mode": "HTML"})
    try:
        with upload.open_file() as file:
            field = _upload_field(upload, file)
            response = _telegram_request(
                bot_token, "send" + field.capitalize(), payload,
                timeout=TELEGRAM_MEDIA_TIMEOUT,
                files={field: (upload.filename, file)},
            )
    except OSError:
        return None
    return _message_receipt(response, 1)


def _visible_text(html):
    return unescape(re.sub(r"<[^>]*>", "", html))


def _long_caption_text(caption):
    plain = _visible_text(caption).encode("utf-16-le", errors="surrogatepass")
    if len(plain) <= 8192:
        return caption
    return escape(plain[:8190].decode("utf-16-le", errors="ignore") + "…")


def _iter_send_with_uploads(bot_token, chat_id, caption, photos, uploads):
    if caption and len(_visible_text(caption).encode("utf-16-le", errors="surrogatepass")) > 2048:
        # A long caption uses its own editable message.
        receipt = _send_text(bot_token, chat_id, _long_caption_text(caption))
        yield receipt
        if not receipt.ok:
            return
        caption = ""
    failed = []
    for offset in range(0, len(photos), 10):
        receipt = _send_photo_chunk(bot_token, chat_id, caption, photos[offset : offset + 10], failed)
        if receipt is None:
            continue
        yield receipt
        if not receipt.ok:
            return
        caption = ""

    for upload in uploads:
        receipt = _send_upload(bot_token, chat_id, caption, upload)
        if receipt is None:
            failed.append(upload.filename)
            continue
        yield receipt
        if not receipt.ok:
            return
        caption = ""
    for offset in range(0, len(failed), 10):
        notice = _unhandled_notice(name[:160] for name in failed[offset : offset + 10])
        yield _send_text(bot_token, chat_id, f"{caption}\n\n{notice}" if caption else notice)
        caption = ""


def iter_send_to_telegram(
    TG_BOT_TOKEN: str = "",
    TG_CHAT_ID: int | str = 0,
    caption: str = "",
    attachments: list[dict | TelegramUpload] | None = None,
):
    attachments = attachments or []
    caption, photos = _caption_with_unhandled(caption, attachments)
    uploads = [
        item for item in attachments if isinstance(item, TelegramUpload) and item.field != "photo"
    ]
    if uploads or photos:
        yield from _iter_send_with_uploads(TG_BOT_TOKEN, TG_CHAT_ID, caption, photos, uploads)
    elif caption:
        yield _send_text(TG_BOT_TOKEN, TG_CHAT_ID, caption)


def send_to_telegram(
    TG_BOT_TOKEN: str = "",
    TG_CHAT_ID: int | str = 0,
    caption: str = "",
    attachments: list[dict | TelegramUpload] | None = None,
) -> tuple[TelegramReceipt, ...]:
    return tuple(iter_send_to_telegram(TG_BOT_TOKEN, TG_CHAT_ID, caption, attachments))


def _edit_receipt(response: _TelegramResponse, message_id: int) -> TelegramReceipt:
    if not response.ok:
        if response.error_code == "message_not_modified":
            return TelegramReceipt(
                method=response.method,
                ok=True,
                message_ids=(int(message_id),),
                error_code="message_not_modified",
            )
        return _failure_receipt(response)
    if response.result is True:
        result_message_id = int(message_id)
    elif isinstance(response.result, dict):
        result_message_id = response.result.get("message_id")
        if isinstance(result_message_id, bool) or not isinstance(result_message_id, int):
            result_message_id = None
    else:
        result_message_id = None
    if result_message_id is None:
        return TelegramReceipt(
            method=response.method,
            ok=False,
            error_kind="invalid_result",
            error_code="invalid_edit_result",
            ambiguous=True,
        )
    return TelegramReceipt(method=response.method, ok=True, message_ids=(result_message_id,))


def edit_telegram_text(bot_token: str, chat_id, message_id: int, text: str) -> TelegramReceipt:
    if not text:
        return TelegramReceipt(
            method="editMessageText",
            ok=False,
            error_kind="invalid_request",
            error_code="empty_text",
        )
    response = _telegram_request(
        bot_token,
        "editMessageText",
        {
            "chat_id": chat_id,
            "message_id": int(message_id),
            "text": text,
            "parse_mode": "HTML",
        },
    )
    return _edit_receipt(response, message_id)


def edit_telegram_caption(
    bot_token: str,
    chat_id,
    message_id: int,
    caption: str,
) -> TelegramReceipt:
    response = _telegram_request(
        bot_token,
        "editMessageCaption",
        {
            "chat_id": chat_id,
            "message_id": int(message_id),
            "caption": caption,
            "parse_mode": "HTML",
        },
    )
    return _edit_receipt(response, message_id)


def _delete_receipt(response: _TelegramResponse, message_ids: tuple[int, ...]):
    if not response.ok:
        if response.error_code == "message_not_found":
            return TelegramReceipt(
                method=response.method,
                ok=True,
                message_ids=message_ids,
                error_code="message_not_found",
            )
        return _failure_receipt(response)
    if response.result is not True:
        return TelegramReceipt(
            method=response.method,
            ok=False,
            error_kind="invalid_result",
            error_code="invalid_delete_result",
            ambiguous=True,
        )
    return TelegramReceipt(method=response.method, ok=True, message_ids=message_ids)


def delete_telegram_messages(
    bot_token: str,
    chat_id,
    message_ids: Iterable[int],
) -> tuple[TelegramReceipt, ...]:
    ordered_ids = tuple(dict.fromkeys(int(message_id) for message_id in message_ids))
    receipts = []
    for offset in range(0, len(ordered_ids), 100):
        chunk = ordered_ids[offset : offset + 100]
        batch_response = _telegram_request(
            bot_token,
            "deleteMessages",
            {"chat_id": chat_id, "message_ids": json.dumps(chunk)},
        )
        batch_receipt = _delete_receipt(batch_response, chunk)
        if batch_receipt.ok:
            receipts.append(batch_receipt)
            continue

        for message_id in chunk:
            response = _telegram_request(
                bot_token,
                "deleteMessage",
                {"chat_id": chat_id, "message_id": message_id},
            )
            receipts.append(_delete_receipt(response, (message_id,)))
    return tuple(receipts)


def send_monitor_message(
    bot_token: str,
    chat_id,
    text: str,
) -> bool:
    bot_name = os.getenv("BOT_NAME", os.getenv("HOSTNAME", "maxtg"))
    try:
        receipts = send_to_telegram(bot_token, chat_id, text)
        success = bool(receipts) and all(receipt.ok for receipt in receipts)
        if not success:
            error_codes = ",".join(
                receipt.error_code or "unknown" for receipt in receipts if not receipt.ok
            ) or "no_receipt"
            print(
                f"[{bot_name}] level=WARN component=telegram "
                f"event=monitor_delivery_failed error_codes={error_codes}",
                flush=True,
            )
        return success
    except Exception as error:
        print(
            f"[{bot_name}] level=WARN component=telegram "
            f"event=monitor_delivery_failed error_class={error.__class__.__name__}",
            flush=True,
        )
        return False
