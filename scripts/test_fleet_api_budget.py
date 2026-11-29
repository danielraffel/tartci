#!/usr/bin/env python3
"""The profile validator refuses a lane that queue_scan.py would refuse to scan.

tartci#1347 set m3's vellum-gate forced_discoveries_per_hour to 13. The
validator passed it, then queue_scan.py's argument check refused every scan
(4046 > 4000 calls/hour) and the lane went scan-blind.
"""
from __future__ import annotations

import testing_support  # noqa: E402
testing_support.skip_module_without_tomllib()
import tempfile
import unittest
from pathlib import Path

import macos_fleet_lanes as fleet
import queue_scan

ROOT = Path(__file__).resolve().parents[1]
PROFILES = sorted((ROOT / "profiles").glob("*-macos-fleet.toml"))
M3 = ROOT / "profiles" / "m3-macos-fleet.toml"
SHARE = "forced_discoveries_per_hour = 8\n"


def load_text(body: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "profile.toml"
        path.write_text(body)
        return fleet.load(path)


class FleetApiBudgetTests(unittest.TestCase):
    def test_thirteen_on_m3_is_refused_naming_the_lane_and_numbers(self) -> None:
        body = M3.read_text()
        self.assertEqual(body.count(SHARE), 1)
        with self.assertRaises(ValueError) as caught:
            load_text(body.replace(SHARE, "forced_discoveries_per_hour = 13\n"))
        message = str(caught.exception)
        self.assertIn("vellum-gate", message)
        self.assertIn("(4046 > 4000 calls/hour)", message)
        self.assertIn("forced_discoveries_per_hour = 13", message)

    def test_eight_on_m3_passes(self) -> None:
        load_text(M3.read_text())

    def test_the_boundary_matches_queue_scan(self) -> None:
        body = M3.read_text()
        load_text(body.replace(SHARE, "forced_discoveries_per_hour = 9\n"))
        with self.assertRaisesRegex(ValueError, "exceed fleet API budget"):
            load_text(body.replace(SHARE, "forced_discoveries_per_hour = 10\n"))

    def test_the_validator_and_queue_scan_share_one_computation(self) -> None:
        defaults = queue_scan.BUDGET_DEFAULTS
        calls = queue_scan.fleet_discovery_calls_per_hour(
            discovery_ttl=defaults["TARTCI_QUEUE_DISCOVERY_TTL_SECS"],
            maximum_calls=queue_scan.scan_maximum_calls(
                defaults["TARTCI_QUEUE_RUN_PAGES"], defaults["TARTCI_QUEUE_JOB_FETCHES"]),
            expected_fleet_hosts=defaults["TARTCI_QUEUE_EXPECTED_FLEET_HOSTS"],
            expected_discovery_namespaces=defaults["TARTCI_QUEUE_EXPECTED_DISCOVERY_NAMESPACES"],
            forced_discoveries_per_hour=13,
        )
        self.assertEqual(calls, 4046)

    def test_every_shipped_profile_passes_validation(self) -> None:
        self.assertGreaterEqual(len(PROFILES), 4)
        for path in PROFILES:
            with self.subTest(profile=path.name):
                fleet.load(path)


if __name__ == "__main__":
    unittest.main()
