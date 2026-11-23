import json
import unittest
from unittest import mock

import requests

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

    @mock.patch("telegram.requests.post")
    def test_get_chat_type_validates_response(self, post):
        post.return_value = FakeResponse({"ok": True, "result": {"type": "channel"}})
        self.assertEqual(("channel", None), telegram.get_telegram_chat_type("token", "chat"))
        self.assertEqual("getChat", post.call_args.args[0].rsplit("/", 1)[-1])

        post.return_value = FakeResponse({"ok": True, "result": {}})
        chat_type, error = telegram.get_telegram_chat_type("token", "chat")
        self.assertIsNone(chat_type)
        self.assertEqual("invalid_chat_result", error.error_code)

    def successful_post(self, url, data, timeout):
        method = url.rsplit("/", 1)[-1]
        if method == "sendMediaGroup":
            media = json.loads(data["media"])
            return FakeResponse({"ok": True, "result": [message(i + 1) for i in range(len(media))]})
        if method in ("deleteMessage", "deleteMessages"):
            return FakeResponse({"ok": True, "result": True})
        return FakeResponse({"ok": True, "result": message(1)})

    @mock.patch("telegram.requests.post")
    def test_text_returns_normalized_receipt_and_uses_timeout(self, post):
        post.side_effect = self.successful_post

        receipts = telegram.send_to_telegram("token", "chat", "body")

        self.assertEqual(1, len(receipts))
        self.assertTrue(receipts[0].ok)
        self.assertEqual("sendMessage", receipts[0].method)
        self.assertEqual((1,), receipts[0].message_ids)
        self.assertEqual(1234, receipts[0].telegram_sent_at)
        self.assertEqual(telegram.TELEGRAM_HTTP_TIMEOUT, post.call_args.kwargs["timeout"])

    @mock.patch("telegram.requests.post")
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

    @mock.patch("telegram.requests.post")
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

    @mock.patch("telegram.requests.post")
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

    @mock.patch("telegram.requests.post")
    def test_invalid_message_result_is_structured(self, post):
        post.return_value = FakeResponse({"ok": True, "result": {"date": 1234}})

        receipt = telegram.send_to_telegram("token", "chat", "body")[0]

        self.assertFalse(receipt.ok)
        self.assertEqual("invalid_result", receipt.error_kind)
        self.assertEqual("invalid_message_result", receipt.error_code)
        self.assertTrue(receipt.ambiguous)

    @mock.patch("telegram.requests.post")
    def test_invalid_json_is_structured_without_response_body(self, post):
        post.return_value = FakeResponse(status_code=502, json_error=ValueError("private body"))

        receipt = telegram.send_to_telegram("token", "chat", "body")[0]

        self.assertFalse(receipt.ok)
        self.assertEqual("invalid_result", receipt.error_kind)
        self.assertEqual("http_502", receipt.error_code)
        self.assertNotIn("private body", repr(receipt))

    @mock.patch("telegram.requests.post")
    def test_api_error_exposes_code_and_retry_after_without_description(self, post):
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
        self.assertNotIn(secret_description, repr(receipt))

    @mock.patch("telegram.requests.post")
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

    @mock.patch("telegram.requests.post")
    def test_message_not_modified_is_converged(self, post):
        post.return_value = FakeResponse(
            {"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"}
        )

        receipt = telegram.edit_telegram_text("token", "chat", 51, "same text")

        self.assertTrue(receipt.ok)
        self.assertEqual("message_not_modified", receipt.error_code)

    @mock.patch("telegram.requests.post")
    def test_batch_delete_accepts_up_to_100_ids(self, post):
        post.side_effect = self.successful_post

        receipts = telegram.delete_telegram_messages("token", "chat", range(1, 102))

        self.assertEqual(2, len(receipts))
        self.assertEqual(100, len(receipts[0].message_ids))
        self.assertEqual((101,), receipts[1].message_ids)
        self.assertTrue(all(receipt.ok for receipt in receipts))

    @mock.patch("telegram.requests.post")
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
