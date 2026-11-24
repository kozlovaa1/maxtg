from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
from typing import Any, Iterable

import requests


TELEGRAM_HTTP_TIMEOUT = (5, 30)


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


def _known_api_error(description: object) -> str | None:
    normalized = str(description or "").lower()
    if "message to delete not found" in normalized or "message_id_invalid" in normalized:
        return "message_not_found"
    if "message is not modified" in normalized:
        return "message_not_modified"
    if "message can't be deleted" in normalized or "message cannot be deleted" in normalized:
        return "message_cannot_be_deleted"
    return None


def _telegram_request(
    bot_token: str,
    method: str,
    data: dict,
    timeout=TELEGRAM_HTTP_TIMEOUT,
) -> _TelegramResponse:
    api_url = f"https://api.telegram.org/bot{bot_token}/{method}"
    try:
        response = requests.post(api_url, data=data, timeout=timeout)
    except requests.Timeout:
        return _TelegramResponse(
            method=method,
            ok=False,
            error_kind="transport",
            error_code="timeout",
            ambiguous=True,
        )
    except requests.ConnectionError:
        return _TelegramResponse(
            method=method,
            ok=False,
            error_kind="transport",
            error_code="connection_error",
            ambiguous=True,
        )
    except requests.RequestException:
        return _TelegramResponse(
            method=method,
            ok=False,
            error_kind="transport",
            error_code="request_error",
            ambiguous=True,
        )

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
    known_error = _known_api_error(payload.get("description"))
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


def _caption_with_unhandled(caption: str, attachments: Iterable[dict]) -> tuple[str, list[dict]]:
    photos = []
    unhandled = []
    for attach in attachments:
        if attach.get("_type") == "PHOTO" and attach.get("baseUrl"):
            photos.append(attach)
        else:
            unhandled.append(attach)
    if unhandled:
        suffix = "Необработанные файлы: " + ", ".join(handle_attach(item) for item in unhandled)
        caption = f"{caption}\n\n{suffix}" if caption else suffix
    return caption, photos


def fits_telegram_message(html: str, attachments: Iterable[dict]) -> bool:
    content, photos = _caption_with_unhandled(html, attachments)
    limit = 1024 if photos else 4096
    # Count the HTML and entities too, so the check errs on the side of omitting the title.
    return len(content.encode("utf-16-le", errors="surrogatepass")) // 2 <= limit


def _send_photo_chunk(bot_token: str, chat_id, caption: str, photos: list[dict]):
    if len(photos) == 1:
        payload = {"chat_id": chat_id, "photo": photos[0]["baseUrl"]}
        if caption:
            payload.update({"caption": caption, "parse_mode": "HTML"})
        response = _telegram_request(bot_token, "sendPhoto", payload)
        return _message_receipt(response, 1)

    media = []
    for index, attach in enumerate(photos):
        item = {"type": "photo", "media": attach["baseUrl"]}
        if index == 0 and caption:
            item.update({"caption": caption, "parse_mode": "HTML"})
        media.append(item)
    response = _telegram_request(
        bot_token,
        "sendMediaGroup",
        {"chat_id": chat_id, "media": json.dumps(media)},
    )
    return _message_receipt(response, len(photos))


def iter_send_to_telegram(
    TG_BOT_TOKEN: str = "",
    TG_CHAT_ID: int | str = 0,
    caption: str = "",
    attachments: list[dict] | None = None,
):
    caption, photos = _caption_with_unhandled(caption, attachments or [])
    if not photos:
        if not caption:
            return
        response = _telegram_request(
            TG_BOT_TOKEN,
            "sendMessage",
            {"chat_id": TG_CHAT_ID, "text": caption, "parse_mode": "HTML"},
        )
        yield _message_receipt(response, 1)
        return

    for offset in range(0, len(photos), 10):
        chunk = photos[offset : offset + 10]
        yield _send_photo_chunk(
            TG_BOT_TOKEN,
            TG_CHAT_ID,
            caption if offset == 0 else "",
            chunk,
        )


def send_to_telegram(
    TG_BOT_TOKEN: str = "",
    TG_CHAT_ID: int | str = 0,
    caption: str = "",
    attachments: list[dict] | None = None,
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
