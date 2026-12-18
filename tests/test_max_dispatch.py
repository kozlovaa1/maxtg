import json
import sys
import threading
import types
import unittest
from unittest import mock


websockets_module = types.ModuleType("websockets")
websockets_sync_module = types.ModuleType("websockets.sync")
websockets_sync_client_module = types.ModuleType("websockets.sync.client")
websockets_exceptions_module = types.ModuleType("websockets.exceptions")
websockets_sync_client_module.connect = None
websockets_exceptions_module.ConnectionClosedError = ConnectionError
websockets_exceptions_module.ConnectionClosedOK = type("ConnectionClosedOK", (Exception,), {})
sys.modules.setdefault("websockets", websockets_module)
sys.modules.setdefault("websockets.sync", websockets_sync_module)
sys.modules.setdefault("websockets.sync.client", websockets_sync_client_module)
sys.modules.setdefault("websockets.exceptions", websockets_exceptions_module)

from classes import Chat
from max import MaxClient


class FakeWebsocket:
    def __init__(self, responses=()):
        self.responses = list(responses)
        self.sent = []
        self.closed = False

    def send(self, payload):
        self.sent.append(payload)

    def recv(self, timeout=None):
        if not self.responses:
            raise TimeoutError()
        return self.responses.pop(0)

    def close(self):
        self.closed = True


class MaxDispatchTest(unittest.TestCase):
    def make_client(self, responses=()):
        client = MaxClient("token")
        client._log_level = "ERROR"
        client.websocket = FakeWebsocket(json.dumps(item) for item in responses)
        return client

    def test_wait_for_response_buffers_push_and_replays_it_once(self):
        push = {"cmd": 0, "seq": 90, "opcode": 128, "payload": {"chatId": 10}}
        response = {"cmd": 1, "seq": 3, "opcode": 32, "payload": {"contacts": []}}
        client = self.make_client([push, response])

        self.assertEqual(response, client._wait_for_response(3, 32))
        self.assertEqual(push, client._next_frame())
        self.assertEqual(0, len(client._receive_queue))

    def test_buffer_preserves_push_order(self):
        first_push = {"seq": 90, "opcode": 128, "payload": {"chatId": 10}}
        second_push = {"seq": 91, "opcode": 128, "payload": {"chatId": 10}}
        response = {"seq": 4, "opcode": 49, "payload": {"messages": []}}
        client = self.make_client([first_push, second_push, response])

        self.assertEqual(response, client._wait_for_response(4, 49))
        self.assertEqual(first_push, client._next_frame())
        self.assertEqual(second_push, client._next_frame())

    def test_wait_matches_both_sequence_and_opcode(self):
        same_sequence_wrong_opcode = {"seq": 5, "opcode": 1, "payload": None}
        response = {"seq": 5, "opcode": 32, "payload": {"contacts": []}}
        client = self.make_client([same_sequence_wrong_opcode, response])

        self.assertEqual(response, client._wait_for_response(5, 32))
        self.assertEqual(same_sequence_wrong_opcode, client._next_frame())

    def test_attachment_lookup_uses_numeric_message_id_and_verified_media_url(self):
        examples = (
            (("FILE", "fileId", 13), 88, {"url": "https://fd.oneme.ru/test"}),
            (("VIDEO", "videoId", 13), 83, {"MP4_720": "https://maxvd475.okcdn.ru/test"}),
            (("VOICE", "audioId", 13), 301, {"opus": "https://a.oneme.ru/test"}),
        )
        for reference, opcode, payload in examples:
            with self.subTest(reference=reference):
                client = self.make_client([{"opcode": opcode, "seq": 1, "payload": payload}])

                self.assertEqual(next(iter(payload.values())),
                                 client.resolve_attachment_url(10, "1234", reference))

                request = json.loads(client.websocket.sent[0])
                self.assertEqual(opcode, request["opcode"])
                self.assertEqual({"chatId": 10, "messageId": 1234, reference[1]: 13},
                                 request["payload"])

    def test_attachment_lookup_rejects_untrusted_cdn_and_flagged_files(self):
        example_payloads = (
            {"url": "https://fd.oneme.ru.example.test/test"},
            {"url": "https://fd.oneme.ru/test", "unsafe": True},
        )
        for payload in example_payloads:
            with self.subTest(payload=payload):
                client = self.make_client([{"opcode": 88, "seq": 1, "payload": payload}])

                self.assertIsNone(client.resolve_attachment_url(10, "1234", ("FILE", "fileId", 13)))

    @mock.patch("max.requests.Session")
    def test_photo_download_checks_host_redirect_and_image_content(self, session):
        client = self.make_client()
        get = session.return_value.__enter__.return_value.get
        response = get.return_value.__enter__.return_value
        response.status_code = 200
        response.is_redirect = False
        response.headers = {}
        jpeg = b"\xff\xd8\xffimage"
        response.raw.read1.side_effect = [jpeg, b"", b"<html>error</html>", b""]
        url = "https://i.oneme.ru/i?private"
        with client.open_attachment(url, 100, "PHOTO") as stream:
            self.assertEqual(jpeg, stream.read())
        self.assertTrue(stream.closed)
        with self.assertRaises(OSError):
            with client.open_attachment(url, 100, "PHOTO"):
                self.fail("HTML cannot be forwarded as a photo")

        get.reset_mock()
        response.is_redirect = True
        response.headers = {"Location": "https://i.oneme.ru.example.test/photo"}
        with self.assertRaises(OSError):
            with client.open_attachment(url, 100, "PHOTO"):
                self.fail("Untrusted redirects cannot be followed")
        get.assert_called_once()

    @mock.patch("max.requests.Session")
    def test_attachment_download_stops_when_stream_exceeds_limit(self, session):
        response = session.return_value.__enter__.return_value.get.return_value.__enter__.return_value
        response.status_code = 200
        response.is_redirect = False
        response.headers = {}
        response.raw.read1.side_effect = [b"1234", b"5678"]

        with self.assertRaises(OSError):
            with self.make_client().open_attachment("https://fd.oneme.ru/test", 5, "FILE"):
                self.fail("An oversized file must never reach the upload")

        self.assertEqual(2, response.raw.read1.call_count)
        response.raise_for_status.assert_called_once()

    @mock.patch("max.requests.Session")
    def test_attachment_download_checks_redirect_before_issuing_request(self, session):
        get = session.return_value.__enter__.return_value.get
        response = get.return_value.__enter__.return_value
        response.is_redirect = True
        response.headers = {"Location": "http://example.test/redirect"}

        with self.assertRaises(OSError):
            with self.make_client().open_attachment("https://fd.oneme.ru/test", 5, "FILE"):
                self.fail("A redirect without a verified origin must never be followed")

        get.assert_called_once()

    def test_slow_attachment_transfer_keeps_receiving_and_preserves_push_order(self):
        frames = [
            {"cmd": 0, "seq": 90, "opcode": 128, "payload": {}},
            {"cmd": 0, "seq": 91, "opcode": 128, "payload": {}},
        ]
        client = self.make_client(frames)
        received = threading.Event()
        original_buffer = client._buffer_frame

        def remember_frame(frame, generation):
            original_buffer(frame, generation)
            if frame == frames[-1]:
                received.set()

        with mock.patch.object(client, "_buffer_frame", side_effect=remember_frame):
            self.assertTrue(client.transfer_while_receiving(lambda: received.wait(1)))

        self.assertEqual(frames, [client._next_frame(), client._next_frame()])

    def test_heartbeat_reply_does_not_send_another_ping(self):
        client = self.make_client()

        for cmd in (1, 3, None):
            with self.subTest(cmd=cmd):
                client._process_message({"ver": 11, "cmd": cmd, "seq": 42, "opcode": 1, "payload": None})
                self.assertEqual([], client.websocket.sent)

    def test_server_heartbeat_request_is_acknowledged_with_its_sequence(self):
        client = self.make_client()

        client._process_message({"ver": 11, "cmd": 0, "seq": 42, "opcode": 1, "payload": None})

        self.assertEqual(
            [{"ver": 11, "cmd": 1, "seq": 42, "opcode": 1, "payload": None}],
            [json.loads(frame) for frame in client.websocket.sent],
        )

    def test_server_heartbeat_request_without_valid_sequence_is_ignored(self):
        client = self.make_client()

        for seq in (None, True, -1, 65536):
            with self.subTest(seq=seq):
                client._process_message({"ver": 11, "cmd": 0, "seq": seq, "opcode": 1, "payload": None})
                self.assertEqual([], client.websocket.sent)

    def test_reset_drops_frames_from_previous_generation(self):
        client = self.make_client()
        client._receive_queue.append(
            (client._connection_generation, {"seq": 90, "opcode": 128, "payload": {}})
        )
        client._connected = True

        client._reset_connection_state()

        self.assertIsNone(client.websocket)
        self.assertEqual(0, len(client._receive_queue))

    def test_chat_lookup_uses_buffered_receive_contract(self):
        push = {"seq": 90, "opcode": 128, "payload": {"chatId": 10}}
        history = {"seq": 1, "opcode": 49, "payload": {"messages": []}}
        client = self.make_client([push, history])

        chat = Chat(client, 10)

        self.assertEqual(10, chat.id)
        self.assertEqual([], chat.messages)
        self.assertEqual(push, client._next_frame())

    def test_receive_buffer_overflow_fails_instead_of_dropping_silently(self):
        first_push = {"seq": 90, "opcode": 128, "payload": {}}
        second_push = {"seq": 91, "opcode": 128, "payload": {}}
        response = {"seq": 6, "opcode": 32, "payload": {"contacts": []}}
        client = self.make_client([first_push, second_push, response])
        client._MAX_BUFFERED_FRAMES = 1

        with self.assertRaisesRegex(RuntimeError, "receive buffer overflow"):
            client._wait_for_response(6, 32)


if __name__ == "__main__":
    unittest.main()
