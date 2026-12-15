from __future__ import annotations

import os
import tempfile
import threading
import time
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

    def race(self, workers: int, target) -> list:
        gate = threading.Barrier(workers)
        results: list = []

        def run() -> None:
            gate.wait()
            results.append(target())

        threads = [threading.Thread(target=run) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        return results

    def slow_send(self, argv, text):
        time.sleep(0.2)  # long enough that every racer has read the receipt first
        return self.send(argv, text)

    def test_concurrent_pages_send_once(self) -> None:
        env = {"TARTCI_LEAD_RELAY_COMMAND": "/usr/local/bin/lead-relay"}
        with mock.patch.dict(os.environ, env, clear=True):
            results = self.race(6, lambda: lead_relay.page(
                self.state, "m5", "store_stall", "halt", now=100, send=self.slow_send))
        self.assertEqual(len(results), 6)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(sum(bool(r["sent"]) for r in results), 1)
        self.assertEqual({r.get("skipped") for r in results if not r["sent"]}, {"daily limit"})

    def test_concurrent_pages_after_an_expired_receipt_send_once(self) -> None:
        env = {"TARTCI_LEAD_RELAY_COMMAND": "/usr/local/bin/lead-relay"}
        with mock.patch.dict(os.environ, env, clear=True):
            lead_relay.page(self.state, "m5", "store_stall", "old", now=100, send=self.send)
            self.calls.clear()
            later = 100 + lead_relay.REPEAT_SECONDS + 1
            self.race(6, lambda: lead_relay.page(
                self.state, "m5", "store_stall", "again", now=later, send=self.slow_send))
        self.assertEqual(len(self.calls), 1)

    def test_concurrent_clears_send_once(self) -> None:
        env = {"TARTCI_LEAD_RELAY_COMMAND": "/usr/local/bin/lead-relay"}
        with mock.patch.dict(os.environ, env, clear=True):
            lead_relay.page(self.state, "m5", "store_stall", "halt", now=100, send=self.send)
            self.calls.clear()
            self.race(6, lambda: lead_relay.clear(
                self.state, "m5", "store_stall", "cleared", send=self.slow_send))
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.state.exists())

    def test_distinct_hosts_do_not_block_each_other(self) -> None:
        # Control: the lock is per receipt, so independent receipts both send.
        env = {"TARTCI_LEAD_RELAY_COMMAND": "/usr/local/bin/lead-relay"}
        other = Path(self.tmp.name) / "other.json"
        with mock.patch.dict(os.environ, env, clear=True):
            lead_relay.page(self.state, "m5", "store_stall", "a", now=100, send=self.send)
            lead_relay.page(other, "m1", "store_stall", "b", now=100, send=self.send)
        self.assertEqual(len(self.calls), 2)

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

    def test_failed_send_starts_the_daily_fuse_and_is_not_an_open_page(self) -> None:
        calls = []

        def fail(argv, text):
            calls.append(text)
            return 1, "down"
        with mock.patch.dict(os.environ, {"TARTCI_LEAD_RELAY_COMMAND": "lead-relay"}, clear=True):
            first = lead_relay.page(self.state, "m5", "store_stall", "x", now=100, send=fail)
            second = lead_relay.page(self.state, "m5", "store_stall", "x", now=200, send=fail)
            cleared = lead_relay.clear(self.state, "m5", "store_stall", "clear", send=self.send)
            later = lead_relay.page(self.state, "m5", "store_stall", "x",
                                    now=100 + lead_relay.REPEAT_SECONDS, send=fail)
        self.assertEqual(first["skipped"], "send failed")
        self.assertEqual(second["skipped"], "daily limit")
        self.assertEqual(cleared["skipped"], "no open page")
        self.assertEqual(later["skipped"], "send failed")
        self.assertEqual(len(calls), 2)

    def test_reclaim_status_clears_only_on_an_ok_state(self) -> None:
        import reclaim_status
        home = Path(self.tmp.name)
        receipt = home / "state" / "reclaim-lead-relay.json"
        receipt.parent.mkdir(parents=True)
        host = os.uname().nodename.split(".")[0]
        env = {"TARTCI_HOME": str(home), "TARTCI_HOST_ID": host,
               "TARTCI_LEAD_RELAY_COMMAND": "lead-relay"}
        for state in ("never", "failed", "low_space", "stale"):
            receipt.write_text('{"key": "%s:pulp_reapers", "sent_at": 1}\n' % host)
            value = {"pulp_reapers_enabled": True, "state": state, "age_seconds": 0}
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(reclaim_status, "status", lambda d=None, v=value: v), \
                    mock.patch.object(reclaim_status, "describe", lambda v: "x"), \
                    mock.patch("lead_relay._send", lambda a, t: (0, "ok")), \
                    mock.patch("lead_relay.page", lambda *a, **k: {}):
                reclaim_status.main([])
            self.assertTrue(receipt.exists(), state)
        value = {"pulp_reapers_enabled": True, "state": "ok", "age_seconds": 5}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(reclaim_status, "status", lambda d=None: value), \
                mock.patch.object(reclaim_status, "describe", lambda v: "x"), \
                mock.patch("lead_relay._send", lambda a, t: (0, "ok")):
            reclaim_status.main([])
        self.assertFalse(receipt.exists())


class CommandResolutionTests(unittest.TestCase):
    """The env var wins; the installed profile's [host] lead_relay_command is the fallback."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.profile = Path(self.tmp.name) / "profile.toml"

    def resolve(self, profile_text: str | None, env: dict | None = None):
        if profile_text is not None:
            self.profile.write_text(profile_text, encoding="utf-8")
        merged = {"TARTCI_FLEET_PROFILE": str(self.profile)}
        merged.update(env or {})
        with mock.patch.dict(os.environ, merged):
            if "TARTCI_LEAD_RELAY_COMMAND" not in merged:
                os.environ.pop("TARTCI_LEAD_RELAY_COMMAND", None)
            return lead_relay.command()

    def test_env_wins_over_the_profile(self) -> None:
        got = self.resolve('[host]\nid = "x"\nlead_relay_command = "profile-relay --a"\n',
                           {"TARTCI_LEAD_RELAY_COMMAND": "env-relay --b"})
        self.assertEqual(got, ["env-relay", "--b"])

    def test_profile_is_the_fallback_when_env_is_unset(self) -> None:
        got = self.resolve('[host]\nid = "x"\nlead_relay_command = "profile-relay --a \'two words\'"\n')
        self.assertEqual(got, ["profile-relay", "--a", "two words"])

    def test_an_empty_env_value_turns_the_relay_off_despite_the_profile(self) -> None:
        got = self.resolve('[host]\nid = "x"\nlead_relay_command = "profile-relay"\n',
                           {"TARTCI_LEAD_RELAY_COMMAND": ""})
        self.assertIsNone(got)

    def test_unset_everywhere_means_no_relay(self) -> None:
        self.assertIsNone(self.resolve('[host]\nid = "x"\n'))
        self.assertIsNone(self.resolve(None))  # profile file from the previous call still has no key
        self.profile.unlink()
        self.assertIsNone(self.resolve(None))  # no profile file at all

    def test_no_committed_profile_sets_the_key(self) -> None:
        for path in sorted((Path(__file__).resolve().parent.parent / "profiles").glob("*.toml")):
            with self.subTest(profile=path.name):
                self.assertNotIn("lead_relay_command", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
