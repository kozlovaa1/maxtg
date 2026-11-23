import html
import os
from pathlib import Path
import threading

from dotenv import load_dotenv

from max import MaxClient as Client
from message_store import MessageStore
from message_sync import MessageSynchronizer
from monitor_throttle import is_login_token_error, should_send_login_token_alert
from routing import parse_max_chat_ids, parse_tg_chat_map, telegram_create_target_for
from telegram import send_monitor_message, send_to_telegram, telegram_post_link


load_dotenv()

MAX_TOKEN = os.getenv("MAX_TOKEN")
MAX_CHAT_IDS, MAX_CHAT_IDS_WARNINGS = parse_max_chat_ids(os.getenv("MAX_CHAT_IDS"))

TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN")
TG_CHAT_ID = os.getenv("TG_CHAT_ID")
TG_CHAT_MAP, TG_CHAT_MAP_WARNINGS = parse_tg_chat_map(os.getenv("TG_CHAT_MAP"))
TG_PRIVATE_CHAT_ID = os.getenv("TG_PRIVATE_CHAT_ID", "").strip() or None
TRACKED_MAX_CHAT_IDS = set(MAX_CHAT_IDS) | set(TG_CHAT_MAP)
MONITOR_ID = os.getenv("MONITOR_ID")
MONITOR_DEBUG = os.getenv("MONITOR_DEBUG", "").lower() in ("1", "true", "yes", "on")
BOT_NAME = os.getenv("BOT_NAME", os.getenv("HOSTNAME", "maxtg"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
configured_message_map_path = os.getenv("MESSAGE_MAP_DB_PATH")
MESSAGE_MAP_DB_PATH = configured_message_map_path or "./data/message-map.sqlite3"

if configured_message_map_path is None and Path("/.dockerenv").exists():
    print(
        f"[{BOT_NAME}] level=WARN component=message_store "
        "event=ephemeral_default_path path=./data/message-map.sqlite3",
        flush=True,
    )

if (
    not MAX_TOKEN
    or not TG_BOT_TOKEN
    or (not TRACKED_MAX_CHAT_IDS and not TG_PRIVATE_CHAT_ID)
    or (not TG_CHAT_ID and not TG_CHAT_MAP and not TG_PRIVATE_CHAT_ID)
):
    print("Ошибка в .env, перепроверьтье", flush=True)

for warning in MAX_CHAT_IDS_WARNINGS:
    print(
        f"[{BOT_NAME}] MAX_CHAT_IDS warning: "
        f"entry={warning['position']} reason={warning['reason']}",
        flush=True,
    )

for warning in TG_CHAT_MAP_WARNINGS:
    print(
        f"[{BOT_NAME}] TG_CHAT_MAP warning: "
        f"entry={warning['position']} reason={warning['reason']}",
        flush=True,
    )


def monitor_event(title: str, text: str = ""):
    title = f"[{BOT_NAME}] {title}"
    print(f"{title}: {text}" if text else title, flush=True)
    if is_login_token_error(title, text) and not should_send_login_token_alert():
        return
    if MONITOR_ID:
        body = f"<b>{html.escape(title)}</b>"
        if text:
            body += f"\n<pre>{html.escape(text)}</pre>"
        send_monitor_message(TG_BOT_TOKEN, MONITOR_ID, body)


def monitor_debug(text: str):
    if MONITOR_DEBUG:
        monitor_event("Max debug", text)


def notify_manual_delete(chat_id, message_ids):
    if not TG_PRIVATE_CHAT_ID:
        return
    for message_id in message_ids:
        link = telegram_post_link(chat_id, message_id)
        if not link:
            print(f"[{BOT_NAME}] level=WARN event=manual_delete_link_unavailable", flush=True)
            continue
        receipts = send_to_telegram(
            TG_BOT_TOKEN, TG_PRIVATE_CHAT_ID,
            f"Сообщение удалено в MAX, но бот не смог удалить публикацию в Telegram. "
            f"Пожалуйста, удалите её вручную:\n{link}",
        )
        if not receipts or any(not receipt.ok for receipt in receipts):
            print(f"[{BOT_NAME}] level=ERROR event=manual_delete_notification_failed", flush=True)


def resolve_create_target(active_client: Client, event):
    chat_type = event.chat_type
    chat_type_source = event.chat_type_source
    requires_chat_type_lookup = (
        event.chat_id not in TG_CHAT_MAP
        and event.chat_id not in TRACKED_MAX_CHAT_IDS
        and TG_PRIVATE_CHAT_ID is not None
        and chat_type == "UNKNOWN"
    )
    if requires_chat_type_lookup:
        chat_type, chat_type_source = active_client.get_chat_type(event.chat_id)

    target, route = telegram_create_target_for(
        event.chat_id,
        chat_type,
        TG_CHAT_MAP,
        TRACKED_MAX_CHAT_IDS,
        TG_CHAT_ID,
        TG_PRIVATE_CHAT_ID,
    )
    if LOG_LEVEL == "DEBUG":
        print(
            f"[{BOT_NAME}] level=DEBUG component=routing event=create_target_resolved "
            f"chat_id={event.chat_id} chat_type={chat_type} "
            f"chat_type_source={chat_type_source} tg_route={route}",
            flush=True,
        )
    return target, route


message_store = MessageStore(MESSAGE_MAP_DB_PATH)
message_store.initialize()
client = Client(MAX_TOKEN)
message_sync = MessageSynchronizer(
    message_store,
    TG_BOT_TOKEN,
    resolve_create_target,
    monitor_callback=monitor_event,
    debug_callback=monitor_debug,
    manual_delete_callback=notify_manual_delete,
)
message_sync.start_reconciliation()


@client.on_connect
def onconnect():
    if client.me is not None:
        print(
            f"Имя: {client.me.contact.names[0].name}, "
            f"Номер: {client.me.contact.phone} | ID: {client.me.contact.id}"
        )


@client.on_error
def onerror(key: str, text: str):
    monitor_event(f"Max problem: {key}", text)


@client.on_message_event
def onmessage_event(active_client: Client, event):
    message_sync.handle_event(active_client, event)


try:
    client.run()
except Exception as error:
    print(f"[{BOT_NAME}] Max startup failed: {error}", flush=True)
    raise

threading.Event().wait()
