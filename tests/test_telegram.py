from contextlib import contextmanager
from http.client import RemoteDisconnected
import io
import json
import ssl
import unittest
from unittest import mock

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError
from urllib3.response import HTTPResponse

import telegram


class FakeResponse:
    def __init__(self, payload=None, status_code=200, json_error=None):
        self.payload = payload
        self.status_code = status_code
        self.json_error = json_error

    def json(self):
        if self.json_error:
            raise self.json_error
        return self.payload


def message(message_id, date=1234):
    return {"message_id": message_id, "date": date}


class TelegramAdapterTest(unittest.TestCase):
    def test_post_links_for_channel_ids_and_usernames(self):
        self.assertEqual("https://t.me/c/123456/239", telegram.telegram_post_link("-100123456", 239))
        self.assertEqual("https://t.me/example_channel/239", telegram.telegram_post_link("@example_channel", 239))
        self.assertIsNone(telegram.telegram_post_link("123456", 239))
        self.assertIsNone(telegram.telegram_post_link("@bad/name", 239))

    @mock.patch("telegram._telegram_post")
    def test_get_chat_type_validates_response(self, post):
        post.return_value = FakeResponse({"ok": True, "result": {"type": "channel"}})
        self.assertEqual(("channel", None), telegram.get_telegram_chat_type("token", "chat"))
        self.assertEqual("getChat", post.call_args.args[0].rsplit("/", 1)[-1])

        post.return_value = FakeResponse({"ok": True, "result": {}})
        chat_type, error = telegram.get_telegram_chat_type("token", "chat")
        self.assertIsNone(chat_type)
        self.assertEqual("invalid_chat_result", error.error_code)

    def successful_post(self, url, data, timeout, **kwargs):
        method = url.rsplit("/", 1)[-1]
        if method == "sendMediaGroup":
            media = json.loads(data["media"])
            return FakeResponse({"ok": True, "result": [message(i + 1) for i in range(len(media))]})
        if method in ("deleteMessage", "deleteMessages"):
            return FakeResponse({"ok": True, "result": True})
        return FakeResponse({"ok": True, "result": message(1)})

    @mock.patch("telegram._telegram_post")
    def test_uploads_file_and_photo_with_one_editable_caption(self, post):
        stub_file = io.BytesIO(b"test document")
        observed = []

        def verify_post(url, data, timeout, files=None, **kwargs):
            self.assertEqual((5, 60), timeout)
            method = url.rsplit("/", 1)[-1]
            observed.append((method, data.get("caption")))
            if files:
                filename, stream = files["document"]
                self.assertEqual("документ.pdf", filename)
                self.assertEqual(b"test document", stream.read())
            return self.successful_post(url, data, timeout)

        post.side_effect = verify_post
        attachments = [
            {"_type": "PHOTO", "baseUrl": "https://media.invalid/photo"},
            telegram.TelegramUpload("документ.pdf", lambda: stub_file),
        ]
        receipts = telegram.send_to_telegram("token", "chat", "caption", attachments)

        self.assertEqual([("sendPhoto", "caption"), ("sendDocument", None)], observed)
        self.assertTrue(all(receipt.ok for receipt in receipts))
        self.assertTrue(stub_file.closed)

    @mock.patch("telegram._telegram_post")
    def test_upload_uses_text_for_a_long_caption(self, post):
        post.return_value = FakeResponse({"ok": True, "result": message(1)})
        upload = telegram.TelegramUpload("file.zip", lambda: io.BytesIO(b"test"))
        caption = "a" * 1500

        receipts = telegram.send_to_telegram("token", "chat", caption, [upload])

        self.assertEqual(["sendMessage", "sendDocument"], [item.method for item in receipts])
        self.assertEqual(caption, post.call_args_list[0].kwargs["data"]["text"])
        self.assertNotIn("caption", post.call_args_list[1].kwargs["data"])

    @mock.patch("telegram._telegram_post")
    def test_download_failure_keeps_other_files_and_escapes_notice(self, post):
        post.return_value = FakeResponse({"ok": True, "result": message(1)})

        @contextmanager
        def failed_download():
            raise OSError("private URL")
            yield

        uploads = [
            telegram.TelegramUpload("bad <file> & name", failed_download),
            telegram.TelegramUpload("file.zip", lambda: io.BytesIO(b"test")),
        ]
        receipts = telegram.send_to_telegram("token", "chat", "caption", uploads)

        self.assertEqual(["sendDocument", "sendMessage"], [item.method for item in receipts])
        self.assertEqual("caption", post.call_args_list[0].kwargs["data"]["caption"])
        self.assertEqual(
            "Необработанные файлы: bad &lt;file&gt; &amp; name",
            post.call_args_list[1].kwargs["data"]["text"],
        )

    @mock.patch("telegram._telegram_post")
    def test_ambiguous_upload_does_not_send_other_files(self, post):
        post.side_effect = requests.Timeout("private exception")
        uploads = [telegram.TelegramUpload(name, lambda: io.BytesIO(b"test"))
                   for name in ("first.pdf", "second.pdf")]

        receipts = telegram.send_to_telegram("token", "chat", "caption", uploads)

        self.assertEqual(1, post.call_count)
        self.assertEqual("sendDocument", receipts[0].method)
        self.assertEqual("timeout", receipts[0].error_code)
        self.assertTrue(receipts[0].ambiguous)

    @mock.patch("telegram._telegram_post")
    @mock.patch("time.sleep")
    def test_retry_only_unconnected_chunk(self, sleep, post):
        first = [message(i) for i in range(1, 11)]
        reason = NewConnectionError(None, "private details")
        post.side_effect = [
            FakeResponse({"ok": True, "result": first}),
            requests.ConnectionError(MaxRetryError(None, "private url", reason)),
            requests.ConnectTimeout("private details"),
            FakeResponse({"ok": True, "result": message(11)}),
        ]
        photos = [{"_type": "PHOTO", "baseUrl": f"photo-{i}"} for i in range(11)]
        with mock.patch("builtins.print") as output:
            receipts = telegram.send_to_telegram("secret-token", "chat", "body", photos)

        self.assertEqual([tuple(range(1, 11)), (11,)], [r.message_ids for r in receipts])
        self.assertEqual(["sendMediaGroup", "sendPhoto", "sendPhoto", "sendPhoto"],
                         [call.args[0].rsplit("/", 1)[-1] for call in post.call_args_list])
        self.assertTrue(all(call.kwargs["allow_redirects"] is False for call in post.call_args_list))
        self.assertEqual(2, sleep.call_count)
        logs = str(output.call_args_list)
        self.assertIn("NewConnectionError", logs)
        self.assertIn("ConnectTimeout", logs)
        self.assertIn("attempt=3", logs)
        self.assertNotIn("private", logs)
        self.assertNotIn("secret-token", logs)

    @mock.patch("telegram._telegram_post")
    @mock.patch("time.sleep")
    def test_connection_attempts_are_bounded_and_do_not_multiply_edit_retries(self, sleep, post):
        post.side_effect = requests.ConnectTimeout()
        receipt = telegram.send_to_telegram("token", "chat", "body")[0]
        self.assertFalse(receipt.ok)
        self.assertFalse(receipt.ambiguous)
        self.assertEqual(3, post.call_count)
        self.assertEqual(2, sleep.call_count)
        post.reset_mock()
        telegram.edit_telegram_text("token", "chat", 51, "edit")
        self.assertEqual(1, post.call_count)

    @mock.patch("telegram._telegram_post")
    @mock.patch("time.sleep")
    def test_ambiguous_failure_stops_retries_and_logs_only_metadata(self, sleep, post):
        for error in (requests.ReadTimeout("private details"), requests.Timeout(),
                      requests.ConnectionError(ProtocolError("private details")),
                      requests.ConnectionError(), requests.exceptions.SSLError()):
            with self.subTest(error=type(error).__name__), mock.patch("builtins.print") as output:
                post.reset_mock()
                post.side_effect = [requests.ConnectTimeout(), error]
                receipt = telegram.send_to_telegram("secret-token", "chat", "private body")[0]
                self.assertEqual(2, post.call_count)
                self.assertTrue(receipt.ambiguous)
                logs = str(output.call_args_list)
                self.assertIn(type(error).__name__, logs)
                self.assertIn("elapsed_ms=", logs)
                self.assertIn("method=sendMessage", logs)
                for private in ("secret-token", "private", "api.telegram.org"):
                    self.assertNotIn(private, logs)

    @mock.patch("telegram._telegram_post")
    @mock.patch("time.sleep")
    def test_connect_retry_rewinds_upload(self, sleep, post):
        observed = []

        def send(url, *, files, **kwargs):
            observed.append(files["document"][1].read())
            if len(observed) == 1:
                raise requests.ConnectTimeout()
            return FakeResponse({"ok": True, "result": message(1)})

        post.side_effect = send
        upload = telegram.TelegramUpload("file.zip", lambda: io.BytesIO(b"document"))
        receipt = telegram.send_to_telegram("token", "chat", "caption", [upload])[0]
        self.assertTrue(receipt.ok)
        self.assertEqual([b"document", b"document"], observed)

    @mock.patch("telegram._telegram_post")
    @mock.patch("time.sleep")
    def test_rate_limit_retries_only_rejected_upload(self, sleep, post):
        observed = []

        def send(url, *, files, **kwargs):
            observed.append(files["document"][1].read())
            if len(observed) == 2:
                return FakeResponse({"ok": False, "error_code": 429,
                                     "parameters": {"retry_after": 23}}, status_code=429)
            return FakeResponse({"ok": True, "result": message(len(observed))})

        post.side_effect = send
        uploads = [telegram.TelegramUpload("file.zip", lambda b=b: io.BytesIO(b))
                   for b in (b"first", b"second")]
        receipts = telegram.send_to_telegram("token", "chat", "caption", uploads)
        self.assertEqual([(1,), (3,)], [r.message_ids for r in receipts])
        self.assertEqual([b"first", b"second", b"second"], observed)
        sleep.assert_called_once_with(23)

    @mock.patch("telegram._telegram_post")
    def test_upload_without_rewind_does_not_send_empty_file(self, post):
        stream = io.BytesIO(b"document")
        stream.seek = mock.Mock(side_effect=io.UnsupportedOperation("private name"))
        upload = telegram.TelegramUpload("file.zip", lambda: stream)
        post.side_effect = requests.ConnectTimeout()
        receipt = telegram.send_to_telegram("token", "chat", "caption", [upload])[0]
        self.assertFalse(receipt.ok)
        self.assertEqual(1, post.call_count)

    @mock.patch("requests.sessions.get_environ_proxies", return_value={})
    @mock.patch("urllib3.connection.HTTPSConnection._new_conn")
    @mock.patch("ssl.SSLContext.wrap_socket")
    @mock.patch("urllib3.connection.HTTPSConnection.request")
    @mock.patch("time.sleep")
    def test_tls_resets_exhaust_connect_budget_before_post(
        self, sleep, request, wrap, new_conn, proxies,
    ):
        wrap.side_effect = ConnectionResetError(104, "private details")
        with mock.patch("builtins.print") as output:
            receipt = telegram.send_to_telegram("secret-token", "chat", "private body")[0]
        self.assertEqual(3, wrap.call_count)
        request.assert_not_called()
        self.assertEqual([mock.call(0.5), mock.call(1.5)], sleep.call_args_list)
        self.assertFalse(receipt.ok)
        self.assertFalse(receipt.ambiguous)
        self.assertEqual("connection_error", receipt.error_code)
        logs = str(output.call_args_list)
        self.assertIn("reason=NewConnectionError", logs)
        self.assertIn("cause=ConnectionResetError", logs)
        self.assertIn("errno=104", logs)
        self.assertIn("stage=connect", logs)
        self.assertNotIn("secret-token", logs)
        self.assertNotIn("private", logs)

    @mock.patch("requests.sessions.get_environ_proxies", return_value={})
    @mock.patch("urllib3.connection.HTTPSConnection.connect")
    def test_tls_certificate_error_is_not_retried(self, connect, proxies):
        connect.side_effect = ssl.SSLCertVerificationError("invalid certificate")
        receipt = telegram.send_to_telegram("token", "chat", "body")[0]
        self.assertFalse(receipt.ok)
        self.assertEqual(1, connect.call_count)

    @mock.patch("requests.sessions.get_environ_proxies", return_value={})
    @mock.patch("urllib3.connection.HTTPSConnection.connect", autospec=True)
    @mock.patch("urllib3.connection.HTTPSConnection.request")
    @mock.patch("urllib3.connection.HTTPSConnection.getresponse")
    @mock.patch("time.sleep")
    def test_connect_reset_then_one_post_even_if_response_is_lost(
        self, sleep, getresponse, request, connect, proxies,
    ):
        def reconnect(conn):
            if connect.call_count == 1:
                raise ConnectionResetError(104, "reset before POST")
            conn.sock = mock.Mock()
            conn.is_verified = True

        connect.side_effect = reconnect
        for lost in (False, True):
            with self.subTest(lost=lost):
                for patched in (connect, request, getresponse, sleep):
                    patched.reset_mock()
                body = json.dumps({"ok": True, "result": message(51)}).encode()
                getresponse.return_value = HTTPResponse(
                    body=io.BytesIO(body), status=200, preload_content=False,
                )
                getresponse.side_effect = ConnectionResetError(104, "lost response") if lost else None
                receipt = telegram.send_to_telegram("token", "chat", "body")[0]
                self.assertEqual(2, connect.call_count)
                sleep.assert_called_once_with(0.5)
                request.assert_called_once()
                getresponse.assert_called_once()
                self.assertEqual(lost, receipt.ambiguous)
                self.assertEqual(() if lost else (51,), receipt.message_ids)

    @mock.patch("requests.sessions.get_environ_proxies", return_value={})
    @mock.patch("urllib3.connection.HTTPSConnection.connect", autospec=True)
    def test_reset_while_sending_is_not_retried(self, connect, proxies):
        sock = mock.Mock()
        sock.sendall.side_effect = ConnectionResetError(104, "interrupted send")
        sock.makefile.return_value = io.BytesIO()

        def fake_connect(conn):
            conn.sock = sock
            conn.is_verified = True

        connect.side_effect = fake_connect
        receipt = telegram.send_to_telegram("token", "chat", "body")[0]
        sock.sendall.assert_called_once()
        self.assertEqual(1, connect.call_count)
        self.assertTrue(receipt.ambiguous)

    @mock.patch("requests.sessions.get_environ_proxies", return_value={})
    @mock.patch("urllib3.connection.HTTPSConnection.connect", autospec=True)
    @mock.patch("http.client.HTTPResponse.begin")
    def test_remote_close_while_reading_is_logged_without_replay(self, begin, connect, proxies):
        def fake_connect(conn):
            conn.sock = mock.Mock()
            conn.is_verified = True

        connect.side_effect = fake_connect
        begin.side_effect = RemoteDisconnected("private details")
        with mock.patch("builtins.print") as output:
            receipt = telegram.send_to_telegram("secret-token", "chat", "private body")[0]
        self.assertTrue(receipt.ambiguous)
        self.assertEqual(1, begin.call_count)
        logs = str(output.call_args_list)
        self.assertIn("cause=RemoteDisconnected", logs)
        self.assertIn("stage=read", logs)
        self.assertNotIn("secret-token", logs)
        self.assertNotIn("private", logs)

    @mock.patch("requests.sessions.get_environ_proxies", return_value={})
    @mock.patch("urllib3.util.connection.create_connection")
    @mock.patch("time.sleep")
    def test_socket_refusal_is_classified_through_requests(self, sleep, connect, proxies):
        connect.side_effect = ConnectionRefusedError(111, "private details")
        with mock.patch("builtins.print") as output:
            receipt = telegram.send_to_telegram("secret-token", "chat", "private body")[0]
        self.assertEqual(3, connect.call_count)
        self.assertEqual("connection_error", receipt.error_code)
        self.assertFalse(receipt.ambiguous)
        logs = str(output.call_args_list)
        self.assertIn("cause=ConnectionRefusedError", logs)
        self.assertIn("errno=111", logs)
        self.assertNotIn("secret-token", logs)
        self.assertNotIn("private", logs)

    @mock.patch("telegram._telegram_post")
    def test_text_returns_normalized_receipt_and_uses_timeout(self, post):
        post.side_effect = self.successful_post

        receipts = telegram.send_to_telegram("token", "chat", "body")

        self.assertEqual(1, len(receipts))
        self.assertTrue(receipts[0].ok)
        self.assertEqual("sendMessage", receipts[0].method)
        self.assertEqual((1,), receipts[0].message_ids)
        self.assertEqual(1234, receipts[0].telegram_sent_at)
        self.assertEqual(telegram.TELEGRAM_HTTP_TIMEOUT, post.call_args.kwargs["timeout"])

    @mock.patch("telegram._telegram_post")
    @mock.patch("time.sleep")
    def test_photo_files_keep_album_order_caption_and_rewind_before_retry(self, sleep, post):
        streams = [io.BytesIO(bytes([i])) for i in range(11)]
        uploads = [telegram.TelegramUpload("photo.jpg", lambda s=s: s, "photo") for s in streams]
        observed = []

        def verify_post(url, *, data, files, timeout, **kwargs):
            self.assertEqual((5, 60), timeout)
            if url.endswith("/sendMediaGroup"):
                media = json.loads(data["media"])
                self.assertEqual(["caption"] + [None] * 9, [item.get("caption") for item in media])
                self.assertTrue(all(item["media"].startswith("attach://") for item in media))
                observed.append([files[item["media"][9:]][1].read()[0] for item in media])
                if len(observed) == 1:
                    raise requests.ConnectTimeout()
                return FakeResponse({"ok": True, "result": [message(i) for i in range(1, 11)]})
            self.assertTrue(url.endswith("/sendPhoto"))
            self.assertNotIn("caption", data)
            self.assertNotIn("photo", data)
            observed.append([files["photo"][1].read()[0]])
            return FakeResponse({"ok": True, "result": message(11)})

        post.side_effect = verify_post
        receipts = telegram.send_to_telegram("token", "chat", "caption", uploads)
        self.assertEqual([list(range(10)), list(range(10)), [10]], observed)
        self.assertEqual([tuple(range(1, 11)), (11,)], [r.message_ids for r in receipts])
        self.assertTrue(all(s.closed for s in streams))

    @mock.patch("telegram._telegram_post")
    def test_album_read_timeout_closes_files_without_opening_next_chunk(self, post):
        streams = []

        def open_photo():
            stream = io.BytesIO(b"image")
            streams.append(stream)
            return stream

        post.side_effect = requests.ReadTimeout()
        photos = [telegram.TelegramUpload("photo.jpg", open_photo, "photo") for _ in range(11)]
        receipts = telegram.send_to_telegram("token", "chat", "caption", photos)
        self.assertEqual(1, len(receipts))
        self.assertTrue(receipts[0].ambiguous)
        self.assertEqual(10, len(streams))
        self.assertTrue(all(s.closed for s in streams))
        post.assert_called_once()

    @mock.patch("telegram._telegram_post")
    def test_photo_download_failure_preserves_other_photo_and_notice(self, post):
        @contextmanager
        def failed():
            raise OSError("private url")
            yield

        post.side_effect = self.successful_post
        uploads = [telegram.TelegramUpload("bad.jpg", failed, "photo"),
                   telegram.TelegramUpload("ok.jpg", lambda: io.BytesIO(b"image"), "photo")]
        receipts = telegram.send_to_telegram("token", "chat", "caption", uploads)
        self.assertEqual(["sendPhoto", "sendMessage"], [r.method for r in receipts])
        self.assertEqual("caption", post.call_args_list[0].kwargs["data"]["caption"])
        self.assertIn("bad.jpg", post.call_args_list[1].kwargs["data"]["text"])
        self.assertNotIn("private url", repr(post.call_args_list))

    @mock.patch("telegram._telegram_post")
    def test_photo_chunking_uses_valid_single_and_group_methods(self, post):
        for photo_count, expected_methods in (
            (1, ["sendPhoto"]),
            (2, ["sendMediaGroup"]),
            (10, ["sendMediaGroup"]),
            (11, ["sendMediaGroup", "sendPhoto"]),
            (12, ["sendMediaGroup", "sendMediaGroup"]),
        ):
            with self.subTest(photo_count=photo_count):
                post.reset_mock()
                post.side_effect = self.successful_post
                attachments = [
                    {"_type": "PHOTO", "baseUrl": f"https://media.invalid/{index}"}
                    for index in range(photo_count)
                ]

                receipts = telegram.send_to_telegram("token", "chat", "caption", attachments)

                methods = [call.args[0].rsplit("/", 1)[-1] for call in post.call_args_list]
                self.assertEqual(expected_methods, methods)
                self.assertTrue(all(receipt.ok for receipt in receipts))
                first_payload = post.call_args_list[0].kwargs["data"]
                if expected_methods[0] == "sendPhoto":
                    self.assertEqual("caption", first_payload["caption"])
                else:
                    self.assertEqual("caption", json.loads(first_payload["media"])[0]["caption"])
                if len(post.call_args_list) > 1:
                    last_payload = post.call_args_list[-1].kwargs["data"]
                    self.assertNotIn("caption", last_payload)
                    if "media" in last_payload:
                        self.assertNotIn("caption", json.loads(last_payload["media"])[0])

    @mock.patch("telegram._telegram_post")
    def test_partial_chunk_success_keeps_confirmed_message_ids(self, post):
        first_result = [message(index) for index in range(10, 20)]
        post.side_effect = [
            FakeResponse({"ok": True, "result": first_result}),
            requests.Timeout("do not expose"),
        ]
        attachments = [
            {"_type": "PHOTO", "baseUrl": f"https://media.invalid/{index}"}
            for index in range(11)
        ]

        receipts = telegram.send_to_telegram("token", "chat", "caption", attachments)

        self.assertEqual(tuple(range(10, 20)), receipts[0].message_ids)
        self.assertTrue(receipts[0].ok)
        self.assertFalse(receipts[1].ok)
        self.assertEqual("timeout", receipts[1].error_code)
        self.assertTrue(receipts[1].ambiguous)

    @mock.patch("telegram._telegram_post")
    def test_iter_send_yields_before_starting_next_chunk(self, post):
        post.side_effect = self.successful_post
        attachments = [
            {"_type": "PHOTO", "baseUrl": f"https://media.invalid/{index}"}
            for index in range(11)
        ]

        receipt_iterator = telegram.iter_send_to_telegram(
            "token", "chat", "caption", attachments
        )
        first_receipt = next(receipt_iterator)

        self.assertTrue(first_receipt.ok)
        self.assertEqual(1, post.call_count)
        second_receipt = next(receipt_iterator)
        self.assertTrue(second_receipt.ok)
        self.assertEqual(2, post.call_count)

    @mock.patch("telegram._telegram_post")
    def test_invalid_message_result_is_structured(self, post):
        post.return_value = FakeResponse({"ok": True, "result": {"date": 1234}})

        receipt = telegram.send_to_telegram("token", "chat", "body")[0]

        self.assertFalse(receipt.ok)
        self.assertEqual("invalid_result", receipt.error_kind)
        self.assertEqual("invalid_message_result", receipt.error_code)
        self.assertTrue(receipt.ambiguous)

    @mock.patch("telegram._telegram_post")
    def test_invalid_json_is_structured_without_response_body(self, post):
        post.return_value = FakeResponse(status_code=502, json_error=ValueError("private body"))

        receipt = telegram.send_to_telegram("token", "chat", "body")[0]

        self.assertFalse(receipt.ok)
        self.assertEqual("invalid_result", receipt.error_kind)
        self.assertEqual("http_502", receipt.error_code)
        self.assertNotIn("private body", repr(receipt))

    @mock.patch("telegram._telegram_post")
    @mock.patch("time.sleep")
    def test_api_error_exposes_code_and_retry_after_without_description(self, sleep, post):
        secret_description = "private upstream detail"
        post.return_value = FakeResponse(
            {
                "ok": False,
                "error_code": 429,
                "description": secret_description,
                "parameters": {"retry_after": 7},
            }
        )

        receipt = telegram.send_to_telegram("token", "chat", "body")[0]

        self.assertEqual("api", receipt.error_kind)
        self.assertEqual("telegram_429", receipt.error_code)
        self.assertEqual(7, receipt.retry_after)
        self.assertEqual([mock.call(7)] * 3, sleep.call_args_list)
        self.assertNotIn(secret_description, repr(receipt))

    @mock.patch("telegram._telegram_post")
    def test_edit_text_and_caption_use_existing_message(self, post):
        post.side_effect = [
            FakeResponse({"ok": True, "result": message(51)}),
            FakeResponse({"ok": True, "result": True}),
        ]

        text_receipt = telegram.edit_telegram_text("token", "chat", 51, "new text")
        caption_receipt = telegram.edit_telegram_caption("token", "chat", 52, "new caption")

        self.assertTrue(text_receipt.ok)
        self.assertEqual((51,), text_receipt.message_ids)
        self.assertTrue(caption_receipt.ok)
        self.assertEqual((52,), caption_receipt.message_ids)
        self.assertEqual("editMessageText", post.call_args_list[0].args[0].rsplit("/", 1)[-1])
        self.assertEqual("editMessageCaption", post.call_args_list[1].args[0].rsplit("/", 1)[-1])

    @mock.patch("telegram._telegram_post")
    def test_missing_edit_target_is_not_a_successful_delete(self, post):
        for edit in (telegram.edit_telegram_text, telegram.edit_telegram_caption):
            for reason in ("message to edit not found", "MESSAGE_ID_INVALID"):
                with self.subTest(edit=edit.__name__, reason=reason):
                    post.return_value = FakeResponse(
                        {"ok": False, "error_code": 400, "description": f"Bad Request: {reason}"}
                    )
                    receipt = edit("token", "chat", 51, "updated")
                    self.assertFalse(receipt.ok)
                    self.assertEqual("edit_target_not_found", receipt.error_code)

    @mock.patch("telegram._telegram_post")
    def test_message_not_modified_is_converged(self, post):
        post.return_value = FakeResponse(
            {"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"}
        )

        receipt = telegram.edit_telegram_text("token", "chat", 51, "same text")

        self.assertTrue(receipt.ok)
        self.assertEqual("message_not_modified", receipt.error_code)

    @mock.patch("telegram._telegram_post")
    def test_batch_delete_accepts_up_to_100_ids(self, post):
        post.side_effect = self.successful_post

        receipts = telegram.delete_telegram_messages("token", "chat", range(1, 102))

        self.assertEqual(2, len(receipts))
        self.assertEqual(100, len(receipts[0].message_ids))
        self.assertEqual((101,), receipts[1].message_ids)
        self.assertTrue(all(receipt.ok for receipt in receipts))

    @mock.patch("telegram._telegram_post")
    def test_failed_batch_falls_back_and_missing_message_is_converged(self, post):
        post.side_effect = [
            FakeResponse({"ok": False, "error_code": 500, "description": "server error"}),
            FakeResponse({"ok": True, "result": True}),
            FakeResponse(
                {
                    "ok": False,
                    "error_code": 400,
                    "description": "Bad Request: message to delete not found",
                }
            ),
        ]

        receipts = telegram.delete_telegram_messages("token", "chat", [10, 11])

        self.assertEqual(2, len(receipts))
        self.assertTrue(all(receipt.ok for receipt in receipts))
        self.assertEqual((10,), receipts[0].message_ids)
        self.assertEqual((11,), receipts[1].message_ids)
        self.assertEqual("message_not_found", receipts[1].error_code)
        methods = [call.args[0].rsplit("/", 1)[-1] for call in post.call_args_list]
        self.assertEqual(["deleteMessages", "deleteMessage", "deleteMessage"], methods)

    @mock.patch("telegram.send_to_telegram", side_effect=RuntimeError("secret body"))
    def test_monitor_delivery_never_raises(self, _send):
        with mock.patch("builtins.print") as output:
            result = telegram.send_monitor_message("token", "chat", "monitor text")

        self.assertFalse(result)
        rendered = " ".join(str(call) for call in output.call_args_list)
        self.assertNotIn("secret body", rendered)
        self.assertNotIn("monitor text", rendered)


if __name__ == "__main__":
    unittest.main()
