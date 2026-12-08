"""Regression checks for Android event filtering and command correlation."""

import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from android_bridge import AndroidBridge, AndroidBridgeError, AndroidEventStream
import bridge as bridge_cli


class EventTests(unittest.TestCase):
    def test_enable_does_not_wait_for_a_running_player(self):
        args = SimpleNamespace(adb="adb", serial="serial", package="com.example.game",
                               channel="agentbridge", payload=None, enable=False,
                               action="enable", events=False, timeout=1)
        with patch.object(AndroidBridge, "enable") as enable, \
             patch.object(AndroidBridge, "send") as send, \
             patch.object(bridge_cli, "emit_json") as emit:
            self.assertEqual(bridge_cli.cmd_device(args), 0)
        enable.assert_called_once()
        send.assert_not_called()
        emit.assert_called_once_with({"ok": True, "action": "enable"})

    def test_events_filter_other_packages_and_preserve_unmatched_events(self):
        bridge = AndroidBridge("adb", "serial", "com.example.game", "agentbridge")
        stream = AndroidEventStream(bridge)
        valid = {"protocol": 1, "package": bridge.package, "channel": bridge.channel,
                 "session": "session-a", "sequence": 1, "type": "state"}
        response = {**valid, "sequence": 2, "type": "response", "id": "request-a"}
        wrong_package = {**response, "package": "com.example.other"}
        stream.process = SimpleNamespace(
            stdout=io.StringIO("not-json\n" + json.dumps(wrong_package) + "\n" +
                               json.dumps(valid) + "\n" + json.dumps(response) + "\n"),
            poll=lambda: None)
        stream._read()
        found = stream.wait_for(lambda item: item.get("id") == "request-a", 1)
        self.assertEqual(found["sequence"], 2)
        self.assertEqual(stream.wait_for(lambda item: item["type"] == "state", 1), valid)
        self.assertTrue(stream.events.empty())

    def test_overflow_is_reported(self):
        stream = AndroidEventStream(AndroidBridge("adb", "serial", "com.example.game"))
        stream.overflow.set()
        with self.assertRaisesRegex(AndroidBridgeError, "overflowed"):
            stream.wait_for(lambda _: True, 1)

    def test_event_driven_send_reads_response_once(self):
        bridge = AndroidBridge("adb", "serial", "com.example.game")
        calls = []
        request = {}

        def private(command, *, data=None, optional=False):
            calls.append(command)
            if data is not None:
                request.update(json.loads(data))
                return SimpleNamespace(returncode=0, stdout=b"")
            if command.startswith("cat "):
                result = {"id": request["id"], "action": request["action"], "ok": True}
                return SimpleNamespace(returncode=0, stdout=json.dumps(result).encode())
            return SimpleNamespace(returncode=0, stdout=b"")

        class EventSource:
            def wait_for(self, predicate, timeout):
                event = {"type": "response", "id": request["id"]}
                if not predicate(event):
                    raise AssertionError("wrong response correlation")
                return event

        bridge.private = private
        self.assertTrue(bridge.send("status", timeout=2, event_stream=EventSource())["ok"])
        self.assertEqual(len([cmd for cmd in calls if cmd.startswith("cat ")]), 1)


if __name__ == "__main__":
    unittest.main()
