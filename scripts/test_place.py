import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import place


class PlaceTests(unittest.TestCase):
    def setUp(self):
        self.rules = {
            name: place.HostRule(name, max_load=14 if name == "m5" else 30, slots=1,
                                 refuse_while_vm=name == "m5s", flags=("QUIET",) if name == "m5s" else ())
            for name in ("m5", "m3", "m5s")
        }

    def run_place(self, statuses, order=("m5", "m3", "m5s"), execute=None, sleep=None):
        cfg = place.PlacementConfig({"cxx-build": tuple(self.rules[n] for n in order)}, 10)
        calls = []
        def probe(rule):
            calls.append(rule.name)
            value = statuses[rule.name]
            return subprocess.CompletedProcess([], 0, json.dumps(value), "")
        runs = []
        def run(host, command):
            runs.append((host, command))
            return subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(place, "time"):
            result = place.place(cfg, "cxx-build", ["make"], probe=probe,
                                 execute=execute or run, sleep=sleep or (lambda _: None),
                                 now=lambda: 0, log=lambda line: calls.append(line))
        return result, runs, calls

    def test_load_cap_places_on_second_host(self):
        statuses = {"m5": {"load": 16, "leases": [], "capacity": {"available_cores": 2}},
                    "m3": {"load": 3, "leases": [], "capacity": {"available_cores": 2}},
                    "m5s": {"load": 3, "leases": [], "capacity": {"available_cores": 2}}}
        _, runs, _ = self.run_place(statuses)
        self.assertEqual(runs[0][0], "m3")

    def test_preference_wins_when_preferred_host_is_free(self):
        statuses = {n: {"load": 1, "leases": [], "capacity": {"available_cores": 2}} for n in self.rules}
        _, runs, _ = self.run_place(statuses)
        self.assertEqual(runs[0][0], "m5")

    def test_flag_blocks_host(self):
        statuses = {"m5": {"load": 1, "leases": [], "capacity": {"available_cores": 2}},
                    "m3": {"load": 1, "leases": [], "capacity": {"available_cores": 2}},
                    "m5s": {"load": 1, "flags": ["QUIET"], "leases": [], "capacity": {"available_cores": 2}}}
        _, runs, logs = self.run_place(statuses, order=("m5s", "m3"))
        self.assertEqual(runs[0][0], "m3")
        self.assertIn("m5s: blocker QUIET", next(line for line in logs if line.startswith("placement")))

    def test_all_busy_reprobes_until_first_host_frees(self):
        busy = {n: {"load": 1, "leases": [{"id": "x"}], "capacity": {"available_cores": 0}} for n in self.rules}
        free = dict(busy)
        free["m3"] = {"load": 1, "leases": [], "capacity": {"available_cores": 2}}
        calls = {"count": 0}
        def probe(rule):
            current = busy if calls["count"] < 2 else free
            calls["count"] += 1
            return subprocess.CompletedProcess([], 0, json.dumps(current[rule.name]), "")
        cfg = place.PlacementConfig({"cxx-build": (self.rules["m5"], self.rules["m3"])}, 10)
        sleeps = []
        runs = []
        result = place.place(cfg, "cxx-build", ["true"], probe=probe,
                             execute=lambda h, c: runs.append(h) or subprocess.CompletedProcess([], 0),
                             sleep=sleeps.append, now=lambda: 0, log=lambda _: None)
        self.assertEqual(result, 0)
        self.assertEqual(runs, ["m3"])
        self.assertEqual(sleeps, [2.0])

    def test_waits_only_until_max_wait_then_runs_nothing(self):
        busy = {n: {"load": 1, "leases": [{"id": "x"}], "capacity": {"available_cores": 0}} for n in self.rules}
        clock = {"t": 0.0}
        sleeps, runs, logs = [], [], []
        def sleep(seconds):
            sleeps.append(seconds)
            clock["t"] += seconds
        cfg = place.PlacementConfig({"cxx-build": (self.rules["m5"], self.rules["m3"])}, 5)
        result = place.place(cfg, "cxx-build", ["true"],
                             probe=lambda rule: subprocess.CompletedProcess([], 0, json.dumps(busy[rule.name]), ""),
                             execute=lambda h, c: runs.append(h), sleep=sleep, now=lambda: clock["t"],
                             log=logs.append)
        self.assertEqual(result, place.EX_TEMPFAIL)
        self.assertEqual(runs, [])
        self.assertEqual(sleeps, [2.0, 2.0, 2.0])
        self.assertIn("host=none", logs[-1])

    def test_probe_adapter_reports_load_and_flags_on_this_host(self):
        import os, tempfile
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "tartci"
            stub.write_text('#!/bin/sh\necho \'{"leases": [], "capacity": {"available_cores": 2}}\'\n')
            stub.chmod(0o755)
            flag = Path(tmp) / "QUIET"
            flag.touch()
            rule = place.HostRule("local", 99, 1, False, (str(flag), str(Path(tmp) / "absent")))
            result = subprocess.run(["sh", "-c", place.probe_command(rule)], text=True, capture_output=True,
                                    env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"})
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(result.stdout)
        self.assertIsInstance(status["load"], float)
        self.assertEqual(status["flags"], [str(flag)])
        self.assertIsNone(place.skip_reason(rule, {**status, "flags": []}))
        self.assertEqual(place.skip_reason(rule, status), f"blocker {flag}")

    def test_default_execute_streams_and_enters_the_workdir(self):
        statuses = {n: {"load": 1, "leases": [], "capacity": {"available_cores": 2}} for n in self.rules}
        cfg = place.PlacementConfig({"cxx-build": (self.rules["m5"],)}, 10)
        sent = []
        with mock.patch.object(place, "ssh_stream", side_effect=lambda host, cmd: sent.append((host, cmd))
                               or subprocess.CompletedProcess([], 7)):
            result = place.place(cfg, "cxx-build", ["make", "a b"], workdir="/work/tree",
                                 probe=lambda rule: subprocess.CompletedProcess([], 0, json.dumps(statuses[rule.name]), ""),
                                 log=lambda _: None)
        self.assertEqual(result, 7)
        self.assertEqual(sent, [("m5", "cd /work/tree && leased-build --wait-secs 60 -- make 'a b'")])

    def test_one_core_or_exhausted_background_share_is_not_room(self):
        rule = self.rules["m5"]
        one = {"load": 1, "leases": [], "capacity": {"available_cores": 1}}
        share = {"load": 1, "leases": [], "capacity": {"available_cores": 8, "background_available_cores": 1}}
        self.assertEqual(place.skip_reason(rule, one), "lease unavailable (1<2 cores)")
        self.assertEqual(place.skip_reason(rule, share), "lease unavailable (1<2 cores)")
        ok = {"load": 1, "leases": [], "capacity": {"available_cores": 8, "background_available_cores": 2}}
        self.assertIsNone(place.skip_reason(rule, ok))

    def test_lost_lease_race_replaces_on_the_next_host(self):
        free = {"load": 1, "leases": [], "capacity": {"available_cores": 4}}
        cfg = place.PlacementConfig({"cxx-build": (self.rules["m5"], self.rules["m3"])}, 10)
        runs = []
        def execute(host, command):
            runs.append(host)
            return subprocess.CompletedProcess([], 75 if host == "m5" and len(runs) == 1 else 0)
        calls = {"n": 0}
        def probe(rule):
            calls["n"] += 1
            status = free if calls["n"] == 1 else {"load": 1, "leases": [{"id": "x"}], "capacity": {"available_cores": 0}}
            if calls["n"] > 2:
                status = free
            return subprocess.CompletedProcess([], 0, json.dumps(status), "")
        result = place.place(cfg, "cxx-build", ["true"], probe=probe, execute=execute,
                             sleep=lambda _: None, now=lambda: 0, log=lambda _: None)
        self.assertEqual(result, 0)
        self.assertEqual(runs[0], "m5")
        self.assertEqual(len(runs), 2)

    def test_unreachable_host_probe_is_bounded_and_skipped(self):
        def hang(command, **kwargs):
            self.assertEqual(kwargs["timeout"], place.PROBE_TIMEOUT)
            self.assertIn("ConnectTimeout=10", command)
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        with mock.patch.object(subprocess, "run", side_effect=hang):
            result = place.probe_host(self.rules["m5"])
        self.assertEqual(result.returncode, 255)
        self.assertEqual(place.skip_reason(self.rules["m5"], {"error": result.stderr}), "probe timed out")

    def test_unknown_class_and_empty_class_refuse_without_execution(self):
        cfg = place.PlacementConfig({}, 10)
        with self.assertRaisesRegex(ValueError, "unknown job class"):
            place.place(cfg, "missing", ["true"], execute=mock.Mock())
        cfg = place.PlacementConfig({"empty": ()}, 10)
        with self.assertRaisesRegex(ValueError, "unknown job class"):
            place.place(cfg, "empty", ["true"], execute=mock.Mock())

    def test_log_names_every_skipped_host(self):
        statuses = {"m5": {"load": 20, "leases": [], "capacity": {"available_cores": 2}},
                    "m3": {"load": 1, "leases": [{"id": "x"}], "capacity": {"available_cores": 0}},
                    "m5s": {"load": 1, "leases": [], "capacity": {"available_cores": 2}}}
        _, runs, logs = self.run_place(statuses)
        self.assertEqual(runs[0][0], "m5s")
        line = next(line for line in logs if line.startswith("placement"))
        self.assertIn("m5: load 20>14", line)
        self.assertIn("m3: slots 1/1", line)


if __name__ == "__main__":
    unittest.main()
