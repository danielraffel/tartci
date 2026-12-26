#!/usr/bin/env python3
"""VM lease waiters: a higher-priority VM lane is not beaten to the cores by a
lower one that merely called acquire first (scripts/leases.py, opt-in).

The shape is m5's on 2026-09-27: a 14-core lease universe whose 6-core non-gate
budget is held by a Shipyard-governed agent build (priority 40), leaving room
for exactly one 6-core gate VM, with several VM lanes each acquiring after a
~40 s admission precheck.
"""

from __future__ import annotations

import testing_support  # noqa: E402
from contextlib import redirect_stdout
import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import leases

SCRIPT = Path(__file__).with_name("leases.py")
MACOS_PROVIDER = SCRIPT.parents[1] / "providers" / "tart-macos"

CAPACITY = 14
RESERVED = 8  # non-gate budget = 6: exactly the agent build's share
VM_KIND = "tart-macos-vm"


class WaiterTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = root / "leases"
        # Isolate from the host's installed fleet profile (its [leases] table
        # and agent floor must not leak into a unit test).
        self.profile = root / "fleet.toml"
        self.profile.write_text('schema = 1\n[host]\nid = "test"\n', encoding="utf-8")
        self.disk = root / "vms"
        self.disk.mkdir()
        self.env = {
            k: v for k, v in os.environ.items()
            if k not in ("TARTCI_RANK_VM_WAITERS", "TARTCI_VM_WAITER_FRESH_SECS")
        }
        self.env["TARTCI_FLEET_PROFILE"] = str(self.profile)
        self.env["TARTCI_GOV_INTERACTIVE_SHARE_CORES"] = "14"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def knob(self, on: bool) -> None:
        self.profile.write_text(
            'schema = 1\n[host]\nid = "test"\n[leases]\n'
            f'rank_vm_waiters = {"true" if on else "false"}\n',
            encoding="utf-8",
        )

    def cli_args(self, *args: str) -> list[str]:
        return [*args, "--store-dir", str(self.store),
                "--capacity", str(CAPACITY), "--reserved-gate-cores", str(RESERVED),
                "--capacity-mem-mb", "0", "--agent-floor-cores", "0", "--json"]

    def cli(self, *args: str) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), *self.cli_args(*args)],
            text=True, capture_output=True, check=False, env=self.env,
        )
        try:
            body = json.loads(proc.stdout)
        except ValueError:
            self.fail(f"{args}: rc={proc.returncode} stdout={proc.stdout} stderr={proc.stderr}")
        return proc.returncode, body

    def agent_build(self, lease_id: str = "agent-build", cores: int = 6,
                    priority: str = "build") -> tuple[int, dict]:
        return self.cli("acquire", "--id", lease_id, "--cores", str(cores),
                        "--priority", priority, "--kind", "pulp-governed-build",
                        "--pid", str(os.getpid()))

    def vm(self, lease_id: str, priority: str, cores: int = 6, waiter: str = "",
           memory_only: bool = False) -> tuple[int, dict]:
        args = ["acquire", "--id", lease_id, "--priority", priority,
                "--kind", VM_KIND, "--pid", str(os.getpid()),
                "--disk-path", str(self.disk)]
        args += ["--cores", "0", "--memory-only", "--mem-mb", "4096"] if memory_only \
            else ["--cores", str(cores)]
        if waiter:
            args += ["--waiter-id", waiter]
        return self.cli(*args)

    def wait(self, waiter: str, priority: str, cores: int = 6, *, lane: str = "",
             pid: int | None = None, kind: str = VM_KIND) -> tuple[int, dict]:
        return self.cli("wait", "--id", waiter, "--cores", str(cores),
                        "--priority", priority, "--kind", kind,
                        "--lane", lane or waiter, "--pid", str(pid or os.getpid()))

    def waiter_rows(self) -> list[dict]:
        path = self.store / "waiters.json"
        return json.loads(path.read_text()) if path.exists() else []


class MacOSGuestCapTests(WaiterTestCase):
    now = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)

    def setUp(self) -> None:
        super().setUp()
        self.env["TARTCI_RANK_VM_WAITERS"] = "1"
        self.cap_file = self.disk.parent / "cap"
        self.env["TARTCI_MACOS_CAP_FILE"] = str(self.cap_file)
        self.env["TARTCI_GOVERNOR_FILE"] = str(self.disk.parent / "absent-governor.toml")
        self.env.pop("TARTCI_MACOS_VM_CAP", None)
        self.env.pop("PULP_VM_CAP", None)

    def cli(self, *args: str) -> tuple[int, dict]:
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), redirect_stdout(output), \
             mock.patch.object(leases, "pid_start", return_value="fake-start"), \
             mock.patch.object(leases, "_pid_exists", return_value=True), \
             mock.patch.object(leases, "host_boot_time", return_value="fake-boot"), \
             mock.patch.object(leases, "utcnow", return_value=self.now), \
             mock.patch.object(leases, "running_tart_vms", return_value=set()):
            rc = leases.main(self.cli_args(*args))
        return rc, json.loads(output.getvalue())

    def test_startup_cap_lower_than_profile_applies_without_cap_file(self) -> None:
        self.profile.write_text(
            'schema = 1\n[leases]\nmacos_vm_cap = 2\n', encoding="utf-8"
        )
        self.env["TARTCI_MACOS_VM_CAP"] = "1"
        self.cap_file.unlink(missing_ok=True)

        args = leases.parse_args(["status", "--capacity", "14", "--reserved-gate-cores", "8"])
        with mock.patch.dict(os.environ, self.env, clear=True):
            config = leases.capacity_config(args)

        self.assertEqual(config["macos_vm_cap"], 1)

    def publish_runner_cap(self, env_cap: str, *args: str) -> int:
        runner = (MACOS_PROVIDER / "runner.sh").read_text()
        startup = next(line for line in runner.splitlines() if line.startswith("CAP="))
        parser = runner[runner.index("while [ $# -gt 0 ]; do case"):]
        parser = parser[:parser.index("esac; done") + len("esac; done")]
        env = dict(self.env, TARTCI_LEASE_DIR=str(self.store), TARTCI_MACOS_VM_CAP=env_cap)
        script = f"""set -eu
{startup}
{parser}
source "{MACOS_PROVIDER / 'macos-vm-cap.lib.sh'}"
tartci_pid_token() {{ printf fake-start; }}
RUNNER_NAME=test-runner
tartci_publish_startup_macos_cap
tartci_effective_cap
"""
        proc = subprocess.run(
            ["/bin/bash", "-c", script, "test-runner", *args],
            env=env, text=True, capture_output=True, check=True,
        )
        return int(proc.stdout)

    def test_runner_cli_cap_allows_build_backfill(self) -> None:
        self.assertEqual(self.publish_runner_cap("2", "--cap", "01"), 1)
        self.assertEqual(self.vm("guest", "gate")[0], 0)
        self.assertEqual(self.agent_build("running-build", cores=3)[0], 0)
        self.assertEqual(self.wait("gate-waiter", "gate")[0], 0)

        rc, body = self.agent_build("backfill", cores=1)
        self.assertEqual(rc, 0, body.get("reason"))
        rc, status = self.cli("status")
        self.assertEqual(rc, 0, status)
        self.assertEqual(status["macos_guests"]["cap"], 1)

    def test_runner_only_env_cap_yields_to_live_file_and_survives_its_removal(self) -> None:
        self.cap_file.write_text("2\n")
        self.assertEqual(self.publish_runner_cap("1"), 2)
        self.assertEqual(self.cli("status")[1]["macos_guests"]["cap"], 2)
        self.cap_file.unlink()
        self.assertEqual(self.cli("status")[1]["macos_guests"]["cap"], 1)

    def test_missing_stale_or_invalid_receipt_uses_existing_fallback(self) -> None:
        self.assertEqual(self.cli("status")[1]["macos_guests"]["cap"], 2)
        self.store.mkdir(exist_ok=True)
        receipt = self.store / "macos-cap.test.1.receipt"
        for payload in ("1 123 old-start\n", "invalid\n", "3 123 fake-start\n"):
            with self.subTest(payload=payload):
                receipt.write_text(payload)
                self.assertEqual(self.cli("status")[1]["macos_guests"]["cap"], 2)

    def test_conflicting_runner_caps_use_existing_fallback(self) -> None:
        self.assertEqual(self.publish_runner_cap("1"), 1)
        (self.store / "macos-cap.other.1.receipt").write_text("2 123 fake-start\n")
        self.assertEqual(self.cli("status")[1]["macos_guests"]["cap"], 2)

    def test_builds_backfill_at_guest_cap_and_drain_when_a_slot_opens(self) -> None:
        self.cap_file.write_text("2\n", encoding="utf-8")
        self.assertEqual(self.vm("guest-a", "gate", cores=6)[0], 0)
        self.assertEqual(self.vm("guest-b", "gate", cores=2)[0], 0)
        self.assertEqual(self.wait("merge-waiter", "60")[0], 0)
        self.assertEqual(self.wait("release-waiter", "60")[0], 0)

        rc, status = self.cli("status")
        self.assertEqual(rc, 0, status)
        self.assertEqual(status["macos_guests"]["reason"], "slot_full")
        self.assertEqual(status["capacity"]["available_cores"], 6)
        rc, body = self.agent_build("backfill", cores=3)
        self.assertEqual(rc, 0, body)

        self.assertEqual(self.cli("release", "--id", "guest-b")[0], 0)
        rc, body = self.agent_build("replacement", cores=1)
        self.assertEqual((rc, body.get("reason")), (75, "deferred_to_waiter"), body)
        self.assertEqual(self.cli("release", "--id", "backfill")[0], 0)
        rc, body = self.vm("merge-vm", "60", waiter="merge-waiter")
        self.assertEqual(rc, 0, body)


    def test_eligible_gate_guest_can_drain_interactive_builds(self) -> None:
        self.cap_file.write_text("2\n", encoding="utf-8")
        self.assertEqual(self.vm("guest", "gate", cores=6)[0], 0)
        self.assertEqual(self.agent_build("backfill", cores=3)[0], 0)
        self.assertEqual(self.wait("gate-waiter", "gate")[0], 0)

        rc, body = self.cli("acquire", "--id", "interactive", "--cores", "1",
                            "--class", "interactive", "--priority", "build")
        self.assertEqual((rc, body.get("reason")), (75, "deferred_to_waiter"), body)
        self.assertEqual(self.cli("release", "--id", "backfill")[0], 0)
        self.assertEqual(self.vm("gate-vm", "gate", waiter="gate-waiter")[0], 0)

    def test_prompt_reserve_counts_only_waiters_that_can_take_a_slot(self) -> None:
        self.cap_file.write_text("1\n", encoding="utf-8")
        self.assertEqual(self.vm("guest", "gate", cores=4)[0], 0)
        self.assertEqual(self.wait("macos-waiter", "gate")[0], 0)
        self.assertEqual(self.wait("linux-waiter", "gate", cores=2, kind="tart-linux-vm")[0], 0)

        options = ("--dynamic-lending", "on", "--gate-prompt-reserve-cores", "0")
        rc, status = self.cli("status", *options)
        self.assertEqual(rc, 0, status)
        self.assertEqual(status["macos_guests"]["reason"], "slot_full")
        self.assertEqual(status["capacity"]["gate_prompt_reserve_cores"], 2)

        self.assertEqual(self.cli("release", "--id", "guest")[0], 0)
        rc, status = self.cli("status", *options)
        self.assertEqual(rc, 0, status)
        self.assertEqual(status["capacity"]["gate_prompt_reserve_cores"], 8)


    def test_parked_guest_preserves_its_waiter_reserve_at_cap(self) -> None:
        self.cap_file.write_text("1\n", encoding="utf-8")
        self.assertEqual(self.vm("parked-guest", "gate", memory_only=True)[0], 0)
        self.assertEqual(self.wait("warm-handoff", "gate")[0], 0)

        rc, status = self.cli("status", "--gate-prompt-reserve-cores", "0")
        self.assertEqual(rc, 0, status)
        self.assertEqual(status["macos_guests"]["reason"], "slot_full")
        self.assertEqual(status["capacity"]["gate_prompt_reserve_cores"], 6)


class RaceTests(WaiterTestCase):
    def test_a_waiting_vm_runner_gets_the_next_non_gate_cores_before_a_build(self) -> None:
        self.knob(True)
        self.assertEqual(self.agent_build("agent-build", cores=4)[0], 0)
        self.assertEqual(
            self.wait("waiter-fleet-handbook", "vm", cores=2,
                       lane="fleet-handbook-ci")[0], 0
        )
        rc, body = self.agent_build("agent-build-next", cores=2)
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"))
        self.assertEqual(body["waiter"]["lane"], "fleet-handbook-ci")
        rc, body = self.vm("vm-fleet-handbook", "vm", cores=2,
                           waiter="waiter-fleet-handbook")
        self.assertEqual(rc, 0, body)

    def test_builds_holding_the_cap_drain_toward_a_waiting_runner(self) -> None:
        """m5studio 2026-12-13: builds held 5 of the 6 non-gate cores, so the
        2-core Linux runner never fit and each freed core went to the next build."""
        self.knob(True)
        self.assertEqual(self.agent_build("agent-build", cores=5)[0], 0)
        self.assertEqual(
            self.wait("waiter-fleet-handbook", "vm", cores=2,
                      lane="fleet-handbook-ci")[0], 0
        )
        rc, body = self.agent_build("agent-build-next", cores=1)
        self.assertEqual((rc, body.get("reason")), (75, "deferred_to_waiter"), body)
        self.assertEqual(body["waiter"]["lane"], "fleet-handbook-ci")
        self.cli("release", "--id", "agent-build")
        rc, body = self.vm("vm-fleet-handbook", "vm", cores=2,
                           waiter="waiter-fleet-handbook")
        self.assertEqual(rc, 0, body)

    def test_without_the_knob_the_next_build_takes_the_freed_core(self) -> None:
        # Control for the test above: same state, knob off.
        self.assertEqual(self.agent_build("agent-build", cores=5)[0], 0)
        self.wait("waiter-fleet-handbook", "vm", cores=2, lane="fleet-handbook-ci")
        self.assertEqual(self.agent_build("agent-build-next", cores=1)[0], 0)

    def test_a_runner_too_big_for_the_non_gate_budget_blocks_no_build(self) -> None:
        # Draining builds could never let a 7-core vm runner in under a 6-core
        # non-gate budget, so it must not hold builds back.
        self.knob(True)
        self.assertEqual(self.agent_build("agent-build", cores=4)[0], 0)
        self.wait("waiter-big", "vm", cores=7, lane="big-ci")
        self.assertEqual(self.agent_build("agent-build-next", cores=1)[0], 0)

    def test_an_interactive_build_may_still_borrow_past_a_waiting_runner(self) -> None:
        # An interactive build borrows idle gate cores a non-gate runner could
        # never use, so it yields only to a runner that fits now (it does not
        # here: 5 + 2 > 6), never to the drain rule.
        self.knob(True)
        self.assertEqual(self.agent_build("agent-build", cores=5)[0], 0)
        self.wait("waiter-fleet-handbook", "vm", cores=2, lane="fleet-handbook-ci")
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "acquire", "--id", "interactive-build",
             "--cores", "3", "--priority", "build", "--kind", "shipyard-local",
             "--class", "interactive", "--pid", str(os.getpid()),
             "--dynamic-lending", "on", "--gate-prompt-reserve-cores", "0",
             # Pin the host: the interactive share is clamped to the host core count, so a
             # small CI runner would otherwise shrink it below this build.
             "--host-cores", "64",
             "--store-dir", str(self.store), "--capacity", str(CAPACITY),
             "--reserved-gate-cores", str(RESERVED), "--capacity-mem-mb", "0",
             "--agent-floor-cores", "0", "--json"],
            text=True, capture_output=True, check=False, env=self.env,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["capacity"]["non_gate_used_cores"], 8)

    def test_a_build_yielding_to_a_runner_takes_a_floor_lease_when_allowed(self) -> None:
        # The build fits the non-gate budget but would leave the runner no
        # room, so it yields; with --allow-floor it runs on a floor lease.
        self.knob(True)
        self.assertEqual(self.agent_build("agent-build", cores=3)[0], 0)
        self.wait("waiter-fleet-handbook", "vm", cores=2, lane="fleet-handbook-ci")
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "acquire", "--id", "agent-build-floor",
             "--cores", "2", "--priority", "build", "--kind", "pulp-governed-build",
             "--pid", str(os.getpid()), "--allow-floor",
             "--store-dir", str(self.store), "--capacity", str(CAPACITY),
             "--reserved-gate-cores", str(RESERVED), "--capacity-mem-mb", "0",
             "--agent-floor-cores", "2", "--agent-floor-pool-cores", "2", "--json"],
            text=True, capture_output=True, check=False, env=self.env,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        records = json.loads((self.store / "leases.json").read_text())
        floor = next(r for r in records if r["id"] == "agent-build-floor")
        self.assertIs(floor.get("floor"), True)
        # The runner still fits: the floor lease is charged to nobody.
        rc, body = self.vm("vm-fleet-handbook", "vm", cores=2,
                           waiter="waiter-fleet-handbook")
        self.assertEqual(rc, 0, body)

    def test_today_the_first_acquire_wins_whatever_its_priority(self) -> None:
        """Knob off (the default): the race observed on m5 reproduces."""
        self.assertEqual(self.agent_build()[0], 0)
        rc, body = self.wait("waiter-slot2", "120", lane="m5-pulp-gate-slot2")
        self.assertEqual(rc, 0)
        self.assertFalse(body["registered"])
        self.assertEqual(self.vm("vm-forge", "gate")[0], 0)  # forge clones first
        rc, body = self.vm("vm-slot2", "120", waiter="waiter-slot2")
        self.assertEqual(rc, 75)
        self.assertEqual(body["reason"], "capacity_exceeded")
        self.assertTrue(body["exceeded_axis"]["cores"])
        self.assertFalse((self.store / "waiters.json").exists())

    def test_with_the_knob_the_higher_priority_waiter_wins(self) -> None:
        self.knob(True)
        self.assertEqual(self.agent_build()[0], 0)
        rc, body = self.wait("waiter-slot2", "120", lane="m5-pulp-gate-slot2")
        self.assertEqual(rc, 0)
        self.assertTrue(body["registered"])
        rc, body = self.vm("vm-forge", "gate", waiter="waiter-forge")
        self.assertEqual(rc, 75)
        self.assertEqual(body["reason"], "deferred_to_waiter")
        self.assertEqual(body["waiter"]["lane"], "m5-pulp-gate-slot2")
        self.assertEqual(body["waiter"]["priority"], 120)
        self.assertEqual(body["exceeded_axis"], {"cores": False, "memory": False, "disk": False})
        rc, body = self.vm("vm-slot2", "120", waiter="waiter-slot2")
        self.assertEqual(rc, 0, body)
        self.assertEqual(self.waiter_rows(), [])  # the grant withdrew it
        rc, body = self.vm("vm-forge", "gate")
        self.assertEqual((rc, body["reason"]), (75, "capacity_exceeded"))

    def test_merge_group_waiter_outranks_a_pr_head_acquire(self) -> None:
        self.knob(True)
        self.agent_build()
        self.wait("waiter-slot1", "110")
        rc, body = self.vm("vm-slot2", "100")
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"))
        self.assertEqual(body["waiter"]["priority"], 110)
        self.assertEqual(self.vm("vm-slot1", "110", waiter="waiter-slot1")[0], 0)

    def test_a_tie_stays_first_come(self) -> None:
        self.knob(True)
        self.agent_build()
        self.wait("waiter-slot2", "100")  # a PR-head waiter
        rc, body = self.vm("vm-forge", "gate")  # forge's gate class is also 100
        self.assertEqual(rc, 0, body)
        rc, body = self.vm("vm-slot2", "100", waiter="waiter-slot2")
        self.assertEqual((rc, body["reason"]), (75, "capacity_exceeded"))

    def test_a_denied_waiter_is_refreshed_and_keeps_its_place(self) -> None:
        self.knob(True)
        self.agent_build()
        self.assertEqual(self.vm("vm-big", "gate", cores=8)[0], 0)  # host now full
        self.wait("waiter-slot2", "120")
        rows = self.waiter_rows()
        old_seen = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=30)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows[0].update(seen_at=old_seen, waiting_since="2020-01-01T00:00:00Z")
        (self.store / "waiters.json").write_text(json.dumps(rows))
        rc, body = self.vm("vm-slot2", "120", waiter="waiter-slot2")
        self.assertEqual((rc, body["reason"]), (75, "capacity_exceeded"))
        row = self.waiter_rows()[0]
        self.assertNotEqual(row["seen_at"], old_seen)
        self.assertEqual(row["waiting_since"], "2020-01-01T00:00:00Z")
        self.wait("waiter-slot2", "120")  # an explicit refresh keeps it too
        self.assertEqual(self.waiter_rows()[0]["waiting_since"], "2020-01-01T00:00:00Z")


class ReleasePrGateRankTests(WaiterTestCase):
    """The release PR gate outranks forge and ordinary gate work, and yields to
    a tagged release. Priorities come from the shipped path: the shell helper
    applied to the labels the rendered m5 profile registers, and forge's lease
    priority from its rendered plist."""

    ROOT = Path(__file__).resolve().parents[1]
    HELPER = ROOT / "providers" / "common" / "vm-lease.lib.sh"

    def setUp(self) -> None:
        super().setUp()
        import plistlib
        import macos_fleet_lanes as fleet

        rendered = fleet.rendered_plists(
            fleet.load(self.ROOT / "profiles" / "m5-macos-fleet.toml"))

        def env_of(suffix: str) -> dict:
            bodies = [b for name, b in rendered.items() if name.endswith(suffix)]
            self.assertEqual(len(bodies), 1, suffix)
            return plistlib.loads(bodies[0])["EnvironmentVariables"]

        forge = env_of(".m5.forge-gate.plist")["TARTCI_VM_LEASE_PRIORITY"]
        base = env_of(".m5.pulp-gate.slot2.plist")["TARTCI_RUNNER_LABELS"]
        classes = ("pulp-release-tagged", "pulp-release-pr-gate",
                   "pulp-build-merge-group", "pulp-build-pr-head")
        proc = subprocess.run(
            ["bash", "-c",
             'set -euo pipefail\nsource "$1"\nshift\n'
             'for l; do tartci_vm_lease_priority "$l"; echo; done\n',
             "priority", str(self.HELPER), *(f"{base},{c}" for c in classes)],
            text=True, capture_output=True, check=False,
            env={k: v for k, v in os.environ.items() if k != "TARTCI_VM_LEASE_PRIORITY"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.prio = dict(zip(("tagged", "pr_gate", "merge", "pr"), proc.stdout.split()))
        self.prio["forge"] = forge

    @testing_support.requires_tomllib
    def test_order_is_tagged_then_pr_gate_then_gate_work(self) -> None:
        num = {k: leases.parse_priority(v)[0] for k, v in self.prio.items()}
        self.assertGreater(num["tagged"], num["pr_gate"])
        for other in ("merge", "pr", "forge"):
            with self.subTest(other=other):
                self.assertGreater(num["pr_gate"], num[other])
                self.assertGreaterEqual(num[other], leases.PRIORITY_CLASSES["gate"])

    @testing_support.requires_tomllib
    def test_forge_acquire_defers_to_a_waiting_release_pr_gate(self) -> None:
        """The 2026-09-27 05:42Z race on m5: slot 2 claimed a release PR gate
        job and forge's clone took the one free 6-core slot first."""
        self.knob(True)
        self.agent_build()
        self.wait("waiter-slot2", self.prio["pr_gate"], lane="m5-pulp-gate-slot2")
        for lane in ("forge", "merge", "pr"):
            with self.subTest(lane=lane):
                rc, body = self.vm(f"vm-{lane}", self.prio[lane])
                self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"))
                self.assertEqual(body["waiter"]["lane"], "m5-pulp-gate-slot2")
        rc, body = self.vm("vm-slot2", self.prio["pr_gate"], waiter="waiter-slot2")
        self.assertEqual(rc, 0, body)

    @testing_support.requires_tomllib
    def test_release_pr_gate_defers_to_a_waiting_tagged_release(self) -> None:
        self.knob(True)
        self.agent_build()
        self.wait("waiter-release", self.prio["tagged"])
        rc, body = self.vm("vm-slot2", self.prio["pr_gate"])
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"))
        self.assertEqual(self.vm("vm-release", self.prio["tagged"], waiter="waiter-release")[0], 0)

    @testing_support.requires_tomllib
    def test_knob_off_forge_still_wins_first_come(self) -> None:
        self.agent_build()
        self.wait("waiter-slot2", self.prio["pr_gate"])
        self.assertEqual(self.vm("vm-forge", self.prio["forge"])[0], 0)
        rc, body = self.vm("vm-slot2", self.prio["pr_gate"], waiter="waiter-slot2")
        self.assertEqual((rc, body["reason"]), (75, "capacity_exceeded"))


class ExpiryTests(WaiterTestCase):
    def test_a_stale_waiter_does_not_block(self) -> None:
        self.knob(True)
        self.agent_build()
        self.wait("waiter-slot2", "120")
        rows = self.waiter_rows()
        rows[0]["seen_at"] = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=91)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        (self.store / "waiters.json").write_text(json.dumps(rows))
        rc, body = self.vm("vm-forge", "gate")
        self.assertEqual(rc, 0, body)
        self.assertEqual(self.waiter_rows(), [])  # pruned under the lock

    def test_a_waiter_whose_owner_died_does_not_block(self) -> None:
        self.knob(True)
        self.agent_build()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            rc, _ = self.wait("waiter-slot2", "120", pid=child.pid)
            self.assertEqual(rc, 0)
            self.assertEqual(self.vm("vm-probe", "gate")[1]["reason"], "deferred_to_waiter")
        finally:
            child.kill()
            child.wait()
        rc, body = self.vm("vm-forge", "gate")
        self.assertEqual(rc, 0, body)

    def test_a_dead_owner_cannot_register(self) -> None:
        self.knob(True)
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        rc, body = self.wait("waiter-ghost", "120", pid=child.pid)
        self.assertEqual((rc, body["reason"]), (64, "waiter_owner_not_alive"))


class WorkConservingTests(WaiterTestCase):
    def test_a_higher_waiter_that_cannot_fit_does_not_block_one_that_does(self) -> None:
        self.knob(True)
        self.agent_build()
        self.wait("waiter-release", "120", cores=12)  # 8 free: it cannot boot anyway
        rc, body = self.vm("vm-forge", "gate")
        self.assertEqual(rc, 0, body)

    def test_a_grant_that_leaves_room_for_the_waiter_is_not_deferred(self) -> None:
        self.knob(True)
        # No agent build: 14 free, two 6-core VMs fit together.
        self.wait("waiter-slot2", "120")
        rc, body = self.vm("vm-forge", "gate")
        self.assertEqual(rc, 0, body)
        self.assertEqual(self.vm("vm-slot2", "120", waiter="waiter-slot2")[0], 0)

    def test_a_parked_vm_upgrade_is_ranked_like_an_acquire(self) -> None:
        self.knob(True)
        self.agent_build()
        self.assertEqual(self.vm("vm-warm", "gate", memory_only=True)[0], 0)
        self.wait("waiter-slot2", "120")
        rc, body = self.cli("resize", "--id", "vm-warm", "--cores", "6", "--mem-mb", "4096",
                            "--priority", "gate")
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"))
        status = self.cli("status")[1]
        warm = next(r for r in status["leases"] if r["id"] == "vm-warm")
        self.assertEqual(warm["lease_size_cores"], 0)  # denial left it parked


class AgentBuildTests(WaiterTestCase):
    def test_the_agent_builds_non_gate_share_is_unchanged(self) -> None:
        outcomes = {}
        for on in (False, True):
            with self.subTest(knob=on):
                self.tearDown()
                self.setUp()
                self.knob(on)
                # A top-priority VM waiter that would fit only in cores the
                # agent build is about to take, if the budgets were shared.
                self.wait("waiter-slot2", "120", cores=14)
                self.wait("waiter-slot1", "110", cores=6)
                rc, body = self.agent_build(cores=6)
                self.assertEqual(rc, 0, body)
                rc2, body2 = self.agent_build("agent-build-2", cores=1)
                outcomes[on] = (rc, body["capacity"], rc2, body2.get("reason"))
        self.assertEqual(outcomes[False], outcomes[True])
        self.assertEqual(outcomes[True][1]["non_gate_used_cores"], 6)
        self.assertEqual(outcomes[True][2:], (75, "capacity_exceeded"))

    def test_a_build_cannot_register_as_a_waiter(self) -> None:
        self.knob(True)
        rc, body = self.wait("waiter-agent", "40", kind="pulp-governed-build")
        self.assertEqual((rc, body["reason"]), (64, "waiter_requires_vm_kind"))

    def test_numeric_priorities_classify_like_their_named_class(self) -> None:
        # A numeric --priority is stored as its own text ("40", "60"); the
        # ranking and the status digest must still see a build and a VM runner.
        for build_priority, vm_priority in (("build", "vm"), ("40", "vm"), ("build", "60"),
                                            ("40", "60"), ("50", "70")):
            with self.subTest(build=build_priority, vm=vm_priority):
                self.setUp()
                self.knob(True)
                self.assertEqual(self.agent_build("agent-build", cores=4,
                                                  priority=build_priority)[0], 0)
                self.assertEqual(self.wait("waiter-fh", vm_priority, cores=2, lane="fh-ci")[0], 0)
                rc, body = self.agent_build("agent-build-next", cores=2, priority=build_priority)
                self.assertEqual((rc, body.get("reason")), (75, "deferred_to_waiter"))
                self.assertEqual(body["waiter"]["lane"], "fh-ci")
                self.tearDown()

    def test_a_numeric_build_does_not_defer_to_a_lower_priority_waiter(self) -> None:
        # Control: ranking is unchanged for a waiter that does not outrank the build.
        self.knob(True)
        self.assertEqual(self.agent_build("agent-build", cores=4, priority="40")[0], 0)
        self.assertEqual(self.wait("waiter-low", "30", cores=2, lane="low-ci")[0], 0)
        self.assertEqual(self.agent_build("agent-build-next", cores=2, priority="40")[0], 0)

    def test_status_counts_numeric_priority_builds_and_waiters(self) -> None:
        self.knob(True)
        self.assertEqual(self.agent_build(cores=6, priority="40")[0], 0)
        self.assertEqual(self.wait("waiter-fh", "60", cores=2, lane="fh-ci")[0], 0)
        rows = self.waiter_rows()
        now = dt.datetime.now(dt.timezone.utc)
        rows[0]["waiting_since"] = (now - dt.timedelta(minutes=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows[0]["seen_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        (self.store / "waiters.json").write_text(json.dumps(rows))
        rc, body = self.cli("status")
        self.assertEqual(rc, 0, body)
        wait = body["ci_runner_waits"][0]
        self.assertEqual(wait["lane"], "fh-ci")
        self.assertTrue(wait["blocked_by_builds"])

    def test_normalize_priority_class(self) -> None:
        import leases
        for text, number, want in (("build", 40, "build"), ("40", 40, "build"),
                                   ("59", 59, "build"), ("60", 60, "vm"), ("85", 85, "runner"),
                                   ("100", 100, "gate"), ("5", 5, "background"),
                                   ("", 60, "vm"), ("junk", None, "junk")):
            self.assertEqual(leases.normalize_priority_class(text, number), want, (text, number))

    def test_status_reports_a_long_ci_runner_wait_held_by_builds(self) -> None:
        self.knob(True)
        self.assertEqual(self.agent_build(cores=6)[0], 0)
        self.assertEqual(self.wait("waiter-fleet-handbook", "vm", cores=2,
                                   lane="fleet-handbook-ci")[0], 0)
        rows = self.waiter_rows()
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=45)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        rows[0]["waiting_since"] = old
        rows[0]["seen_at"] = dt.datetime.now(dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        (self.store / "waiters.json").write_text(json.dumps(rows))
        rc, body = self.cli("status")
        self.assertEqual(rc, 0, body)
        wait = body["ci_runner_waits"][0]
        self.assertEqual(wait["lane"], "fleet-handbook-ci")
        self.assertTrue(wait["blocked_by_builds"])
        self.assertIn("non_gate cap held by builds", wait["message"])

    def test_floor_build_leases_do_not_count_as_holding_the_cap(self) -> None:
        self.knob(True)
        self.assertEqual(self.agent_build(cores=6)[0], 0)
        records = json.loads((self.store / "leases.json").read_text())
        for record in records:
            record["floor"] = True  # floor leases are charged to nobody
        (self.store / "leases.json").write_text(json.dumps(records))
        self.assertEqual(self.wait("waiter-fleet-handbook", "vm", cores=2,
                                   lane="fleet-handbook-ci")[0], 0)
        rows = self.waiter_rows()
        rows[0]["waiting_since"] = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=45)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows[0]["seen_at"] = dt.datetime.now(dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        (self.store / "waiters.json").write_text(json.dumps(rows))
        rc, body = self.cli("status")
        self.assertEqual(rc, 0, body)
        wait = body["ci_runner_waits"][0]
        self.assertFalse(wait["blocked_by_builds"])


class KnobOffTests(WaiterTestCase):
    def test_knob_off_ignores_and_never_touches_the_waiter_file(self) -> None:
        self.knob(True)
        self.agent_build()
        self.wait("waiter-slot2", "120")
        before = (self.store / "waiters.json").read_bytes()
        self.knob(False)
        rc, body = self.vm("vm-forge", "gate", waiter="waiter-forge")
        self.assertEqual(rc, 0, body)
        rc, body = self.vm("vm-slot2", "120", waiter="waiter-slot2")
        self.assertEqual((rc, body["reason"]), (75, "capacity_exceeded"))
        self.assertEqual((self.store / "waiters.json").read_bytes(), before)
        self.assertNotIn("waiters", self.cli("status")[1])

    def test_knob_off_admission_is_byte_for_byte_todays(self) -> None:
        def run(with_waiter_file: bool) -> list:
            self.tearDown()
            self.setUp()
            if with_waiter_file:
                self.store.mkdir(parents=True)
                (self.store / "waiters.json").write_text(json.dumps([{
                    "id": "w", "command_kind": VM_KIND, "priority": 999,
                    "lease_size_cores": 6, "lease_size_mem_mb": 0,
                    "pid": os.getpid(), "process_start_time": leases.pid_start(os.getpid()),
                    "host_boot_time": leases.host_boot_time(),
                    "seen_at": "2999-01-01T00:00:00Z"}]))
            seq = [self.agent_build(), self.vm("vm-forge", "gate", waiter="x"),
                   self.vm("vm-slot2", "120", waiter="w")]
            return [(rc, body.get("reason"), body.get("capacity")) for rc, body in seq]
        self.assertEqual(run(False), run(True))


class ProfileKnobTests(unittest.TestCase):
    def test_leases_table_and_environment(self) -> None:
        import host_profile
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "p.toml"
            env = {k: v for k, v in os.environ.items()
                   if k not in ("TARTCI_RANK_VM_WAITERS", "TARTCI_VM_WAITER_FRESH_SECS")}
            saved = dict(os.environ)
            try:
                os.environ.clear()
                os.environ.update(env)
                path.write_text("schema = 1\n")
                self.assertFalse(host_profile.lease_policy_settings(str(path))["rank_vm_waiters"])
                path.write_text("schema = 1\n[leases]\nrank_vm_waiters = true\n"
                                "waiter_fresh_secs = 120\n")
                got = host_profile.lease_policy_settings(str(path))
                self.assertTrue(got["rank_vm_waiters"])
                self.assertEqual(got["vm_waiter_fresh_secs"], 120)
                os.environ["TARTCI_RANK_VM_WAITERS"] = "0"
                self.assertFalse(host_profile.lease_policy_settings(str(path))["rank_vm_waiters"])
            finally:
                os.environ.clear()
                os.environ.update(saved)

    def test_vm_slot_lending_table_and_environment(self) -> None:
        import host_profile
        import leases
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "p.toml"
            saved = dict(os.environ)
            try:
                os.environ.pop("TARTCI_VM_SLOT_LENDING", None)
                path.write_text("schema = 1\n[leases]\nrank_vm_waiters = true\n")
                self.assertFalse(host_profile.lease_policy_settings(str(path))["vm_slot_lending"])
                path.write_text("schema = 1\n[leases]\nvm_slot_lending = true\n")
                self.assertTrue(host_profile.lease_policy_settings(str(path))["vm_slot_lending"])
                os.environ["TARTCI_VM_SLOT_LENDING"] = "0"
                self.assertFalse(host_profile.lease_policy_settings(str(path))["vm_slot_lending"])
                # The lease store takes the knob from the profile it builds.
                os.environ["TARTCI_VM_SLOT_LENDING"] = "1"
                args = leases.parse_args(["status", "--capacity", "14",
                                          "--reserved-gate-cores", "8"])
                with mock.patch.object(host_profile, "fleet_profile_path", return_value=path):
                    cfg = leases.capacity_config(args)
                self.assertEqual(cfg["vm_slot_lending"], 1)
                self.assertEqual(cfg["macos_vm_cap"], 2)
                args = leases.parse_args(["status", "--vm-slot-lending", "off"])
                with mock.patch.object(host_profile, "fleet_profile_path", return_value=path):
                    self.assertEqual(leases.capacity_config(args)["vm_slot_lending"], 0)
            finally:
                os.environ.clear()
                os.environ.update(saved)


if __name__ == "__main__":
    unittest.main()
