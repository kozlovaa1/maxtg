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
websockets_exceptions_module.ConnectionClosedOK = type("ConnectionClosedOK", (Exception,), {})
sys.modules.setdefault("websockets", websockets_module)
sys.modules.setdefault("websockets.sync", websockets_sync_module)
sys.modules.setdefault("websockets.sync.client", websockets_sync_client_module)
sys.modules.setdefault("websockets.exceptions", websockets_exceptions_module)

from max import MaxClient


class FakeWebsocket:
    def __init__(self, responses=()):
        self.responses = list(responses)
        self.sent = []

    def send(self, payload):
        self.sent.append(payload)

    def recv(self, timeout=None):
        if not self.responses:
            raise TimeoutError()
        return self.responses.pop(0)


class MaxChatTypeTest(unittest.TestCase):
    def make_client(self, responses=()):
        client = MaxClient("token")
        client._log_level = "ERROR"
        client._connected = True
        client.websocket = FakeWebsocket(json.dumps(response) for response in responses)
        return client

    def test_lookup_caches_confirmed_dialog_type(self):
        response = {
            "seq": 1,
            "opcode": 61,
            "payload": {"chat": {"id": 10, "type": "dialog"}},
        }
        client = self.make_client([response])

        chat_type, source = client.get_chat_type(10)

        self.assertEqual(("DIALOG", "lookup"), (chat_type, source))
        self.assertEqual({10: "DIALOG"}, client._chat_types)
        request = json.loads(client.websocket.sent[0])
        self.assertEqual(61, request["opcode"])
        self.assertEqual({"chatId": 10}, request["payload"])

    def test_cache_hit_does_not_perform_websocket_io(self):
        client = self.make_client()
        client._chat_types[10] = "CHAT"

        chat_type, source = client.get_chat_type(10)

        self.assertEqual(("CHAT", "cache"), (chat_type, source))
        self.assertEqual([], client.websocket.sent)

    def test_lookup_buffers_push_frame_for_listener_replay(self):
        push = {"seq": 99, "opcode": 128, "payload": {"chatId": 22}}
        response = {
            "seq": 1,
            "opcode": 61,
            "payload": {"chat": {"id": 10, "type": "CHANNEL"}},
        }
        client = self.make_client([push, response])

        self.assertEqual(("CHANNEL", "lookup"), client.get_chat_type(10))
        self.assertEqual(push, client._next_frame())

    def test_lookup_timeout_returns_unknown_without_caching(self):
        client = self.make_client()
        client._CHAT_TYPE_LOOKUP_TIMEOUT_SECONDS = 0.01

        self.assertEqual(("UNKNOWN", "lookup_timeout"), client.get_chat_type(10))
        self.assertEqual({}, client._chat_types)

    def test_lookup_send_failure_returns_unknown_without_caching(self):
        client = self.make_client()

        def failing_send(_payload):
            raise ConnectionError("closed")

        client.websocket.send = failing_send

        self.assertEqual(("UNKNOWN", "lookup_failed"), client.get_chat_type(10))
        self.assertEqual({}, client._chat_types)

    def test_lookup_rejects_mismatched_chat_response(self):
        response = {
            "seq": 1,
            "opcode": 61,
            "payload": {"chat": {"id": 11, "type": "DIALOG"}},
        }
        client = self.make_client([response])

        self.assertEqual(("UNKNOWN", "lookup_unknown"), client.get_chat_type(10))
        self.assertEqual({}, client._chat_types)

    def test_lookup_does_not_cache_response_after_connection_changes(self):
        response = {
            "seq": 1,
            "opcode": 61,
            "payload": {"chat": {"id": 10, "type": "DIALOG"}},
        }
        client = self.make_client([response])
        original_recv = client.websocket.recv

        def reconnecting_recv(timeout=None):
            client._reset_connection_state()
            return original_recv(timeout)

        client.websocket.recv = reconnecting_recv

        self.assertEqual(
            ("UNKNOWN", "lookup_connection_changed"), client.get_chat_type(10)
        )
        self.assertEqual({}, client._chat_types)


if __name__ == "__main__":
    unittest.main()
