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
