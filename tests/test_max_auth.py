import json
import struct
import sys
import types
import unittest
from unittest.mock import patch
import msgpack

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
    def __init__(self, responses):
        self.responses = list(responses)
        self.sent = []

    def send(self, payload):
        self.sent.append(payload)

    def recv(self):
        payload = msgpack.packb(json.loads(self.responses.pop(0))["payload"], use_bin_type=True)
        return struct.pack(">BBHHI", 11, 1, 0, 0, len(payload)) + payload


class MaxAuthTest(unittest.TestCase):
    def test_connect_accepts_nested_profile_contact(self):
        websocket = FakeWebsocket([
            json.dumps({"payload": {"ok": True}}),
            json.dumps({"payload": {"profile": {"contact": {"id": 7}}, "chats": []}}),
        ])
        client = MaxClient(token="test-token")

        with patch("max.connect", return_value=websocket):
            client.connect()

        self.assertEqual(7, client.me.contact.id)
        self.assertTrue(client._connected)

    def test_connect_caches_normalized_chat_types_from_login(self):
        websocket = FakeWebsocket(
            [
                json.dumps({"payload": {"ok": True}}),
                json.dumps(
                    {
                        "payload": {
                            "profile": {"id": 7},
                            "chats": [
                                {"id": 10, "type": "dialog"},
                                {"id": 11, "type": "CHAT", "title": " Test group "},
                                {"id": 12, "type": "unsupported"},
                                {"id": 13, "type": "CHANNEL", "title": "Test channel"},
                            ],
                        }
                    }
                ),
            ]
        )
        client = MaxClient(token="test-token")
        client._log_level = "ERROR"

        with patch("max.connect", return_value=websocket):
            client.connect()

        self.assertEqual({10: "DIALOG", 11: "CHAT", 13: "CHANNEL"}, client._chat_types)
        self.assertEqual("Test group", client.get_cached_chat_title(11))
        self.assertEqual("Test channel", client.get_cached_chat_title(13))
        self.assertIsNone(client.get_cached_chat_title(10))

    def test_connect_reports_auth_response_without_profile(self):
        websocket = FakeWebsocket(
            [
                json.dumps({"payload": {"ok": True}}),
                json.dumps(
                    {
                        "payload": {
                            "error": "auth.failed",
                            "localizedMessage": "Bad token",
                        }
                    }
                ),
            ]
        )
        client = MaxClient(token="test-token")
        errors = []

        @client.on_error
        def on_error(key, text):
            errors.append((key, text))

        with patch("max.connect", return_value=websocket):
            with self.assertRaisesRegex(RuntimeError, "Max auth/connect failed"):
                client.connect()

        self.assertEqual("max-auth", errors[0][0])
        self.assertIn("auth.failed: Bad token", errors[0][1])
        self.assertFalse(client._connected)


if __name__ == "__main__":
    unittest.main()
