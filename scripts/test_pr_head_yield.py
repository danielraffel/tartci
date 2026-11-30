#!/usr/bin/env python3
"""A PR-head claim waits for another repository's merge group (scripts/pr_head_yield.py).

m5studio, 2026-11-30: the 20-core gate reserve holds Pulp's two 8-core gate
VMs, so Vellum's gate-priority merge group cannot start while Pulp keeps both
slots busy with PR-head proofs.
"""

from __future__ import annotations

import testing_support  # noqa: E402,F401
import datetime as dt
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import pr_head_yield

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "providers/tart-macos/pr-head-yield.lib.sh"
PROFILE = ROOT / "profiles/m5studio-macos-fleet.toml"
VELLUM = "Generous-Corp/vellum"
PR_HEAD = "pulp-build-pr-head"


def iso(delta: int = 0) -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=delta)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def write(directory: Path, runner: str, tier: str, classes: dict, written: str = "") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{runner}.slot-demand.{tier}.json").write_text(json.dumps({
        "schema": 1, "written_at": written or iso(), "witness_only": True,
        "classes": classes}))


MG = {"merge_group": {"count": 1, "oldest_created_at": iso(-900)}}
PR = {"pull_request": {"count": 3, "oldest_created_at": iso(-1200)}}
NONE: dict = {}


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.own = self.tmp / "pulp-gate-slot2"
        self.vellum = [self.tmp / "vellum-gate", self.tmp / "vellum-gate-slot2"]
        # Pulp slot 2 just scanned in its order: release, merge group empty; PR head queued.
        write(self.own, "pulp", "pulp-release-tagged", NONE)
        write(self.own, "pulp", "pulp-build-merge-group", NONE)
        write(self.own, "pulp", PR_HEAD, PR)

    def decide(self) -> str:
        return pr_head_yield.decide(str(self.own), [str(d) for d in self.vellum], 600)


class DecideTests(Case):
    def test_yields_to_vellum_merge_group_when_pulp_has_only_pr_head(self) -> None:
        write(self.vellum[0], "vellum", "vellum-build-macos-merge-group", MG)
        line = self.decide()
        self.assertTrue(line.startswith("yield "), line)
        self.assertIn("demand=1", line)

    def test_pulp_merge_group_demand_claims(self) -> None:
        write(self.vellum[0], "vellum", "vellum-build-macos-merge-group", MG)
        write(self.own, "pulp", "pulp-build-merge-group", MG)
        self.assertEqual(self.decide(), "claim reason=own_merge_group_demand")

    def test_pulp_release_demand_claims(self) -> None:
        write(self.vellum[0], "vellum", "vellum-build-macos-merge-group", MG)
        for tier in ("pulp-release-tagged", "pulp-release-pr-gate"):
            with self.subTest(tier=tier):
                write(self.own, "pulp", "pulp-release-tagged", NONE)
                write(self.own, "pulp", tier, {"push": {"count": 1, "oldest_created_at": iso(-60)}})
                self.assertEqual(self.decide(), "claim reason=own_release_demand")
                (self.own / f"pulp.slot-demand.{tier}.json").unlink()

    def test_unreadable_other_demand_claims(self) -> None:
        # No file, a stale file, a corrupt file: never block on unknown.
        self.assertEqual(self.decide(), "claim reason=other_demand_unknown")
        write(self.vellum[0], "vellum", "vellum-build-macos-merge-group", MG, written=iso(-3600))
        self.assertEqual(self.decide(), "claim reason=other_demand_unknown")
        (self.vellum[1]).mkdir(parents=True)
        (self.vellum[1] / "vellum.slot-demand.x.json").write_text("{not json")
        self.assertEqual(self.decide(), "claim reason=other_demand_unknown")

    def test_vellum_without_merge_group_demand_claims(self) -> None:
        write(self.vellum[0], "vellum", "vellum-build-macos", PR)
        self.assertEqual(self.decide(), "claim reason=no_other_merge_group_demand")


class ShellGateTests(Case):
    def gate(self, labels: str, env: str) -> subprocess.CompletedProcess:
        script = (
            "set -euo pipefail\n"
            f"TARTCI_ROOT={ROOT}\nREPO=Generous-Corp/pulp\nSTATE_DIR={self.own}\n"
            "note(){ echo \"NOTE $*\"; }\nevent(){ echo \"EVENT $*\"; }\n"
            + env +
            f"source {LIB}\n"
            f"tartci_pr_head_yield_gate {labels} && echo CLAIM || echo WAIT\n"
            f"tartci_pr_head_yield_gate {labels} && echo CLAIM || echo WAIT\n"
            "tartci_pr_head_yield_gate self-hosted,pulp-build-merge-group && echo MG_CLAIM || echo MG_WAIT\n"
        )
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    def keyed(self) -> str:
        dirs = "\n".join(str(d) for d in self.vellum)
        return (f"TARTCI_PR_HEAD_YIELD_REPO={VELLUM}\nTARTCI_PR_HEAD_YIELD_TIER={PR_HEAD}\n"
                f"TARTCI_PR_HEAD_YIELD_DIRS='{dirs}'\n")

    def test_the_lane_waits_once_logged_and_merge_group_claims(self) -> None:
        write(self.vellum[1], "vellum", "vellum-build-macos-merge-group", MG)
        proc = self.gate(f"self-hosted,{PR_HEAD}", self.keyed())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.count("WAIT"), 2, proc.stdout)
        self.assertEqual(proc.stdout.count("EVENT pr_head_yield_to_merge_group"), 1, proc.stdout)
        self.assertIn(f"EVENT pr_head_yield_to_merge_group repo={VELLUM} demand=1", proc.stdout)
        self.assertIn("MG_CLAIM", proc.stdout)
        self.assertIn("EVENT pr_head_yield_ended", proc.stdout)

    def test_no_effect_without_the_key(self) -> None:
        write(self.vellum[1], "vellum", "vellum-build-macos-merge-group", MG)
        proc = self.gate(f"self-hosted,{PR_HEAD}", "")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.count("CLAIM"), 3, proc.stdout)
        self.assertNotIn("EVENT", proc.stdout)

    def test_the_runner_consults_the_gate_before_claiming(self) -> None:
        text = (ROOT / "providers/tart-macos/runner.sh").read_text()
        self.assertIn('tartci_pr_head_yield_gate "$selected_labels" || ph=1', text)
        self.assertIn('[ "$ph" -eq 0 ] && [ "$pc" -eq 0 ] && [ "$sp" -eq 0 ] '
                      '&& resv="$(tartci_warm_or_claim_slot', text)


class ProfileTests(unittest.TestCase):
    def test_only_m5studio_pulp_gate_slot2_renders_it(self) -> None:
        if not testing_support.HAVE_TOMLLIB:
            self.skipTest(testing_support.REASON)
        import macos_fleet_lanes as fleet
        seen = []
        for path in sorted((ROOT / "profiles").glob("*-macos-fleet.toml")):
            data = fleet.load(path)
            for lane in data["lane"]:
                for slot in range(1, lane.get("supervisors", 1) + 1):
                    env = fleet.lane_plist(data, lane, slot=slot)["EnvironmentVariables"]
                    if "TARTCI_PR_HEAD_YIELD_REPO" in env:
                        seen.append((path.name, lane["id"], slot, env))
        self.assertEqual([(n, l, s) for n, l, s, _ in seen],
                         [("m5studio-macos-fleet.toml", "pulp-gate", 2)])
        env = seen[0][3]
        self.assertEqual(env["TARTCI_PR_HEAD_YIELD_REPO"], VELLUM)
        self.assertEqual(env["TARTCI_PR_HEAD_YIELD_TIER"], PR_HEAD)
        self.assertEqual([p.rsplit("/", 1)[1] for p in env["TARTCI_PR_HEAD_YIELD_DIRS"].split("\n")],
                         ["vellum-gate", "vellum-gate-slot2"])

    def test_the_validator_refuses_bad_entries(self) -> None:
        if not testing_support.HAVE_TOMLLIB:
            self.skipTest(testing_support.REASON)
        import macos_fleet_lanes as fleet
        body = PROFILE.read_text()
        good = ('yield_pr_head_to = [{ repo = "Generous-Corp/vellum", class = "merge_group", '
                'tier = "pulp-build-pr-head", slots = [2] }]')
        self.assertIn(good, body)
        bad = {
            "class": good.replace('"merge_group"', '"pull_request"'),
            "tier": good.replace('"pulp-build-pr-head"', '"pulp-build-merge-group"'),
            "slots": good.replace("slots = [2]", "slots = [3]"),
            "repo": good.replace("Generous-Corp/vellum", "Generous-Corp/nowhere"),
        }
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m5studio.toml"
            for name, line in bad.items():
                with self.subTest(name=name):
                    path.write_text(body.replace(good, line, 1))
                    with self.assertRaisesRegex(ValueError, "yield_pr_head_to"):
                        fleet.load(path)


if __name__ == "__main__":
    unittest.main()
