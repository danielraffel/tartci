from __future__ import annotations

import os
import tempfile
import unittest
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import lead_relay


class LeadRelayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "relay.json"
        self.calls: list[tuple[list[str], str]] = []

    def send(self, argv, text):
        self.calls.append((list(argv), text))
        return 0, "sent"

    def test_default_off(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            out = lead_relay.page(self.state, "m5", "self_update_halt", "halt", send=self.send)
        self.assertEqual(out["skipped"], "disabled")
        self.assertEqual(self.calls, [])

    def test_deduplicates_per_host_and_class(self) -> None:
        env = {"TARTCI_LEAD_RELAY_COMMAND": "/usr/local/bin/lead-relay"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertTrue(lead_relay.page(self.state, "m5", "store_stall", "first",
                                             now=100, send=self.send)["sent"])
            self.assertEqual(lead_relay.page(self.state, "m5", "store_stall", "again",
                                              now=200, send=self.send)["skipped"], "daily limit")
            self.assertTrue(lead_relay.page(self.state, "m5", "self_update_halt", "other",
                                             now=200, send=self.send)["sent"])
        self.assertEqual(len(self.calls), 2)

    def test_repeats_after_a_day(self) -> None:
        with mock.patch.dict(os.environ, {"TARTCI_LEAD_RELAY_COMMAND": "lead-relay --stdin"}, clear=True):
            lead_relay.page(self.state, "m5", "store_stall", "first", now=100, send=self.send)
            out = lead_relay.page(self.state, "m5", "store_stall", "daily", now=100 + lead_relay.REPEAT_SECONDS,
                                  send=self.send)
        self.assertTrue(out["sent"])
        self.assertEqual(len(self.calls), 2)

    def test_clear_sends_and_removes_open_receipt(self) -> None:
        with mock.patch.dict(os.environ, {"TARTCI_LEAD_RELAY_COMMAND": "lead-relay"}, clear=True):
            lead_relay.page(self.state, "m5", "store_stall", "open", now=100, send=self.send)
            out = lead_relay.clear(self.state, "m5", "store_stall", "clear", send=self.send)
        self.assertTrue(out["sent"])
        self.assertFalse(self.state.exists())
        self.assertEqual([text for _, text in self.calls], ["open", "clear"])


if __name__ == "__main__":
    unittest.main()
