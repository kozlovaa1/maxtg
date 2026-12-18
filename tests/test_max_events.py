import contextlib
import io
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

from classes import MaxMessageEvent
from max import MaxClient


def message_frame(status_marker=None, **overrides):
    message = {
        "id": "mid-1",
        "time": 1000,
        "sender": 42,
        "text": "private-text",
        "attaches": [],
    }
    if status_marker is not None:
        message["status"] = status_marker
    message.update(overrides)
    return {
        "cmd": 0,
        "seq": 7,
        "opcode": 128,
        "payload": {"chatId": -100, "message": message},
    }


class MaxMessageEventTest(unittest.TestCase):
    def test_classifies_observed_created_status(self):
        event = MaxMessageEvent.from_frame(message_frame())

        self.assertEqual("created", event.event_type)
        self.assertEqual("mid-1", event.message_id)
        self.assertEqual(1000, event.revision)
        self.assertEqual("UNKNOWN", event.chat_type)

    def test_extracts_chat_type_from_event_metadata_without_message_content(self):
        frame = message_frame()
        frame["payload"]["chatType"] = "dialog"

        event = MaxMessageEvent.from_frame(frame)

        self.assertEqual("DIALOG", event.chat_type)
        self.assertEqual("event_chatType", event.chat_type_source)

    def test_rejects_unknown_chat_type_value(self):
        frame = message_frame()
        frame["payload"]["chat"] = {"type": "PRIVATE_GROUP"}

        event = MaxMessageEvent.from_frame(frame)

        self.assertEqual("UNKNOWN", event.chat_type)
        self.assertEqual("unknown", event.chat_type_source)

    def test_classifies_observed_edited_status_and_update_revision(self):
        event = MaxMessageEvent.from_frame(message_frame("EDITED", updateTime=1200))

        self.assertEqual("edited", event.event_type)
        self.assertEqual(1200, event.revision)

    def test_classifies_observed_removed_status_without_full_message(self):
        event = MaxMessageEvent.from_frame(
            message_frame("REMOVED", time=None, sender=None, text=None, attaches=None)
        )

        self.assertEqual("removed", event.event_type)
        self.assertIsNone(event.revision)
        self.assertEqual((), event.attaches)

    def test_unknown_status_is_not_treated_as_create(self):
        event = MaxMessageEvent.from_frame(message_frame("SOMETHING_NEW"))

        self.assertEqual("unknown", event.event_type)

    def test_missing_source_key_is_unknown(self):
        frame = message_frame("EDITED")
        del frame["payload"]["message"]["id"]

        event = MaxMessageEvent.from_frame(frame)

        self.assertEqual("unknown", event.event_type)

    def test_event_handler_receives_remove_without_message_hydration(self):
        client = MaxClient("token")
        client._log_level = "ERROR"
        received = []

        @client.on_message_event
        def handle_event(_client, event):
            received.append(event)

        client._process_message(
            message_frame("REMOVED", time=None, sender=None, text=None, attaches=None)
        )

        self.assertEqual(1, len(received))
        self.assertEqual("removed", received[0].event_type)

    def test_metadata_probe_does_not_log_message_text(self):
        client = MaxClient("token")
        client._monitor_debug = True
        client._log_level = "INFO"

        @client.on_message_event
        def handle_event(_client, _event):
            return None

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            client._process_message(message_frame("EDITED", updateTime=1200))

        log_output = output.getvalue()
        self.assertIn("event=message_event_observed", log_output)
        self.assertIn("status=EDITED", log_output)
        self.assertIn("chat_type=UNKNOWN", log_output)
        self.assertNotIn("private-text", log_output)


if __name__ == "__main__":
    unittest.main()
