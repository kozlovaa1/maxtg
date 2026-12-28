import contextlib
import io
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

import requests

from message_store import MessageStore
from message_sync import (
    MessageSynchronizer,
    RenderedMessage,
    classify_telegram_failure,
    render_max_message,
)
from telegram import TELEGRAM_UPLOAD_LIMIT, TelegramReceipt, TelegramUpload, iter_send_to_telegram


def event(
    event_type,
    revision=100,
    message_id="max-1",
    chat_id=10,
    chat_type="UNKNOWN",
    chat_type_source="unknown",
):
    return SimpleNamespace(
        event_type=event_type,
        revision=revision,
        message_id=message_id,
        chat_id=chat_id,
        chat_type=chat_type,
        chat_type_source=chat_type_source,
    )


def rendered(content="content-new", media="media-a", has_content=True, attachments=()):
    return RenderedMessage(
        html="rendered-html",
        attachments=tuple(attachments),
        content_fingerprint=content,
        media_fingerprint=media,
        has_source_content=has_content,
    )


def user(contact_id, name):
    return SimpleNamespace(
        contact=SimpleNamespace(
            id=contact_id,
            names=[SimpleNamespace(name=name)],
        )
    )


def message(sender, sender_name, chat_id=10):
    return SimpleNamespace(
        sender=sender,
        user=user(sender, sender_name),
        chat=SimpleNamespace(id=chat_id),
        text="message text",
        attaches=(),
        kwargs={},
    )


class MessageSynchronizerTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "map.sqlite3"
        self.store = MessageStore(self.db_path, now_ms=lambda: 1000)
        self.store._log_level = "ERROR"
        self.store.initialize()
        self.hydrated = []
        self.routes = []
        self.sent = []
        self.edited_text = []
        self.edited_caption = []
        self.deleted = []
        self.render_chat_types = []
        self.current_render = rendered()

        def resolve_target(client, max_event):
            self.routes.append((client, max_event.chat_id, max_event.chat_type))
            return "-100-current", "mapped"

        def hydrate(_client, max_event):
            self.hydrated.append(max_event.event_type)
            return object()

        def render(_client, _message, _chat_type="UNKNOWN"):
            self.render_chat_types.append(_chat_type)
            return self.current_render

        def send_iter(_token, chat_id, html, attachments):
            self.sent.append((chat_id, html, len(attachments)))
            yield TelegramReceipt(
                method="sendMessage",
                ok=True,
                message_ids=(501,),
                telegram_sent_at=900,
            )

        def edit_text(_token, chat_id, message_id, html):
            self.edited_text.append((chat_id, message_id, html))
            return TelegramReceipt(method="editMessageText", ok=True, message_ids=(message_id,))

        def edit_caption(_token, chat_id, message_id, html):
            self.edited_caption.append((chat_id, message_id, html))
            return TelegramReceipt(
                method="editMessageCaption", ok=True, message_ids=(message_id,)
            )

        def delete_messages(_token, chat_id, message_ids):
            message_ids = tuple(message_ids)
            self.deleted.append((chat_id, message_ids))
            return (
                TelegramReceipt(method="deleteMessages", ok=True, message_ids=message_ids),
            )

        self.sync = MessageSynchronizer(
            self.store,
            "token",
            resolve_target,
            hydrate_message=hydrate,
            render_message=render,
            send_iter=send_iter,
            edit_text=edit_text,
            edit_caption=edit_caption,
            delete_messages=delete_messages,
            now_ms=lambda: 1000,
            sleep=lambda _seconds: None,
        )
        self.sync._log_level = "ERROR"

    def tearDown(self):
        self.temp_dir.cleanup()

    def seed_mapping(
        self,
        *,
        message_id="max-1",
        target="-100-stored",
        revision=100,
        content="content-old",
        media="media-a",
        editable_kind="text",
        telegram_ids=(501,),
        telegram_sent_at=900,
    ):
        reservation = self.store.reserve_create(
            10, message_id, target, revision, content, media
        )
        self.assertTrue(reservation.reserved)
        self.assertTrue(
            self.store.checkpoint_create(
                reservation.operation_id,
                telegram_ids,
                editable_message_id=telegram_ids[0],
                editable_kind=editable_kind,
                telegram_sent_at=telegram_sent_at,
                final=True,
            )
        )

    def test_create_is_persisted_and_replay_does_not_send_or_hydrate(self):
        first = self.sync.handle_event(None, event("created"))
        second = self.sync.handle_event(None, event("created"))

        self.assertEqual("created", first.action)
        self.assertEqual("ignored_duplicate", second.action)
        self.assertEqual(1, len(self.sent))
        self.assertEqual(["created"], self.hydrated)
        record = self.store.get(10, "max-1")
        self.assertEqual("active", record.sync_state)
        self.assertEqual("-100-current", record.tg_chat_id)
        self.assertEqual((501,), record.tg_message_ids)

    def test_create_checkpoints_first_chunk_before_requesting_second(self):
        observed_states = []

        def send_iter(_token, _chat_id, _html, _attachments):
            yield TelegramReceipt(
                method="sendMediaGroup", ok=True, message_ids=(501, 502)
            )
            observed_states.append(self.store.get(10, "max-1").sync_state)
            yield TelegramReceipt(method="sendPhoto", ok=True, message_ids=(503,))

        self.sync.send_iter = send_iter

        result = self.sync.handle_event(None, event("created"))

        self.assertEqual("created", result.action)
        self.assertEqual(["partial_create"], observed_states)
        self.assertEqual((501, 502, 503), self.store.get(10, "max-1").tg_message_ids)

    def test_ambiguous_later_create_chunk_keeps_confirmed_ids_without_resend(self):
        def send_iter(_token, _chat_id, _html, _attachments):
            yield TelegramReceipt(
                method="sendMediaGroup", ok=True, message_ids=(501, 502)
            )
            yield TelegramReceipt(
                method="sendPhoto",
                ok=False,
                error_kind="transport",
                error_code="timeout",
                ambiguous=True,
            )

        self.sync.send_iter = send_iter

        failed = self.sync.handle_event(None, event("created"))
        replay = self.sync.handle_event(None, event("created"))

        self.assertEqual("uncertain_create", failed.sync_state)
        self.assertEqual("ignored_duplicate", replay.action)
        self.assertEqual((501, 502), self.store.get(10, "max-1").tg_message_ids)

    def test_edit_text_uses_stored_target_without_route_lookup(self):
        self.seed_mapping()

        result = self.sync.handle_event(None, event("edited", revision=120))

        self.assertEqual("edited", result.action)
        self.assertEqual([("-100-stored", 501, "rendered-html")], self.edited_text)
        self.assertEqual([], self.routes)
        self.assertEqual("content-new", self.store.get(10, "max-1").content_fingerprint)

    def test_edit_caption_selects_caption_method(self):
        self.seed_mapping(editable_kind="caption", telegram_ids=(501, 502))

        result = self.sync.handle_event(None, event("edited", revision=120))

        self.assertEqual("edited", result.action)
        self.assertEqual([("-100-stored", 501, "rendered-html")], self.edited_caption)
        self.assertEqual([], self.edited_text)

    def test_edit_caption_ignores_refreshed_photo_delivery_url(self):
        original = render_max_message(
            None,
            SimpleNamespace(
                text="caption-before",
                attaches=(
                    {
                        "_type": "PHOTO",
                        "photoId": 7001,
                        "baseUrl": "https://cdn.example/photo/7001?signature=old",
                    },
                ),
                user=None,
                kwargs={},
            ),
        )
        edited = render_max_message(
            None,
            SimpleNamespace(
                text="caption-after",
                attaches=(
                    {
                        "_type": "PHOTO",
                        "photoId": 7001,
                        "baseUrl": "https://cdn.example/photo/7001?signature=new",
                    },
                ),
                user=None,
                kwargs={},
            ),
        )
        self.seed_mapping(
            media=original.media_fingerprint,
            editable_kind="caption",
            telegram_ids=(501,),
        )
        self.current_render = edited

        result = self.sync.handle_event(None, event("edited", revision=120))

        self.assertEqual("edited", result.action)
        self.assertEqual([("-100-stored", 501, edited.html)], self.edited_caption)

    def test_edit_with_same_fingerprint_is_noop(self):
        self.seed_mapping(content="content-new", media="media-a")

        result = self.sync.handle_event(None, event("edited", revision=120))

        self.assertEqual("ignored_duplicate", result.action)
        self.assertEqual([], self.edited_text)
        self.assertEqual(120, self.store.get(10, "max-1").max_revision)

    def test_media_change_is_rejected_without_telegram_edit(self):
        self.seed_mapping(media="media-a")
        self.current_render = rendered(media="media-b")

        result = self.sync.handle_event(None, event("edited", revision=120))

        self.assertEqual("edit_rejected", result.action)
        self.assertEqual("unsupported_media_change", result.error_code)
        self.assertEqual([], self.edited_text)
        record = self.store.get(10, "max-1")
        self.assertEqual(120, record.max_revision)
        self.assertEqual("media-a", record.media_fingerprint)

    def test_empty_plain_text_edit_is_rejected(self):
        self.seed_mapping()
        self.current_render = rendered(has_content=False)

        result = self.sync.handle_event(None, event("edited", revision=120))

        self.assertEqual("edit_rejected", result.action)
        self.assertEqual("empty_text", result.error_code)
        self.assertEqual([], self.edited_text)

    def test_remove_deletes_all_parts_using_stored_target_without_hydration(self):
        self.seed_mapping(telegram_ids=(501, 502, 503), editable_kind="caption")

        result = self.sync.handle_event(None, event("removed", revision=120))

        self.assertEqual("deleted", result.action)
        self.assertEqual([("-100-stored", (501, 502, 503))], self.deleted)
        self.assertEqual([], self.hydrated)
        self.assertEqual([], self.routes)
        self.assertEqual("deleted", self.store.get(10, "max-1").sync_state)

        replay = self.sync.handle_event(None, event("removed", revision=120))
        self.assertEqual("ignored_duplicate", replay.action)
        self.assertEqual(1, len(self.deleted))

    def test_group_create_then_remove_deletes_forwarded_message(self):
        created = self.sync.handle_event(None, event("created", chat_type="CHAT"))
        self.sync.resolve_target = lambda *_args: self.fail("remove must use stored target")

        removed = self.sync.handle_event(None, event("removed", revision=120, chat_type="CHAT"))

        self.assertEqual("created", created.action)
        self.assertEqual("deleted", removed.action)
        self.assertEqual([("-100-current", (501,))], self.deleted)
        self.assertEqual("deleted", self.store.get(10, "max-1").sync_state)

    def test_missing_edit_and_remove_do_not_hydrate_or_create(self):
        edit_result = self.sync.handle_event(None, event("edited"))
        remove_result = self.sync.handle_event(None, event("removed"))

        self.assertEqual("ignored_missing_mapping", edit_result.action)
        self.assertEqual("ignored_missing_mapping", remove_result.action)
        self.assertEqual([], self.hydrated)
        self.assertIsNone(self.store.get(10, "max-1"))

    def test_unrouted_create_does_not_hydrate(self):
        self.sync.resolve_target = lambda _client, _event: (None, "ignored_not_tracked")

        result = self.sync.handle_event(None, event("created"))

        self.assertEqual("ignored_no_route", result.action)
        self.assertEqual([], self.hydrated)

    def test_create_resolver_receives_client_and_dialog_metadata_once(self):
        active_client = object()

        result = self.sync.handle_event(
            active_client,
            event("created", chat_type="DIALOG", chat_type_source="lookup"),
        )
        duplicate = self.sync.handle_event(
            active_client,
            event("created", chat_type="DIALOG", chat_type_source="lookup"),
        )

        self.assertEqual("created", result.action)
        self.assertEqual("ignored_duplicate", duplicate.action)
        self.assertEqual([(active_client, 10, "DIALOG")], self.routes)

    def test_private_target_is_stored_for_retry_edit_and_remove(self):
        self.sync.resolve_target = lambda _client, _event: (
            "-100-private",
            "private_dialog",
        )
        self.sync.send_iter = lambda *_args: (
            TelegramReceipt(
                method="sendMessage",
                ok=False,
                error_kind="api",
                error_code="telegram_500",
            ),
        )

        failed = self.sync.handle_event(None, event("created"))

        self.assertEqual("create_failed", failed.sync_state)
        self.assertEqual("-100-private", self.store.get(10, "max-1").tg_chat_id)
        self.assertEqual("DIALOG", self.store.get(10, "max-1").source_chat_type)
        self.assertEqual(["DIALOG"], self.render_chat_types)

        retry_sends = []

        def retry_send(_token, chat_id, _html, _attachments):
            retry_sends.append(chat_id)
            yield TelegramReceipt(
                method="sendMessage", ok=True, message_ids=(501,), telegram_sent_at=900
            )

        self.sync.resolve_target = lambda *_args: self.fail("retry must use stored target")
        self.sync.send_iter = retry_send
        retried = self.sync.handle_event(None, event("created", chat_type="CHANNEL"))
        self.current_render = rendered(content="content-edited")
        edited = self.sync.handle_event(None, event("edited", revision=120))
        removed = self.sync.handle_event(None, event("removed", revision=130))

        self.assertEqual("created", retried.action)
        self.assertEqual(["-100-private"], retry_sends)
        self.assertEqual("edited", edited.action)
        self.assertEqual("deleted", removed.action)
        self.assertEqual(["DIALOG", "DIALOG", "DIALOG"], self.render_chat_types)
        self.assertEqual([("-100-private", 501, "rendered-html")], self.edited_text)
        self.assertEqual([("-100-private", (501,))], self.deleted)

    def test_render_dialog_incoming_message_shows_sender_and_self(self):
        client = SimpleNamespace(me=user(1, "Я"))

        result = render_max_message(
            client,
            message(2, "Алиса"),
            "DIALOG",
        )

        self.assertEqual("<b>От: Алиса → Кому: Я</b>\nmessage text", result.html)

    def test_render_dialog_outgoing_message_shows_cached_peer(self):
        class Client:
            def __init__(self):
                self.me = user(1, "Я")
                self.calls = []

            def get_user(self, *, chat_id, _f):
                self.calls.append((chat_id, _f))
                return user(2, "Алиса")

        client = Client()
        outgoing = message(1, "Я", chat_id=99)

        first = render_max_message(client, outgoing, "DIALOG")
        second = render_max_message(client, outgoing, "DIALOG")

        self.assertEqual("<b>От: Я → Кому: Алиса</b>\nmessage text", first.html)
        self.assertEqual(first.html, second.html)
        self.assertEqual([(99, 1)], client.calls)

    def test_render_group_message_keeps_sender_only(self):
        client = SimpleNamespace(me=user(1, "Я"))

        result = render_max_message(client, message(2, "Алиса"), "CHAT")

        self.assertEqual("<b>Алиса</b>\nmessage text", result.html)

    def test_render_group_and_channel_escape_chat_title(self):
        client = SimpleNamespace(get_cached_chat_title=lambda chat_id: "A & <B>")
        for chat_type in ("CHAT", "CHANNEL"):
            with self.subTest(chat_type=chat_type):
                rendered = render_max_message(client, message(2, "Алиса"), chat_type)
                self.assertEqual("<b>Алиса · A &amp; &lt;B&gt;</b>\nmessage text", rendered.html)

    def test_render_keeps_sender_when_chat_title_would_overflow_caption(self):
        client = SimpleNamespace(get_cached_chat_title=lambda chat_id: "Group " * 20)
        photo_message = message(2, "Алиса")
        photo_message.text = "x" * 1000
        photo_message.attaches = [{"_type": "PHOTO", "baseUrl": "https://example.test/image"}]

        rendered = render_max_message(client, photo_message, "CHAT")

        self.assertEqual(f"<b>Алиса</b>\n{photo_message.text}", rendered.html)

    def test_title_is_used_for_photo_create_and_edit(self):
        client = SimpleNamespace(get_cached_chat_title=lambda chat_id: "Тестовая группа")
        source = message(2, "Алиса")
        source.attaches = [{"_type": "PHOTO", "baseUrl": "https://example.test/image"}]
        self.sync.hydrate_message = lambda client, event: source
        self.sync.render_message = render_max_message
        sent = []

        def send_photo(token, chat_id, html, attachments):
            sent.append(html)
            yield TelegramReceipt(method="sendPhoto", ok=True, message_ids=(501,))

        self.sync.send_iter = send_photo
        self.sync.handle_event(client, event("created", chat_type="CHAT"))
        source.text = "edited text"
        self.sync.handle_event(client, event("edited", revision=120))

        self.assertEqual(["<b>Алиса · Тестовая группа</b>\nmessage text"], sent)
        self.assertEqual(
            [("-100-current", 501, "<b>Алиса · Тестовая группа</b>\nedited text")],
            self.edited_caption,
        )

    @mock.patch("telegram._telegram_post")
    def test_photo_upload_read_timeout_does_not_send_url_or_replay(self, post):
        url = "https://i.oneme.ru/i?private"
        self.current_render = rendered(attachments=[{"_type": "PHOTO", "baseUrl": url}])
        self.sync.send_iter = iter_send_to_telegram
        stream = io.BytesIO(b"image")
        client = SimpleNamespace(
            open_attachment=mock.Mock(return_value=stream),
            transfer_while_receiving=mock.Mock(side_effect=lambda transfer: transfer()),
        )
        post.side_effect = requests.ReadTimeout()
        self.assertEqual("uncertain_create", self.sync.handle_event(client, event("created")).sync_state)
        self.assertEqual("ignored_duplicate", self.sync.handle_event(client, event("created")).action)
        client.open_attachment.assert_called_once_with(url, 10_000_000, "PHOTO")
        client.transfer_while_receiving.assert_called_once()
        post.assert_called_once()
        self.assertTrue(post.call_args.args[0].endswith("/sendPhoto"))
        self.assertNotIn(url, repr(post.call_args.kwargs["data"]))
        self.assertIs(stream, post.call_args.kwargs["files"]["photo"][1])
        self.assertEqual((5, 60), post.call_args.kwargs["timeout"])
        self.assertTrue(stream.closed)

    @mock.patch("telegram._telegram_post")
    def test_forwarded_file_uses_received_message_and_nested_file_id(self, post):
        source = message(2, "Алиса")
        source.kwargs["link"] = {
            "type": "FORWARD",
            "chatId": 20,
            "message": {
                "id": 789,
                "attaches": [{"_type": "FILE", "fileId": 42, "name": "manual.docx"}],
            },
        }
        client = SimpleNamespace(
            resolve_attachment_url=mock.Mock(return_value="https://fd.oneme.ru/test"),
            open_attachment=lambda *_args: io.BytesIO(b"document"),
            transfer_while_receiving=lambda transfer: transfer(),
        )
        self.sync.hydrate_message = lambda *_args: source
        self.sync.render_message = render_max_message
        self.sync.send_iter = iter_send_to_telegram
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"ok": True, "result": {"message_id": 501}}

        result = self.sync.handle_event(client, event("created", chat_id=10, message_id="123"))

        client.resolve_attachment_url.assert_called_once_with(10, "123", ("FILE", "fileId", 42))
        self.assertEqual("created", result.action)
        post.assert_called_once()
        self.assertTrue(post.call_args.args[0].endswith("/sendDocument"))
        self.assertEqual("manual.docx", post.call_args.kwargs["files"]["document"][0])

    def test_file_caption_edit_and_delete_use_all_confirmed_messages(self):
        source = message(2, "Алиса")
        source.attaches = [
            {"_type": "FILE", "fileId": 2, "token": "old-token"},
            {"_type": "PHOTO", "photoId": 3, "baseUrl": "https://example.test/photo"},
        ]
        client = SimpleNamespace(
            resolve_attachment_url=lambda *_args: "https://fd.oneme.ru/test",
            transfer_while_receiving=lambda transfer: transfer(),
            open_attachment=lambda *_args: io.BytesIO(b"document"),
        )
        self.sync.hydrate_message = lambda *_args: source
        self.sync.render_message = render_max_message

        def send_parts(_token, _chat_id, _html, attachments):
            self.assertIsInstance(attachments[0], TelegramUpload)
            yield TelegramReceipt(method="sendPhoto", ok=True, message_ids=(501,))
            self.assertEqual((501,), self.store.get(10, "max-1").tg_message_ids)
            yield TelegramReceipt(method="sendDocument", ok=True, message_ids=(502,))

        self.sync.send_iter = send_parts
        self.assertEqual("created", self.sync.handle_event(client, event("created")).action)
        source.attaches[0]["token"] = "refreshed-token"
        source.text = "edited"
        self.assertEqual("edited", self.sync.handle_event(client, event("edited", 120)).action)
        self.assertEqual([("-100-current", 501, "<b>Алиса</b>\nedited")], self.edited_caption)
        self.assertEqual("deleted", self.sync.handle_event(client, event("removed", 130)).action)
        self.assertEqual([("-100-current", (501, 502))], self.deleted)

    def test_existing_file_mapping_with_legacy_fingerprint_can_be_edited(self):
        source = message(2, "Алиса")
        source.attaches = [{"_type": "FILE", "fileId": 2, "token": "old-token"}]
        current = render_max_message(None, source)
        self.seed_mapping(media=current.legacy_media_fingerprint, editable_kind="caption")
        self.sync.hydrate_message = lambda *_args: source
        self.sync.render_message = render_max_message

        self.assertEqual("edited", self.sync.handle_event(None, event("edited", 120)).action)
        self.assertEqual([("-100-stored", 501, current.html)], self.edited_caption)

    def test_oversized_file_does_not_request_url(self):
        def unexpected_lookup(*_args):
            self.fail("An oversized attachment cannot be sent")

        client = SimpleNamespace(resolve_attachment_url=unexpected_lookup)
        attachment = {"_type": "FILE", "fileId": 2, "size": TELEGRAM_UPLOAD_LIMIT + 1}
        self.current_render = rendered(attachments=[attachment])

        self.assertEqual("created", self.sync.handle_event(client, event("created")).action)

    def test_lifecycle_log_has_route_and_type_metadata_without_message_content(self):
        self.sync._log_level = "DEBUG"
        self.current_render = RenderedMessage(
            html="private-message-content",
            attachments=(),
            content_fingerprint="content-private",
            media_fingerprint="media-a",
            has_source_content=True,
        )
        output = io.StringIO()

        with contextlib.redirect_stdout(output):
            result = self.sync.handle_event(
                None,
                event("created", chat_type="DIALOG", chat_type_source="lookup"),
            )

        log_output = output.getvalue()
        self.assertEqual("created", result.action)
        self.assertIn("chat_type=DIALOG", log_output)
        self.assertIn("chat_type_source=lookup", log_output)
        self.assertIn("tg_route=mapped", log_output)
        self.assertNotIn("private-message-content", log_output)

    def test_edit_and_remove_do_not_invoke_create_resolver(self):
        self.seed_mapping()

        self.sync.handle_event(None, event("edited", revision=120, chat_type="DIALOG"))
        self.sync.handle_event(None, event("removed", revision=130, chat_type="DIALOG"))

        self.assertEqual([], self.routes)

    def test_stale_edit_does_not_hydrate_or_call_telegram(self):
        self.seed_mapping(revision=200)

        result = self.sync.handle_event(None, event("edited", revision=150))

        self.assertEqual("ignored_stale", result.action)
        self.assertEqual([], self.hydrated)
        self.assertEqual([], self.edited_text)

    def test_failure_classification(self):
        cases = (
            (TelegramReceipt(method="x", ok=True), "converged"),
            (
                TelegramReceipt(
                    method="x", ok=False, error_kind="transport", error_code="timeout"
                ),
                "transient",
            ),
            (
                TelegramReceipt(method="x", ok=False, error_kind="api", error_code="telegram_429"),
                "transient",
            ),
            (
                TelegramReceipt(method="x", ok=False, error_kind="api", error_code="telegram_503"),
                "transient",
            ),
            (
                TelegramReceipt(
                    method="x", ok=False, error_kind="api", error_code="message_cannot_be_deleted"
                ),
                "permanent",
            ),
        )
        for receipt, expected in cases:
            with self.subTest(error_code=receipt.error_code):
                self.assertEqual(expected, classify_telegram_failure(receipt))

    def test_edit_retries_transient_failures_and_honors_capped_retry_after(self):
        self.seed_mapping()
        sleeps = []
        receipts = iter(
            (
                TelegramReceipt(
                    method="editMessageText",
                    ok=False,
                    error_kind="api",
                    error_code="telegram_429",
                    retry_after=4,
                ),
                TelegramReceipt(
                    method="editMessageText",
                    ok=False,
                    error_kind="api",
                    error_code="telegram_500",
                ),
                TelegramReceipt(method="editMessageText", ok=True, message_ids=(501,)),
            )
        )
        self.sync.edit_text = lambda *_args: next(receipts)
        self.sync.sleep = sleeps.append

        result = self.sync.handle_event(None, event("edited", revision=120))

        self.assertEqual("edited", result.action)
        self.assertEqual([4, 2], sleeps)
        self.assertEqual("active", self.store.get(10, "max-1").sync_state)

    def test_long_retry_after_is_scheduled_without_blocking_inline_retry(self):
        self.seed_mapping()
        calls = []
        sleeps = []

        def edit_text(*_args):
            calls.append(True)
            return TelegramReceipt(
                method="editMessageText",
                ok=False,
                error_kind="api",
                error_code="telegram_429",
                retry_after=20,
            )

        self.sync.edit_text = edit_text
        self.sync.sleep = sleeps.append

        result = self.sync.handle_event(None, event("edited", revision=120))

        self.assertEqual("edit_failed", result.action)
        self.assertEqual(1, len(calls))
        self.assertEqual([], sleeps)
        self.assertEqual(21000, self.store.get(10, "max-1").next_retry_at)

    def test_permanent_edit_failure_is_not_retried(self):
        self.seed_mapping()
        calls = []

        def edit_text(*_args):
            calls.append(True)
            return TelegramReceipt(
                method="editMessageText",
                ok=False,
                error_kind="api",
                error_code="telegram_400",
            )

        self.sync.edit_text = edit_text

        result = self.sync.handle_event(None, event("edited", revision=120))

        self.assertEqual("edit_failed", result.action)
        self.assertEqual(1, len(calls))
        record = self.store.get(10, "max-1")
        self.assertEqual(1, record.retry_count)
        self.assertIsNone(record.next_retry_at)

    def test_newer_edit_replaces_failed_pending_edit(self):
        self.seed_mapping()
        self.sync.edit_text = lambda *_args: TelegramReceipt(
            method="editMessageText",
            ok=False,
            error_kind="api",
            error_code="telegram_400",
        )
        self.current_render = rendered(content="failed-content")
        self.sync.handle_event(None, event("edited", revision=120))
        self.current_render = rendered(content="newer-content")
        self.sync.edit_text = lambda *_args: TelegramReceipt(
            method="editMessageText", ok=True, message_ids=(501,)
        )

        result = self.sync.handle_event(None, event("edited", revision=130))

        self.assertEqual("edited", result.action)
        record = self.store.get(10, "max-1")
        self.assertEqual(130, record.max_revision)
        self.assertEqual("newer-content", record.content_fingerprint)

    def test_transient_delete_survives_restart_and_reconciliation_converges(self):
        self.seed_mapping(telegram_sent_at=0)
        now = [1000]
        self.sync.now_ms = lambda: now[0]
        self.sync.delete_messages = lambda *_args: (
            TelegramReceipt(
                method="deleteMessage",
                ok=False,
                error_kind="api",
                error_code="telegram_500",
            ),
        )

        failed = self.sync.handle_event(None, event("removed", revision=120))

        self.assertEqual("delete_failed", failed.action)
        scheduled = self.store.get(10, "max-1")
        self.assertIsNotNone(scheduled.next_retry_at)
        reopened = MessageStore(self.db_path, now_ms=lambda: now[0])
        reopened._log_level = "ERROR"
        reopened.initialize()
        now[0] = scheduled.next_retry_at
        reconciled_calls = []

        def delete_success(_token, chat_id, message_ids):
            reconciled_calls.append((chat_id, tuple(message_ids)))
            return (
                TelegramReceipt(
                    method="deleteMessages", ok=True, message_ids=tuple(message_ids)
                ),
            )

        restarted = MessageSynchronizer(
            reopened,
            "token",
            lambda _client, _event: (None, "unused"),
            delete_messages=delete_success,
            now_ms=lambda: now[0],
            sleep=lambda _seconds: None,
        )
        restarted._log_level = "ERROR"

        results = restarted.reconcile_pending_deletes()

        self.assertEqual(1, len(results))
        self.assertEqual("deleted", results[0].action)
        self.assertEqual([("-100-stored", (501,))], reconciled_calls)
        self.assertEqual("deleted", reopened.get(10, "max-1").sync_state)

    def test_expired_delete_is_terminal_without_http_and_not_reconciled_again(self):
        self.seed_mapping(telegram_sent_at=0)
        now = self.sync._DELETE_WINDOW_MS
        self.sync.now_ms = lambda: now
        self.sync.get_chat_type = lambda *_args: ("private", None)
        calls = []
        self.sync.delete_messages = lambda *_args: calls.append(True)

        result = self.sync.handle_event(None, event("removed", revision=120))

        self.assertEqual("delete_deadline_expired", result.error_code)
        self.assertEqual([], calls)
        record = self.store.get(10, "max-1")
        self.assertEqual("delete_failed", record.sync_state)
        self.assertIsNone(record.next_retry_at)
        self.assertEqual((), self.sync.reconcile_pending_deletes())

    def test_expired_channel_delete_is_attempted_and_uses_stored_target(self):
        self.seed_mapping(telegram_sent_at=0)
        self.sync.now_ms = lambda: self.sync._DELETE_WINDOW_MS + 1
        self.sync.get_chat_type = lambda *_args: ("channel", None)

        result = self.sync.handle_event(None, event("removed", revision=120, chat_type="CHAT"))

        self.assertEqual("deleted", result.action)
        self.assertEqual([("-100-stored", (501,))], self.deleted)

    def test_expired_channel_lookup_failure_is_retried(self):
        self.seed_mapping(telegram_sent_at=0)
        now = [self.sync._DELETE_WINDOW_MS + 1]
        self.sync.now_ms = lambda: now[0]
        self.store._now_ms = lambda: now[0]
        self.sync.get_chat_type = lambda *_args: (None, TelegramReceipt(
            method="getChat", ok=False, error_kind="transport", error_code="timeout"
        ))

        result = self.sync.handle_event(None, event("removed", revision=120))
        self.assertEqual("delete_failed", result.action)
        self.assertEqual([], self.deleted)
        now[0] = self.store.get(10, "max-1").next_retry_at
        self.sync.get_chat_type = lambda *_args: ("channel", None)

        self.assertEqual("deleted", self.sync.reconcile_pending_deletes()[0].action)
        self.assertEqual([("-100-stored", (501,))], self.deleted)

    def test_expired_channel_delete_rejection_is_terminal(self):
        self.seed_mapping(telegram_sent_at=0)
        self.sync.now_ms = lambda: self.sync._DELETE_WINDOW_MS + 1
        self.sync.get_chat_type = lambda *_args: ("channel", None)
        self.sync.delete_messages = lambda *_args: (TelegramReceipt(
            method="deleteMessage", ok=False, error_kind="api",
            error_code="message_cannot_be_deleted",
        ),)

        result = self.sync.handle_event(None, event("removed", revision=120))

        self.assertEqual("delete_failed", result.action)
        self.assertEqual("message_cannot_be_deleted", result.error_code)
        self.assertIsNone(self.store.get(10, "max-1").next_retry_at)

    def test_permanent_delete_failure_alerts_for_unconfirmed_parts(self):
        self.seed_mapping(telegram_ids=(501, 502), editable_kind="caption")
        alerts = []
        self.sync.manual_delete_callback = lambda target, ids: alerts.append((target, ids))
        self.sync.delete_messages = lambda *_args: (
            TelegramReceipt(method="deleteMessage", ok=True, message_ids=(501,)),
            TelegramReceipt(method="deleteMessage", ok=False, message_ids=(502,),
                            error_kind="api", error_code="message_cannot_be_deleted"),
        )

        result = self.sync.handle_event(None, event("removed", revision=120))

        self.assertEqual("delete_failed", result.action)
        self.assertEqual([("-100-stored", (502,))], alerts)

    def test_transient_delete_failure_does_not_request_manual_deletion(self):
        self.seed_mapping()
        alerts = []
        self.sync.manual_delete_callback = lambda *args: alerts.append(args)
        self.sync.delete_messages = lambda *_args: (
            TelegramReceipt(method="deleteMessage", ok=False, error_kind="transport",
                            error_code="timeout"),
        )

        self.sync.handle_event(None, event("removed", revision=120))

        self.assertEqual([], alerts)

    def test_reconciliation_never_resends_uncertain_create(self):
        reservation = self.store.reserve_create(
            10, "max-uncertain", "-100-stored", 100, "content", "media"
        )
        self.store.mark_create_uncertain(reservation.operation_id, "timeout")
        self.sent.clear()

        results = self.sync.reconcile_pending_deletes()

        self.assertEqual((), results)
        self.assertEqual([], self.sent)
        self.assertEqual(
            "uncertain_create", self.store.get(10, "max-uncertain").sync_state
        )

    def test_monitor_alerts_for_same_failure_are_throttled(self):
        self.seed_mapping()
        alerts = []
        self.sync.monitor_callback = lambda title, text: alerts.append((title, text))
        self.sync.edit_text = lambda *_args: TelegramReceipt(
            method="editMessageText",
            ok=False,
            error_kind="api",
            error_code="telegram_400",
        )
        self.current_render = rendered(content="failed-content")

        self.sync.handle_event(None, event("edited", revision=120))
        self.sync.handle_event(None, event("edited", revision=120))

        self.assertEqual(1, len(alerts))
        self.assertNotIn("rendered-html", str(alerts))


if __name__ == "__main__":
    unittest.main()
