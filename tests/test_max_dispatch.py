import json
import sys
import types
import unittest


websockets_module = types.ModuleType("websockets")
websockets_sync_module = types.ModuleType("websockets.sync")
websockets_sync_client_module = types.ModuleType("websockets.sync.client")
websockets_exceptions_module = types.ModuleType("websockets.exceptions")
websockets_sync_client_module.connect = None
websockets_exceptions_module.ConnectionClosedError = ConnectionError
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
