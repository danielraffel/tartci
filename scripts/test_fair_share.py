#!/usr/bin/env python3
"""Fair share between repositories for the next VM (scripts/fair_share.py).

The shape is m5's on 2026-11-10: a 14-core lease universe whose non-gate
budget is 6 cores, a 2-core agent build in that budget, and Pulp gate VMs
(priority 110) refilling every VM the host frees, while a Vellum lane
(priority "vm", 60) with a 6-core lease waits behind them for hours.
"""

from __future__ import annotations

import testing_support  # noqa: E402,F401
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import fair_share

LEASES = Path(__file__).with_name("leases.py")
LEASE_FIT = Path(__file__).with_name("lease_fit.py")
ROOT = Path(__file__).resolve().parents[1]
VM_LEASE_LIB = ROOT / "providers/common/vm-lease.lib.sh"
LEASE_FIT_LIB = ROOT / "providers/tart-macos/lease-fit.lib.sh"
RUNNER = ROOT / "providers/tart-macos/runner.sh"


def runner_function(name: str) -> str:
    import re
    text = RUNNER.read_text()
    match = re.search(rf"^{name}\(\)\{{\n.*?^\}}$", text, re.MULTILINE | re.DOTALL)
    assert match, f"missing {name} in runner.sh"
    return match.group(0)

CAPACITY = 14
RESERVED = 8  # non-gate budget = 6
VM_KIND = "tart-macos-vm"
PULP = "Generous-Corp/pulp"
VELLUM = "Generous-Corp/vellum"
AFTER = 1800


class FairShareCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = root / "leases"
        self.profile = root / "fleet.toml"
        self.disk = root / "vms"
        self.disk.mkdir()
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("TARTCI_RANK_VM_WAITERS", "TARTCI_VM_WAITER_FRESH_SECS",
                                 "TARTCI_FAIR_SHARE_AFTER_SECS",
                                 "TARTCI_FAIR_SHARE_CLAIM_SECS"))
        }
        self.env["TARTCI_FLEET_PROFILE"] = str(self.profile)
        self.knobs()
        self.now = int(time.time())

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def knobs(self, *, fair: int = 0, rank: bool = False, claim: int | None = None) -> None:
        self.profile.write_text(
            'schema = 1\n[host]\nid = "test"\n[leases]\n'
            f'rank_vm_waiters = {"true" if rank else "false"}\n'
            f"fair_share_after_secs = {fair}\n"
            + (f"fair_share_claim_secs = {claim}\n" if claim is not None else ""),
            encoding="utf-8",
        )

    def common(self) -> list[str]:
        return ["--store-dir", str(self.store), "--capacity", str(CAPACITY),
                "--reserved-gate-cores", str(RESERVED), "--capacity-mem-mb", "0",
                "--agent-floor-cores", "0"]

    def run_json(self, script: Path, *args: str) -> tuple[int, dict]:
        proc = subprocess.run([sys.executable, str(script), *args, "--json"],
                              text=True, capture_output=True, check=False, env=self.env)
        try:
            return proc.returncode, json.loads(proc.stdout)
        except ValueError:
            self.fail(f"{args}: rc={proc.returncode} out={proc.stdout} err={proc.stderr}")

    def leases(self, *args: str) -> tuple[int, dict]:
        return self.run_json(LEASES, *args, *self.common())

    def agent_build(self, cores: int = 2) -> None:
        rc, body = self.leases("acquire", "--id", "agent-build", "--cores", str(cores),
                               "--priority", "40", "--kind", "pulp-governed-build",
                               "--pid", str(os.getpid()))
        self.assertEqual(rc, 0, body)

    def vm(self, lease_id: str, priority: str, repo: str, *, since: int = 0,
           waiter: str = "", slot_cap: int = 0, cores: int = 6) -> tuple[int, dict]:
        args = ["acquire", "--id", lease_id, "--cores", str(cores), "--priority", priority,
                "--kind", VM_KIND, "--pid", str(os.getpid()), "--disk-path", str(self.disk),
                "--repo", repo, "--demand-since", str(since)]
        if waiter:
            args += ["--waiter-id", waiter]
        if slot_cap:
            args += ["--vm-slot-cap", str(slot_cap)]
        return self.leases(*args)

    def wait(self, waiter: str, priority: str, repo: str, since: int,
             cores: int = 6) -> tuple[int, dict]:
        return self.leases("wait", "--id", waiter, "--cores", str(cores),
                           "--priority", priority, "--kind", VM_KIND,
                           "--lane", waiter, "--pid", str(os.getpid()),
                           "--repo", repo, "--demand-since", str(since))

    def release(self, lease_id: str) -> None:
        rc, body = self.leases("release", "--id", lease_id)
        self.assertEqual(rc, 0, body)

    def fit(self, priority: str, repo: str, since: int = 0, slot_cap: int = 0,
            cores: int = 6) -> tuple[int, dict]:
        args = ["--cores", str(cores), "--priority", priority, "--repo", repo,
                "--demand-since", str(since), *self.common()]
        if slot_cap:
            args += ["--vm-slot-cap", str(slot_cap)]
        return self.run_json(LEASE_FIT, *args)

    def contended_host(self) -> None:
        """An agent build in the non-gate budget and two Pulp VMs; one ends."""
        self.agent_build()
        self.assertEqual(self.vm("vm-pulp-a", "110", PULP)[0], 0)
        self.assertEqual(self.vm("vm-pulp-b", "110", PULP)[0], 0)
        self.release("vm-pulp-a")


class TwoReposContendTests(FairShareCase):
    def test_without_fair_share_pulp_takes_every_freed_vm(self) -> None:
        """The starvation, reproduced: off, a starved Vellum lane never fits."""
        self.contended_host()
        starved = self.now - 4 * 3600
        self.assertEqual(self.wait("waiter-vellum", "vm", VELLUM, starved)[0], 0)
        rc, body = self.vm("vm-vellum", "vm", VELLUM, since=starved, waiter="waiter-vellum")
        self.assertEqual((rc, body["reason"]), (75, "capacity_exceeded"))
        rc, body = self.vm("vm-pulp-c", "110", PULP)
        self.assertEqual(rc, 0, body)

    def test_a_starved_lane_of_another_repo_gets_the_next_vm(self) -> None:
        self.knobs(fair=AFTER)
        self.contended_host()
        starved = self.now - 4 * 3600
        rc, body = self.wait("waiter-vellum", "vm", VELLUM, starved)
        self.assertTrue(body["registered"], body)
        # Pulp's next acquire yields the freed cores to the starved Vellum lane.
        rc, body = self.vm("vm-pulp-c", "110", PULP)
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"), body)
        self.assertEqual(body["waiter"]["repo"], VELLUM)
        # Vellum is admitted at gate priority, against the host budget.
        rc, body = self.vm("vm-vellum", "vm", VELLUM, since=starved, waiter="waiter-vellum")
        self.assertEqual(rc, 0, body)
        self.assertEqual(body["lease"]["priority"], 100)
        self.assertEqual(body["lease"]["fair_share_promoted_from"], 60)
        self.assertEqual(body["lease"]["repo"], VELLUM)
        # The grant withdrew Vellum's waiter: Pulp is no longer held back.
        self.release("vm-vellum")
        self.assertEqual(self.vm("vm-pulp-c", "110", PULP)[0], 0)

    def test_a_lane_not_yet_starved_changes_nothing(self) -> None:
        self.knobs(fair=AFTER)
        self.contended_host()
        recent = self.now - 60
        self.assertEqual(self.wait("waiter-vellum", "vm", VELLUM, recent)[0], 0)
        rc, body = self.vm("vm-vellum", "vm", VELLUM, since=recent, waiter="waiter-vellum")
        self.assertEqual((rc, body["reason"]), (75, "capacity_exceeded"))
        self.assertEqual(self.vm("vm-pulp-c", "110", PULP)[0], 0)

    def test_the_last_free_vm_slot_is_kept_for_a_starved_lane(self) -> None:
        """m5s: the VM slot cap binds before cores do."""
        self.knobs(fair=AFTER)
        self.assertEqual(self.vm("vm-pulp-a", "110", PULP, cores=4)[0], 0)
        starved = self.now - 4 * 3600
        self.assertEqual(self.wait("waiter-vellum", "vm", VELLUM, starved, cores=4)[0], 0)
        rc, body = self.vm("vm-pulp-b", "110", PULP, slot_cap=2, cores=4)
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"), body)
        rc, body = self.vm("vm-vellum", "vm", VELLUM, since=starved, waiter="waiter-vellum",
                           slot_cap=2, cores=4)
        self.assertEqual(rc, 0, body)

    def test_the_longest_starved_repo_goes_first(self) -> None:
        cfg = {"fair_share_after_secs": AFTER, "gate_priority": 100}
        waiters = [
            {"id": "w-forge", "command_kind": VM_KIND, "repo": "Generous-Corp/forge",
             "demand_since": self.now - 3 * 3600},
            {"id": "w-vellum", "command_kind": VM_KIND, "repo": VELLUM,
             "demand_since": self.now - 5 * 3600},
        ]
        rivals = fair_share.starved_rivals(cfg, waiters, repo=PULP, since=0, now=self.now)
        self.assertEqual([w["id"] for w in rivals], ["w-vellum", "w-forge"])
        # A starved requester only yields to repos starved longer than itself.
        rivals = fair_share.starved_rivals(cfg, waiters, repo="Generous-Corp/forge",
                                           since=self.now - 3 * 3600, now=self.now)
        self.assertEqual([w["id"] for w in rivals], ["w-vellum"])


class ShareGuardTests(FairShareCase):
    """A lane admitted through fair share holds at most half the host's VM
    slots (at least 1) while another repository has demand, so starvation is
    not moved onto Pulp's required gate."""

    def test_an_old_backlog_gets_the_next_vm_after_a_grant(self) -> None:
        self.knobs(fair=AFTER)
        self.contended_host()
        old_job = self.now - 2 * 3600  # the clock counts the oldest queued job
        self.wait("waiter-vellum", "vm", VELLUM, old_job)
        rc, body = self.vm("vm-vellum-1", "vm", VELLUM, since=old_job,
                           waiter="waiter-vellum", slot_cap=2)
        self.assertEqual(rc, 0, body)
        self.release("vm-vellum-1")  # its job finished; the backlog is still old
        self.assertEqual(self.wait("waiter-vellum", "vm", VELLUM, old_job)[0], 0)
        rc, body = self.vm("vm-pulp-c", "110", PULP, slot_cap=2)
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"), body)
        rc, body = self.vm("vm-vellum-2", "vm", VELLUM, since=old_job,
                           waiter="waiter-vellum", slot_cap=2)
        self.assertEqual(rc, 0, body)
        self.assertEqual(body["lease"]["fair_share_promoted_from"], 60)

    def test_both_repos_backlogged_on_a_two_slot_host_each_hold_one(self) -> None:
        self.knobs(fair=AFTER)
        self.contended_host()
        starved = self.now - 4 * 3600
        self.wait("waiter-vellum", "vm", VELLUM, starved)
        rc, body = self.vm("vm-vellum-1", "vm", VELLUM, since=starved,
                           waiter="waiter-vellum", slot_cap=2)
        self.assertEqual(rc, 0, body)  # Vellum 1, Pulp 1
        # Vellum still has a starved backlog, but holds its share: Pulp's next
        # VM is not held back, and Vellum's next lease is not promoted.
        self.wait("waiter-vellum", "vm", VELLUM, starved)
        self.release("vm-pulp-b")
        rc, body = self.fit("110", PULP, slot_cap=2)
        self.assertEqual((rc, body["verdict"]), (0, "fits_now"), body)
        rc, body = self.vm("vm-pulp-c", "110", PULP, slot_cap=2)
        self.assertEqual(rc, 0, body)
        rc, body = self.vm("vm-vellum-2", "vm", VELLUM, since=starved,
                           waiter="waiter-vellum", slot_cap=2)
        self.assertEqual((rc, body["reason"], body["priority"]), (75, "capacity_exceeded", 60))
        # Control: without the slot cap (no share known) Pulp would be deferred.
        # Pulp's lane waits too, so Vellum's own acquire would be promoted.
        self.release("vm-pulp-c")
        self.wait("waiter-pulp", "110", PULP, self.now)
        rc, body = self.vm("vm-pulp-d", "110", PULP, waiter="waiter-pulp")
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"), body)

    def test_share_limit_is_half_the_slots_at_least_one(self) -> None:
        self.assertEqual([fair_share.share_limit(c) for c in (0, 1, 2, 3, 4)], [0, 1, 1, 1, 2])


class OneRepoOrSameRepoTests(FairShareCase):
    def test_a_lane_alone_on_the_host_is_admitted_exactly_as_before(self) -> None:
        """Only Vellum has demand: no promotion, the same answer as with it off."""
        results = []
        for fair in (0, AFTER):
            self.knobs(fair=fair)
            self.agent_build(cores=4)
            starved = self.now - 4 * 3600
            self.wait("waiter-vellum", "vm", VELLUM, starved)
            rc, body = self.vm("vm-vellum", "vm", VELLUM, since=starved, waiter="waiter-vellum")
            results.append((rc, body.get("reason"), body.get("priority")))
            self.leases("withdraw", "--id", "waiter-vellum")
            self.release("agent-build")
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0], (75, "capacity_exceeded", 60))

    def test_fair_share_never_reorders_one_repository(self) -> None:
        """A starved Pulp PR-head waiter does not hold back a Pulp merge group."""
        self.knobs(fair=AFTER)
        self.contended_host()
        starved = self.now - 4 * 3600
        self.assertEqual(self.wait("waiter-pulp-pr", "100", PULP, starved)[0], 0)
        rc, body = self.vm("vm-pulp-mg", "110", PULP)
        self.assertEqual(rc, 0, body)
        self.assertNotIn("fair_share_promoted_from", body["lease"])


class LeaseFitTests(FairShareCase):
    def test_a_lane_that_would_displace_a_starved_repo_yields_before_scanning(self) -> None:
        self.knobs(fair=AFTER)
        self.contended_host()
        self.wait("waiter-vellum", "vm", VELLUM, self.now - 4 * 3600)
        rc, body = self.fit("110", PULP)
        self.assertEqual((rc, body["verdict"]), (5, "yield"), body)
        self.assertEqual(body["yield_to"]["repo"], VELLUM)
        # Control: with the knob off the same lane fits now.
        self.knobs(fair=0)
        rc, body = self.fit("110", PULP)
        self.assertEqual((rc, body["verdict"]), (0, "fits_now"), body)

    def test_a_freed_vm_slot_is_not_reclaimed_ahead_of_a_starved_lane(self) -> None:
        """m5s: a Pulp lane that just tore its VM down loops back before
        Vellum's next poll. Cores fit both, so only the slot is contended; the
        starved waiter in the lease store makes lease_fit (which runs before
        the slot claim) answer `yield`, and acquire defers the same lease."""
        self.knobs(fair=AFTER)
        self.assertEqual(self.vm("vm-pulp-a", "110", PULP, cores=4)[0], 0)
        self.assertEqual(self.vm("vm-pulp-b", "110", PULP, cores=4)[0], 0)
        starved = self.now - 4 * 3600
        self.assertEqual(self.wait("waiter-vellum", "vm", VELLUM, starved, cores=4)[0], 0)
        self.release("vm-pulp-a")  # one slot frees; Pulp's lane loops back first
        rc, body = self.fit("110", PULP, slot_cap=2, cores=4)
        self.assertEqual((rc, body["verdict"]), (5, "yield"), body)
        rc, body = self.vm("vm-pulp-c", "110", PULP, slot_cap=2, cores=4)
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"), body)
        rc, body = self.fit("vm", VELLUM, since=starved, slot_cap=2, cores=4)
        self.assertEqual((rc, body["verdict"]), (0, "fits_now"), body)
        rc, body = self.vm("vm-vellum", "vm", VELLUM, since=starved, waiter="waiter-vellum",
                           slot_cap=2, cores=4)
        self.assertEqual(rc, 0, body)
        # Control: without the slot cap the cores alone would let Pulp reclaim it.
        self.release("vm-vellum")
        self.wait("waiter-vellum", "vm", VELLUM, starved, cores=4)
        rc, body = self.fit("110", PULP, cores=4)
        self.assertEqual((rc, body["verdict"]), (0, "fits_now"), body)

    def test_a_starved_lane_is_asked_about_at_gate_priority(self) -> None:
        self.knobs(fair=AFTER)
        self.contended_host()
        rc, body = self.fit("vm", VELLUM, since=self.now - 60)
        self.assertEqual((rc, body["verdict"]), (3, "not_now"), body)
        rc, body = self.fit("vm", VELLUM, since=self.now - 4 * 3600)
        self.assertEqual((rc, body["verdict"]), (0, "fits_now"), body)
        self.assertEqual(body["priority"], 100)


class ShellClockTests(unittest.TestCase):
    def bash(self, body: str, knob: str = "1800") -> subprocess.CompletedProcess:
        script = (
            "set -euo pipefail\n"
            f"TARTCI_ROOT={ROOT}\nREPO={VELLUM}\n"
            "note(){ echo \"NOTE $*\"; }\nevent(){ echo \"EVENT $*\"; }\n"
            "heartbeat(){ echo \"HEARTBEAT $*\"; }\n"
            f"source {VM_LEASE_LIB}\nsource {LEASE_FIT_LIB}\n"
            f"tartci_profile_value(){{ case \"$1\" in fair_share_after_secs) echo {knob};; *) echo False;; esac; }}\n"
            "tartci_fair_share_enabled || true\n" + body
        )
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    def test_clock_starts_on_demand_survives_blind_scans_and_resets(self) -> None:
        proc = self.bash(
            'tartci_fair_share_demand_seen 3 L; s1=$TARTCI_FAIR_DEMAND_SINCE; echo "s1=$s1"\n'
            'tartci_fair_share_demand_seen ERR L; [ "$TARTCI_FAIR_DEMAND_SINCE" = "$s1" ] && echo kept\n'
            'tartci_fair_share_starved && echo starved || echo fresh\n'
            'TARTCI_FAIR_DEMAND_SINCE=$(( $(date +%s) - 1800 )); tartci_fair_share_starved && echo starved\n'
            'tartci_fair_share_args | tr "\\n" " "; echo\n'
            'tartci_fair_share_demand_seen 0 L; echo "reset=$TARTCI_FAIR_DEMAND_SINCE"\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        self.assertNotIn("s1=0", out)
        self.assertIn("kept", out)
        self.assertIn("fresh", out)
        self.assertIn("starved", out)
        self.assertIn(f"--repo {VELLUM} --demand-since ", out)
        self.assertIn("reset=0", out)

    def test_an_empty_queue_withdraws_the_waiter(self) -> None:
        proc = self.bash(
            'tartci_vm_lease_waiter_withdraw(){ echo "WITHDRAW $TARTCI_VM_WAITER_ID"; }\n'
            'TARTCI_VM_WAITER_ID=waiter-lane\n'
            'tartci_fair_share_demand_seen 2 L; echo step1\n'
            'tartci_fair_share_demand_seen 0 L; echo "since=$TARTCI_FAIR_DEMAND_SINCE"\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        before, _, after = proc.stdout.partition("step1")
        self.assertNotIn("WITHDRAW", before)
        self.assertIn("WITHDRAW waiter-lane", after)
        self.assertIn("since=0", after)

    def test_a_held_waiter_carries_the_current_clock(self) -> None:
        """m3, 2026-12-16: a held waiter replayed the demand_since it was
        registered with, so the store ranked it starved after its lane's
        clock had reset and the lane was held to the non-gate budget."""
        proc = self.bash(
            'tartci_vm_lease_waiters_enabled(){ return 0; }\n'
            'LOG=$(mktemp); python3(){ printf "ARGS %s\\n" "$*" >> "$LOG"; }\n'
            'TARTCI_VM_WAITER_ID=waiter-lane; TARTCI_VM_WAITER_SINCE=$(date +%s)\n'
            '_tartci_vm_waiter_args=(--id waiter-lane --cores 6 --repo R --demand-since 1000)\n'
            'TARTCI_FAIR_DEMAND_SINCE=0\n'
            'tartci_vm_lease_waiter_hold\n'
            'TARTCI_FAIR_DEMAND_SINCE=4242\n'
            'tartci_vm_lease_waiter_hold\n'
            'cat "$LOG"; rm -f "$LOG"\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [l for l in proc.stdout.splitlines() if l.startswith("ARGS")]
        self.assertEqual(len(lines), 2, proc.stdout)
        self.assertIn("--demand-since 0", lines[0])
        self.assertNotIn("--demand-since 1000", lines[0])
        self.assertIn("--demand-since 4242", lines[1])

    def detail(self, oldest: str, *, written: str = "") -> Path:
        import datetime as dt
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        now = written or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        path = tmp / "lane.slot-demand.lane.json"
        path.write_text(json.dumps({
            "schema": 1, "written_at": now, "witness_only": False,
            "classes": {"merge_group": {"count": 1, "oldest_created_at": oldest},
                        "pull_request": {"count": 0, "oldest_created_at": None}}}))
        return path

    def test_an_old_queued_job_keeps_the_lane_starved_across_a_grant(self) -> None:
        """m5studio, 2026-11-11: the clock reset on every grant, so a lane
        whose merge-group job had waited an hour waited another 30 minutes."""
        import datetime as dt
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        path = self.detail(old)
        proc = self.bash(
            "TARTCI_FAIR_DEMAND_SINCE=0  # just granted a VM\n"
            f"tartci_fair_share_demand_seen 1 L {path}\n"
            "tartci_fair_share_starved && echo STARVED || echo FRESH\n"
            "TARTCI_FAIR_DEMAND_SINCE=0\n"
            "tartci_fair_share_demand_seen 1 L\n"
            "tartci_fair_share_starved && echo CONTROL_STARVED || echo CONTROL_FRESH\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("STARVED", proc.stdout.split()[0])
        self.assertIn("CONTROL_FRESH", proc.stdout)

    def test_a_stale_or_young_detail_file_does_not_starve_a_lane(self) -> None:
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        stale = self.detail((now - dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            written=(now - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        young = self.detail((now - dt.timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        missing = Path(tempfile.mkdtemp()) / "absent.slot-demand.lane.json"
        for path in (stale, young, missing):
            proc = self.bash(
                f"TARTCI_FAIR_DEMAND_SINCE=0; tartci_fair_share_demand_seen 1 L {path}\n"
                "tartci_fair_share_starved && echo STARVED || echo FRESH\n")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("FRESH", proc.stdout, path)

    def test_oldest_queued_epoch_ignores_empty_classes(self) -> None:
        self.assertEqual(fair_share.oldest_queued_epoch(None), 0)
        detail = {"classes": {
            "merge_group": {"count": 0, "oldest_created_at": "2026-11-11T10:00:00Z"},
            "pull_request": {"count": 2, "oldest_created_at": "2026-11-11T11:00:00Z"}}}
        self.assertEqual(fair_share.oldest_queued_epoch(detail), 1794394800)

    def test_knob_off_passes_nothing_and_never_starves(self) -> None:
        proc = self.bash(
            'tartci_fair_share_demand_seen 3 L; echo "since=$TARTCI_FAIR_DEMAND_SINCE"\n'
            'echo "args=[$(tartci_fair_share_args)]"\n', knob="0")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("since=0", proc.stdout)
        self.assertIn("args=[]", proc.stdout)

    def test_a_lane_held_by_the_lease_budget_starts_its_clock_with_one_scan(self) -> None:
        """Without the probe a lease-held lane never scans, so never starves."""
        body = (
            "FAIR_SHARE_PROBE_AT=0; SCANS=0\n"
            "tartci_heartbeat_keepalive_start(){ :; }\ntartci_heartbeat_keepalive_stop(){ :; }\n"
            "select_work(){ echo '2|self-hosted,vellum|0'; }\n"
            + runner_function("next_selection") + "\n"
            + runner_function("fair_share_demand_probe") + "\n"
            "LEASE_FIT_LAST_VERDICT=not_now\n"
            "fair_share_demand_probe; echo \"since=$TARTCI_FAIR_DEMAND_SINCE\"\n"
            "first=$TARTCI_FAIR_DEMAND_SINCE; TARTCI_FAIR_DEMAND_SINCE=0\n"
            "fair_share_demand_probe; echo \"throttled=$TARTCI_FAIR_DEMAND_SINCE\"\n"
            "FAIR_SHARE_PROBE_AT=0; LEASE_FIT_LAST_VERDICT=fits_now\n"
            "fair_share_demand_probe; echo \"fits=$TARTCI_FAIR_DEMAND_SINCE\"\n"
        )
        proc = self.bash(body)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("since=0", proc.stdout)
        self.assertIn("EVENT fair_share_demand_probe queued=2", proc.stdout)
        self.assertIn("throttled=0", proc.stdout)
        self.assertIn("fits=0", proc.stdout)

    def test_lease_fit_yield_waits_without_scanning(self) -> None:
        proc = self.bash(
            'tartci_vm_leases_enabled(){ return 0; }\n'
            "tartci_lease_fit_probe(){ echo '{\"requested_cores\":6,\"yield_to\":{\"lane\":\"m5-vellum-gate\",\"repo\":\"Generous-Corp/vellum\"}}'; return 5; }\n"
            'tartci_lease_fit_gate && echo GO || echo WAIT\n')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("WAIT", proc.stdout)
        self.assertIn("EVENT fair_share_yield", proc.stdout)
        self.assertIn("yield_to=m5-vellum-gate repo=Generous-Corp/vellum", proc.stdout)
        self.assertIn("HEARTBEAT lease-wait", proc.stdout)


class LastSlotYieldTests(unittest.TestCase):
    """A starved lane stops yielding m5's last slot to another repository."""

    bash = ShellClockTests.bash

    def run_yield(self, *, yield_repo: str, starved: bool, knob: str = "1800") -> subprocess.CompletedProcess:
        since = "$(( $(date +%s) - 3600 ))" if starved else "$(( $(date +%s) - 60 ))"
        body = (
            f"YIELD_WORKFLOW='Build and Test'; YIELD_REPO={yield_repo}\n"
            "priority_demand(){ echo SCANNED >&2; echo 3; }\n"
            + runner_function("fair_share_lifts_yield") + "\n"
            + runner_function("yield_demand") + "\n"
            + "FAIR_SHARE_YIELD_LIFTED_SINCE=0\n"
            + runner_function("fair_share_note_yield_lifted") + "\n"
            f"TARTCI_FAIR_DEMAND_SINCE={since}\n"
            'p="$(yield_demand)"; fair_share_note_yield_lifted; echo "p=$p"\n'
            'p="$(yield_demand)"; fair_share_note_yield_lifted; echo "p=$p"\n'
        )
        return self.bash(body, knob=knob)

    def test_a_starved_lane_does_not_yield_to_another_repository(self) -> None:
        proc = self.run_yield(yield_repo=PULP, starved=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.count("p=0"), 2, proc.stdout)
        self.assertNotIn("SCANNED", proc.stderr)
        # Logged once per starved stretch, not once per poll.
        self.assertEqual(proc.stdout.count("EVENT fair_share_yield_lifted"), 1, proc.stdout)
        self.assertIn(f"yield_repo={PULP}", proc.stdout)

    def test_a_lane_not_yet_starved_still_yields(self) -> None:
        proc = self.run_yield(yield_repo=PULP, starved=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.count("p=3"), 2, proc.stdout)
        self.assertNotIn("fair_share_yield_lifted", proc.stdout)

    def test_knob_off_still_yields(self) -> None:
        proc = self.run_yield(yield_repo=PULP, starved=True, knob="0")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.count("p=3"), 2, proc.stdout)

    def test_a_yield_within_one_repository_is_never_lifted(self) -> None:
        # The bash harness runs as REPO=vellum; yielding to vellum itself is a
        # same-repository yield (as pulp-release yields to Pulp's gate).
        proc = self.run_yield(yield_repo=VELLUM, starved=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.count("p=3"), 2, proc.stdout)
        proc = self.run_yield(yield_repo='""', starved=True)
        self.assertEqual(proc.stdout.count("p=3"), 2, proc.stdout)

    def test_the_loop_and_the_post_claim_recheck_use_it(self) -> None:
        text = RUNNER.read_text()
        self.assertIn('p="$(yield_demand)"', text)
        self.assertIn('[ "$(YIELD_LAST_SLOT_ONLY=0 yield_demand)" -gt 0 ]', text)
        self.assertNotIn('p="$(priority_demand)"', text)
        self.assertNotIn("YIELD_LAST_SLOT_ONLY=0 priority_demand)", text)


class ShippedProfileTests(unittest.TestCase):
    """Every macOS fleet host has fair share enabled after rollout."""

    KEY = "fair_share_after_secs = 1800"

    def test_all_fleet_hosts_turn_it_on_and_the_readers_see_it(self) -> None:
        import host_profile
        seen = set()
        on = {"m1", "m3", "m5", "m5studio"}
        for path in sorted((ROOT / "profiles").glob("*.toml")):
            text = path.read_text()
            host = path.name.replace("-macos-fleet.toml", "")
            self.assertEqual("fair_share_after_secs" in text, host in on, path.name)
            if host not in on:
                continue
            seen.add(host)
            self.assertIn(self.KEY, text)
            with tempfile.TemporaryDirectory() as td:
                installed = Path(td) / "macos-fleet-profile.toml"
                installed.write_text(text)
                env = {k: v for k, v in os.environ.items()
                       if k != "TARTCI_FAIR_SHARE_AFTER_SECS"}
                env["TARTCI_FLEET_PROFILE"] = str(installed)
                with mock.patch.dict(os.environ, env, clear=True):
                    settings = host_profile.lease_policy_settings(str(installed))
                self.assertEqual(settings["fair_share_after_secs"], AFTER)
                self.assertTrue(fair_share.enabled(settings))
                # The shell lanes read the same key through tartci_profile_value.
                proc = subprocess.run(
                    ["bash", "-c",
                     f'TARTCI_ROOT="{ROOT}"; source "{VM_LEASE_LIB}"; '
                     'tartci_profile_value fair_share_after_secs'],
                    capture_output=True, text=True, env=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip().splitlines()[-1], str(AFTER))
                # The hosts' stock /usr/bin/python3 (3.9) has no tomllib and
                # takes the line parser.
                if Path("/usr/bin/python3").exists():
                    proc = subprocess.run(
                        ["/usr/bin/python3", "-c",
                         "import json,sys; sys.path.insert(0, sys.argv[1]); "
                         "import host_profile; "
                         "print(host_profile.lease_policy_settings(sys.argv[2])"
                         "['fair_share_after_secs'])",
                         str(ROOT / "scripts"), str(installed)],
                        capture_output=True, text=True, env=env)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(proc.stdout.strip(), str(AFTER))
        self.assertEqual(seen, on, "control: the rolled-out profiles were read")
        # Control: a profile without the key reads off.
        with tempfile.TemporaryDirectory() as td:
            bare = Path(td) / "p.toml"
            bare.write_text("[host]\n")
            off = host_profile.lease_policy_settings(str(bare))
            self.assertEqual(off["fair_share_after_secs"], 0)
            self.assertFalse(fair_share.enabled(off))

    def test_the_fleet_validator_accepts_the_shipped_value_and_refuses_out_of_range(self) -> None:
        if not testing_support.HAVE_TOMLLIB:
            self.skipTest(testing_support.REASON)
        import macos_fleet_lanes as fleet
        path = ROOT / "profiles/m5-macos-fleet.toml"
        self.assertEqual(fleet.load(path)["leases"]["fair_share_after_secs"], AFTER)
        body = path.read_text()
        with tempfile.TemporaryDirectory() as td:
            bad_path = Path(td) / "m5.toml"
            for value in ("120", "20000", '"1800"'):
                bad = body.replace(self.KEY, f"fair_share_after_secs = {value}", 1)
                self.assertNotEqual(bad, body)
                bad_path.write_text(bad)
                with self.assertRaisesRegex(ValueError, "fair_share_after_secs"):
                    fleet.load(bad_path)
            bad_path.write_text(body.replace(self.KEY, "fair_share_after_secs = 0", 1))
            self.assertEqual(fleet.load(bad_path)["leases"]["fair_share_after_secs"], 0)


class WaiterOwnBudgetTests(FairShareCase):
    """A lane yields only to a waiter its own acquire would admit.

    The waiter is ranked at the priority its own acquire would get. Before,
    it was ranked at gate priority unconditionally: a starved lane that its
    own acquire held to the non-gate budget (no other repository holding or
    waiting for a VM, so not promoted) still made other lanes yield. Both
    then waited and the VM slot sat idle.
    """

    def uncontended_starved_waiter(self) -> int:
        """An agent build fills part of the non-gate budget (6); a starved
        Vellum lane wants 6 cores; no Pulp VM runs and no Pulp lane waits."""
        self.knobs(fair=AFTER)
        self.agent_build()
        starved = self.now - 4 * 3600
        self.assertEqual(self.wait("waiter-vellum", "vm", VELLUM, starved)[0], 0)
        return starved

    def test_a_waiter_its_own_acquire_would_refuse_displaces_nobody(self) -> None:
        starved = self.uncontended_starved_waiter()
        # The waiter's own lane is held to the non-gate budget: 2 + 6 > 6.
        rc, body = self.fit("vm", VELLUM, since=starved)
        self.assertEqual((rc, body["verdict"], body["priority"]), (3, "not_now", 60), body)
        rc, body = self.vm("vm-vellum", "vm", VELLUM, since=starved, waiter="waiter-vellum")
        self.assertEqual((rc, body["reason"], body["priority"]), (75, "capacity_exceeded", 60))
        # So a Pulp lane does not yield to it, at lease_fit or at acquire.
        rc, body = self.fit("110", PULP, cores=8)
        self.assertEqual((rc, body["verdict"]), (0, "fits_now"), body)
        rc, body = self.vm("vm-pulp", "110", PULP, cores=8)
        self.assertEqual(rc, 0, body)

    def test_a_waiter_its_own_acquire_would_promote_still_holds_the_yield(self) -> None:
        """Control: once Pulp's lane waits too, Vellum's acquire is promoted
        to gate priority, and the yield stands as before."""
        starved = self.uncontended_starved_waiter()
        self.assertEqual(self.wait("waiter-pulp", "110", PULP, self.now)[0], 0)
        rc, body = self.vm("vm-pulp", "110", PULP, cores=8, waiter="waiter-pulp")
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"), body)
        self.assertEqual(body["waiter"]["repo"], VELLUM)
        rc, body = self.vm("vm-vellum", "vm", VELLUM, since=starved, waiter="waiter-vellum")
        self.assertEqual(rc, 0, body)
        self.assertEqual(body["lease"]["priority"], 100)


class YieldClaimWindowTests(FairShareCase):
    """A yield a starved waiter does not claim lapses after
    fair_share_claim_secs, for one window, so the free VM slot is used."""

    CLAIM = 300

    def waiters(self) -> list:
        return json.loads((self.store / "waiters.json").read_text())

    def stamp_of(self, waiter_id: str):
        row = next(r for r in self.waiters() if r["id"] == waiter_id)
        return row.get(fair_share.YIELD_STAMP_KEY)

    def set_stamp(self, waiter_id: str, value: int) -> None:
        rows = self.waiters()
        for row in rows:
            if row["id"] == waiter_id:
                row[fair_share.YIELD_STAMP_KEY] = value
        (self.store / "waiters.json").write_text(json.dumps(rows))

    def yielding_host(self, claim: int | None = None) -> int:
        self.knobs(fair=AFTER, claim=self.CLAIM if claim is None else claim)
        self.contended_host()
        starved = self.now - 4 * 3600
        self.assertEqual(self.wait("waiter-vellum", "vm", VELLUM, starved)[0], 0)
        return starved

    def test_the_first_yield_stamps_the_waiter_and_a_refresh_keeps_it(self) -> None:
        starved = self.yielding_host()
        self.assertIsNone(self.stamp_of("waiter-vellum"))
        rc, body = self.fit("110", PULP)
        self.assertEqual((rc, body["verdict"]), (5, "yield"), body)
        stamp = self.stamp_of("waiter-vellum")
        self.assertIsNotNone(stamp)
        self.assertLessEqual(abs(stamp - time.time()), 60)
        # The waiter's lane re-registers every poll; the stamp survives that.
        self.assertEqual(self.wait("waiter-vellum", "vm", VELLUM, starved)[0], 0)
        self.assertEqual(self.stamp_of("waiter-vellum"), stamp)
        # A deferred acquire within the window keeps the first stamp.
        rc, body = self.vm("vm-pulp-c", "110", PULP)
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"), body)
        self.assertEqual(self.stamp_of("waiter-vellum"), stamp)

    def test_a_deferred_acquire_starts_the_claim_window(self) -> None:
        self.yielding_host()
        self.assertIsNone(self.stamp_of("waiter-vellum"))
        rc, body = self.vm("vm-pulp-c", "110", PULP)
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"), body)
        self.assertIsNotNone(self.stamp_of("waiter-vellum"))

    def test_a_replacement_waiter_is_not_stamped_for_a_yield_to_its_predecessor(self) -> None:
        import leases
        self.yielding_host()
        rows = self.waiters()
        blocker = dict(next(r for r in rows if r["id"] == "waiter-vellum"),
                       waiting_since="2020-01-01T00:00:00Z")
        blocker[leases.FAIR_SHARE_YIELD_MARK] = True
        leases.stamp_fair_share_yield_locked(self.store, {"fair_share_claim_secs": 300}, blocker)
        self.assertIsNone(self.stamp_of("waiter-vellum"))

    def test_a_probe_that_may_be_overridden_does_not_stamp(self) -> None:
        """--no-stamp: the shell's queue-head scan may still cancel the yield."""
        self.yielding_host()
        rc, body = self.run_json(LEASE_FIT, "--cores", "6", "--priority", "110", "--repo", PULP,
                                 "--demand-since", "0", "--no-stamp", *self.common())
        self.assertEqual((rc, body["verdict"]), (5, "yield"), body)
        self.assertIsNone(self.stamp_of("waiter-vellum"))
        rc, body = self.fit("110", PULP)
        self.assertEqual((rc, body["verdict"]), (5, "yield"), body)
        self.assertIsNotNone(self.stamp_of("waiter-vellum"))

    def test_an_unclaimed_yield_lapses_and_the_slot_is_used(self) -> None:
        self.yielding_host()
        self.set_stamp("waiter-vellum", int(time.time()) - self.CLAIM - 10)
        rc, body = self.fit("110", PULP)
        self.assertEqual((rc, body["verdict"]), (0, "fits_now"), body)
        rc, body = self.vm("vm-pulp-c", "110", PULP)
        self.assertEqual(rc, 0, body)

    def test_a_yield_within_the_window_still_holds(self) -> None:
        self.yielding_host()
        self.set_stamp("waiter-vellum", int(time.time()) - 10)
        rc, body = self.fit("110", PULP)
        self.assertEqual((rc, body["verdict"]), (5, "yield"), body)
        rc, body = self.vm("vm-pulp-c", "110", PULP)
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"), body)

    def test_after_a_lapsed_window_the_waiter_may_hold_a_yield_again(self) -> None:
        self.yielding_host()
        old = int(time.time()) - 2 * self.CLAIM - 10
        self.set_stamp("waiter-vellum", old)
        rc, body = self.fit("110", PULP)
        self.assertEqual((rc, body["verdict"]), (5, "yield"), body)
        self.assertGreater(self.stamp_of("waiter-vellum"), old + 2 * self.CLAIM)

    def test_a_zero_window_never_lapses(self) -> None:
        self.yielding_host(claim=0)
        self.set_stamp("waiter-vellum", int(time.time()) - 10 * 3600)
        rc, body = self.fit("110", PULP)
        self.assertEqual((rc, body["verdict"]), (5, "yield"), body)
        rc, body = self.vm("vm-pulp-c", "110", PULP)
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"), body)

    def test_lapse_arithmetic(self) -> None:
        cfg = {"fair_share_claim_secs": 100}
        now = 10_000
        lapsed = [fair_share.yield_lapsed(cfg, {fair_share.YIELD_STAMP_KEY: now - age}, now)
                  for age in (0, 99, 100, 199, 200)]
        self.assertEqual(lapsed, [False, False, True, True, False])
        self.assertFalse(fair_share.yield_lapsed(cfg, {}, now))
        self.assertEqual(fair_share.yield_stamp(cfg, {}, now), now)
        self.assertIsNone(fair_share.yield_stamp(cfg, {fair_share.YIELD_STAMP_KEY: now - 150}, now))
        self.assertEqual(fair_share.yield_stamp(cfg, {fair_share.YIELD_STAMP_KEY: now - 200}, now), now)
        self.assertIsNone(fair_share.yield_stamp({"fair_share_claim_secs": 0}, {}, now))

    def test_the_profile_knob_and_validator(self) -> None:
        import host_profile
        self.knobs(fair=AFTER, claim=120)
        with mock.patch.dict(os.environ):
            os.environ.pop("TARTCI_FAIR_SHARE_CLAIM_SECS", None)
            self.assertEqual(host_profile.lease_policy_settings(str(self.profile))
                             ["fair_share_claim_secs"], 120)
            self.knobs(fair=AFTER)
            self.assertEqual(host_profile.lease_policy_settings(str(self.profile))
                             ["fair_share_claim_secs"], fair_share.DEFAULT_CLAIM_SECS)
        if not testing_support.HAVE_TOMLLIB:
            return
        import macos_fleet_lanes as fleet
        path = ROOT / "profiles/m5-macos-fleet.toml"
        body = path.read_text()
        key = "fair_share_after_secs = 1800"
        self.assertIn(key, body)
        with tempfile.TemporaryDirectory() as td:
            bad_path = Path(td) / "fleet.toml"
            for value in ("30", "4000", '"300"'):
                bad_path.write_text(body.replace(key, f"{key}\nfair_share_claim_secs = {value}", 1))
                with self.assertRaisesRegex(ValueError, "fair_share_claim_secs"):
                    fleet.load(bad_path)
            for value in (0, 300):
                bad_path.write_text(body.replace(key, f"{key}\nfair_share_claim_secs = {value}", 1))
                self.assertEqual(fleet.load(bad_path)["leases"]["fair_share_claim_secs"], value)


def _iso(delta_secs: int = 0) -> str:
    import datetime as dt
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=delta_secs)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _detail(classes: dict, written: str = "") -> dict:
    return {"schema": 1, "written_at": written or _iso(), "witness_only": True,
            "classes": classes}


MERGE_GROUP_QUEUED = {"merge_group": {"count": 1, "oldest_created_at": _iso(-1500)}}
PR_QUEUED = {"pull_request": {"count": 2, "oldest_created_at": _iso(-3600)}}
SHORT_QUEUED = {"pull_request": {
    "count": 1, "oldest_created_at": _iso(-600),
    "short": {"count": 1, "oldest_created_at": _iso(-600), "name": "sterile-consumer"}}}


class QueueHeadHoldTests(FairShareCase):
    """Vellum, 2026-11-30 08:20-08:45Z: a 1.5-minute merge-group
    sterile-consumer job queued 25 minutes while Vellum's lane logged
    fair_share_yield to Forge. A lane holding merge-group or short-job demand
    keeps its turn; pull-request demand still yields."""

    def hold_fit(self, hold: str = "") -> tuple[int, dict]:
        args = ["--cores", "4", "--priority", "vm", "--repo", VELLUM, *self.common(),
                "--vm-slot-cap", "2"]
        if hold:
            args += ["--fair-share-hold", hold]
        return self.run_json(LEASE_FIT, *args)

    def hold_acquire(self, lease_id: str, hold: str = "") -> tuple[int, dict]:
        args = ["acquire", "--id", lease_id, "--cores", "4", "--priority", "vm",
                "--kind", VM_KIND, "--pid", str(os.getpid()), "--disk-path", str(self.disk),
                "--repo", VELLUM, "--demand-since", "0", "--vm-slot-cap", "2"]
        if hold:
            args += ["--fair-share-hold", hold]
        return self.leases(*args)

    def forge_starved_for_the_last_slot(self) -> None:
        """One VM slot left of two, and Forge's lane starved for it."""
        self.knobs(fair=AFTER)
        self.assertEqual(self.vm("vm-pulp-a", "110", PULP, cores=4)[0], 0)
        self.assertEqual(self.wait("waiter-forge", "vm", "Generous-Corp/forge",
                                   self.now - 4 * 3600, cores=4)[0], 0)

    def test_lease_fit_skips_the_yield_for_the_queue_head(self) -> None:
        self.forge_starved_for_the_last_slot()
        rc, body = self.hold_fit()
        self.assertEqual((rc, body["verdict"]), (5, "yield"), body)
        for reason in fair_share.HOLD_REASONS:
            rc, body = self.hold_fit(reason)
            self.assertEqual((rc, body["verdict"]), (0, "fits_now"), body)
            self.assertNotIn("yield_to", body)
            skipped = body["fair_share_yield_skipped"]
            self.assertEqual(skipped["reason"], reason)
            self.assertEqual(skipped["yield_to"]["repo"], "Generous-Corp/forge")

    def test_acquire_grants_the_queue_head_and_defers_pr_work(self) -> None:
        self.forge_starved_for_the_last_slot()
        rc, body = self.hold_acquire("vm-vellum-pr")
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"), body)
        rc, body = self.hold_acquire("vm-vellum-mg", "merge_group_demand")
        self.assertEqual(rc, 0, body)
        # Release and slot ranking are unchanged: the lease keeps its priority.
        self.assertEqual(body["lease"]["priority"], 60)

    def test_hold_reason_reads_the_event_class_and_short_rows(self) -> None:
        self.assertEqual(fair_share.hold_reason([_detail(MERGE_GROUP_QUEUED)]),
                         "merge_group_demand")
        self.assertEqual(fair_share.hold_reason([_detail(PR_QUEUED)]), "")
        self.assertEqual(fair_share.hold_reason([_detail(SHORT_QUEUED)]), "short_job_demand")
        self.assertEqual(fair_share.hold_reason([_detail(PR_QUEUED), _detail(MERGE_GROUP_QUEUED)]),
                         "merge_group_demand")
        emptied = {"merge_group": {"count": 0, "oldest_created_at": None}}
        self.assertEqual(fair_share.hold_reason([_detail(emptied)]), "")
        self.assertIsNone(fair_share.hold_reason([None]))
        self.assertIsNone(fair_share.hold_reason([]))

    def test_the_profile_knob_defaults_on_and_turns_off(self) -> None:
        import host_profile
        env = {k: v for k, v in os.environ.items() if k != "TARTCI_FAIR_SHARE_HOLD_QUEUE_HEAD"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertTrue(host_profile.lease_policy_settings(str(self.profile))
                            ["fair_share_hold_queue_head"])
            self.profile.write_text(self.profile.read_text()
                                    + "fair_share_hold_queue_head = false\n")
            self.assertFalse(host_profile.lease_policy_settings(str(self.profile))
                             ["fair_share_hold_queue_head"])
        env["TARTCI_FAIR_SHARE_HOLD_QUEUE_HEAD"] = "1"
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertTrue(host_profile.lease_policy_settings(str(self.profile))
                            ["fair_share_hold_queue_head"])

    def test_the_v2_scanner_counts_short_jobs(self) -> None:
        import assignment_scan
        argv = ["assignment_scan.py", "--repo", VELLUM, "--workflow", "Locked macOS GPU proof",
                "--labels", "self-hosted,vellum-sterile-consumer",
                "--require-label", "vellum-sterile-consumer", "--lane-id", "l",
                "--generation", "g"]
        env = dict(os.environ, TARTCI_SHORT_JOBS="Locked macOS GPU proof|sterile-consumer")
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, env, clear=True):
            scanner = assignment_scan.AssignmentScanner(assignment_scan.parse_args())
        scanner.detail.add({"id": 7, "event": "merge_group", "name": "Locked macOS GPU proof"},
                           {"id": 8, "name": "sterile-consumer", "created_at": _iso(-60)})
        short = scanner.detail.as_dict()["classes"]["merge_group"]["short"]
        self.assertEqual(short["count"], 1)


class ShellQueueHeadHoldTests(unittest.TestCase):
    """The lane's gate reads its own slot-demand detail files and passes
    --fair-share-hold; lease_fit is stubbed with the semantics tested above."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def write(self, tier: str, classes: dict, written: str = "") -> None:
        (self.tmp / f"lane.slot-demand.{tier}.json").write_text(
            json.dumps(_detail(classes, written)))

    def gate(self, *, hold: str = "True", body: str = "", env: str = "") -> subprocess.CompletedProcess:
        script = (
            "set -euo pipefail\n"
            f"TARTCI_ROOT={ROOT}\nREPO={VELLUM}\nSTATE_DIR={self.tmp}\nRUNNER_NAME=lane\n"
            + env +
            "note(){ echo \"NOTE $*\"; }\nevent(){ echo \"EVENT $*\"; }\n"
            "heartbeat(){ echo \"HEARTBEAT $*\"; }\n"
            f"source {VM_LEASE_LIB}\nsource {LEASE_FIT_LIB}\n"
            "tartci_profile_value(){ case \"$1\" in fair_share_after_secs) echo 1800;; "
            f"fair_share_hold_queue_head) echo {hold};; *) echo False;; esac; }}\n"
            "tartci_vm_leases_enabled(){ return 0; }\n"
            # lease_fit.py's answer: a starved Forge lane wants this slot.
            "tartci_lease_fit_probe(){\n"
            "  hold_args=\"$(tartci_fair_share_hold_args)\"\n"
            "  if case \"$hold_args\" in *--fair-share-hold*) true;; *) false;; esac; then\n"
            "    echo '{\"requested_cores\":4,\"fair_share_yield_skipped\":{\"reason\":\"'"
            "\"$(tartci_fair_share_hold_reason)\"'\",\"yield_to\":{\"lane\":\"studio-forge-gate\","
            "\"repo\":\"Generous-Corp/forge\"}}}'; return 0\n"
            "  fi\n"
            "  echo '{\"requested_cores\":4,\"yield_to\":{\"lane\":\"studio-forge-gate\","
            "\"repo\":\"Generous-Corp/forge\"}}'; return 5\n"
            "}\n"
            + body +
            'echo "reason=$(tartci_fair_share_hold_reason)"\n'
            "tartci_lease_fit_gate && echo GO || echo WAIT\n"
            "tartci_lease_fit_gate && echo GO || echo WAIT\n"
        )
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    def test_merge_group_demand_does_not_yield(self) -> None:
        self.write("vellum-build-macos", PR_QUEUED)
        self.write("vellum-build-macos-merge-group", MERGE_GROUP_QUEUED)
        proc = self.gate()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("reason=merge_group_demand", proc.stdout)
        self.assertEqual(proc.stdout.count("GO"), 2, proc.stdout)
        self.assertNotIn("EVENT fair_share_yield ", proc.stdout)
        # Logged once, not once per poll.
        self.assertEqual(proc.stdout.count("EVENT fair_share_yield_skipped"), 1, proc.stdout)
        self.assertIn("EVENT fair_share_yield_skipped reason=merge_group_demand "
                      "yield_to=studio-forge-gate repo=Generous-Corp/forge", proc.stdout)

    def test_pull_request_demand_still_yields(self) -> None:
        self.write("vellum-build-macos", PR_QUEUED)
        proc = self.gate()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("reason=none", proc.stdout)
        self.assertEqual(proc.stdout.count("WAIT"), 2, proc.stdout)
        self.assertIn("EVENT fair_share_yield cores=4", proc.stdout)
        self.assertIn("yield_to=studio-forge-gate repo=Generous-Corp/forge", proc.stdout)
        self.assertNotIn("fair_share_yield_skipped", proc.stdout)

    def test_a_queued_short_job_does_not_yield(self) -> None:
        self.write("vellum-sterile-consumer", SHORT_QUEUED)
        proc = self.gate()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("reason=short_job_demand", proc.stdout)
        self.assertEqual(proc.stdout.count("GO"), 2, proc.stdout)
        self.assertIn("EVENT fair_share_yield_skipped reason=short_job_demand", proc.stdout)

    def test_the_off_switch_restores_the_yield(self) -> None:
        self.write("vellum-build-macos-merge-group", MERGE_GROUP_QUEUED)
        on = self.gate()
        self.assertEqual(on.stdout.count("GO"), 2, on.stdout)
        self.assertIn("fair_share_yield_skipped", on.stdout)
        off = self.gate(hold="False")
        self.assertEqual(off.returncode, 0, off.stderr)
        self.assertIn("reason=\n", off.stdout)
        self.assertEqual(off.stdout.count("WAIT"), 2, off.stdout)
        self.assertIn("EVENT fair_share_yield cores=4", off.stdout)
        self.assertNotIn("fair_share_yield_skipped", off.stdout)

    def test_a_stale_lane_scans_once_before_yielding(self) -> None:
        """It just finished a proof, so its last detail file is old."""
        self.write("vellum-build-macos-merge-group", MERGE_GROUP_QUEUED, written=_iso(-1800))
        fresh = json.dumps(_detail(MERGE_GROUP_QUEUED))
        body = (
            "tartci_heartbeat_keepalive_start(){ :; }\ntartci_heartbeat_keepalive_stop(){ :; }\n"
            "fair_share_detail_file(){ :; }\nFAIR_SHARE_HOLD_PROBE_AT=0\n"
            f"select_work(){{ echo SCAN >&2; printf '%s' '{fresh}' > "
            f"{self.tmp}/lane.slot-demand.vellum-build-macos-merge-group.json; "
            "echo '1|self-hosted,vellum-build-macos-merge-group|1'; }\n"
            + runner_function("next_selection") + "\n"
            + runner_function("fair_share_hold_probe") + "\n"
        )
        proc = self.gate(body=body)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("reason=unknown", proc.stdout)
        self.assertEqual(proc.stderr.count("SCAN"), 1, proc.stderr)
        self.assertIn("EVENT fair_share_hold_probe queued=1", proc.stdout)
        self.assertEqual(proc.stdout.count("GO"), 2, proc.stdout)
        self.assertIn("fair_share_yield_skipped reason=merge_group_demand", proc.stdout)



class ShellYieldStampSequencingTests(unittest.TestCase):
    """The real tartci_lease_fit_probe against a stubbed lease_fit.py.

    The stub records its arguments and stamps exactly as lease_fit does: on a
    yield answer, unless `--no-stamp` was passed. The yield's claim window
    must start only once the lane commits to yielding.
    """

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def run_gate(self, queued: dict, *, stale: bool = True, drop_flag: bool = False,
                 ) -> subprocess.CompletedProcess:
        written = _iso(-1800) if stale else ""
        (self.tmp / "lane.slot-demand.vellum-build-macos.json").write_text(
            json.dumps(_detail(queued, written)))
        fresh = json.dumps(_detail(queued))
        lib = LEASE_FIT_LIB.read_text()
        if drop_flag:
            lib = lib.replace("${TARTCI_LEASE_FIT_NO_STAMP:+--no-stamp}", "")
        lib_path = self.tmp / "lease-fit.lib.sh"
        lib_path.write_text(lib)
        script = (
            "set -euo pipefail\n"
            f"TARTCI_ROOT={ROOT}\nREPO={VELLUM}\nSTATE_DIR={self.tmp}\nRUNNER_NAME=lane\n"
            "note(){ :; }\nevent(){ :; }\nheartbeat(){ :; }\n"
            f"source {VM_LEASE_LIB}\nsource {lib_path}\n"
            "tartci_profile_value(){ case \"$1\" in fair_share_after_secs) echo 1800;; "
            "fair_share_hold_queue_head) echo True;; *) echo False;; esac; }\n"
            "tartci_vm_leases_enabled(){ return 0; }\n"
            "tartci_vm_lease_cores(){ echo 4; }\ntartci_vm_lease_mem_mb(){ echo 4096; }\n"
            "tartci_vm_lease_priority(){ echo vm; }\ntartci_lease_fit_candidate_labels(){ echo x; }\n"
            "tartci_effective_cap(){ echo 2; }\n"
            # lease_fit.py: log the call; yield (5) unless told the lane holds
            # the queue head; stamp as lease_fit does.
            "python3(){\n"
            "  case \"${1:-}\" in *lease_fit.py)\n"
            f"    echo \"CALL $*\" >> {self.tmp}/calls\n"
            "    case \" $* \" in *\" --fair-share-hold \"*)\n"
            "      echo '{\"requested_cores\":4,\"fair_share_yield_skipped\":{\"reason\":\"x\","
            "\"yield_to\":{\"lane\":\"w\",\"repo\":\"r\"}}}'; return 0;; esac\n"
            "    case \" $* \" in *\" --no-stamp \"*) ;; *) "
            f"echo STAMP >> {self.tmp}/calls;; esac\n"
            "    echo '{\"requested_cores\":4,\"yield_to\":{\"lane\":\"w\",\"repo\":\"r\"}}'; return 5;;\n"
            "  esac\n  command python3 \"$@\"\n}\n"
            "tartci_heartbeat_keepalive_start(){ :; }\ntartci_heartbeat_keepalive_stop(){ :; }\n"
            "fair_share_detail_file(){ :; }\nFAIR_SHARE_HOLD_PROBE_AT=0\n"
            f"select_work(){{ printf '%s' '{fresh}' > "
            f"{self.tmp}/lane.slot-demand.vellum-build-macos.json; "
            "echo '1|self-hosted,vellum-build-macos|1'; }\n"
            + runner_function("next_selection") + "\n"
            + runner_function("fair_share_hold_probe") + "\n"
            "tartci_lease_fit_gate && echo GO || echo WAIT\n"
        )
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def calls(self) -> list:
        return (self.tmp / "calls").read_text().splitlines()

    def test_a_confirmed_yield_stamps_on_the_second_probe(self) -> None:
        proc = self.run_gate(PR_QUEUED)
        self.assertIn("WAIT", proc.stdout)
        calls = self.calls()
        self.assertEqual(len(calls), 3, calls)  # probe, probe, the stamp the 2nd makes
        self.assertIn("--no-stamp", calls[0])
        self.assertNotIn("--no-stamp", calls[1])
        self.assertEqual(calls[2], "STAMP")

    def test_the_queue_head_override_never_stamps(self) -> None:
        proc = self.run_gate(MERGE_GROUP_QUEUED)
        self.assertIn("GO", proc.stdout)
        calls = self.calls()
        self.assertNotIn("STAMP", calls)
        self.assertIn("--no-stamp", calls[0])
        self.assertIn("--fair-share-hold", calls[1])

    def test_a_known_queue_state_stamps_on_the_one_probe(self) -> None:
        proc = self.run_gate(PR_QUEUED, stale=False)
        self.assertIn("WAIT", proc.stdout)
        calls = self.calls()
        self.assertEqual(len(calls), 2, calls)
        self.assertNotIn("--no-stamp", calls[0])
        self.assertEqual(calls[1], "STAMP")

    def test_dropping_the_shell_flag_is_caught(self) -> None:
        # Negative control: without the flag the override path stamps.
        self.run_gate(MERGE_GROUP_QUEUED, drop_flag=True)
        self.assertIn("STAMP", self.calls())


class LinuxVmIsNotASlotTests(unittest.TestCase):
    """A Linux VM takes cores, not one of the two macOS slots."""

    def test_linux_vms_do_not_fill_the_slot_cap(self) -> None:
        linux = [{"command_kind": "tart-linux-vm", "repo": "o/linux"}] * 2
        self.assertFalse(fair_share.vm_slot_taken(linux, 1, 2))
        macos = [{"command_kind": VM_KIND, "repo": PULP}] * 2
        self.assertTrue(fair_share.vm_slot_taken(macos, 1, 2))

    def test_a_linux_vm_of_another_repo_is_not_contention(self) -> None:
        linux = [{"command_kind": "tart-linux-vm", "repo": "o/linux"}]
        self.assertFalse(fair_share.contended(PULP, linux, []))
        self.assertFalse(fair_share.contended(PULP, [], linux))
        self.assertTrue(fair_share.contended(PULP, [{"command_kind": VM_KIND, "repo": VELLUM}], []))


class SlotLendingWaiterModelTests(unittest.TestCase):
    """The waiter simulation uses the admission model acquire uses.

    With VM slot lending on, a non-gate guest that takes the host's last guest
    slot is held to the host totals, not to the non-gate budget. A starved
    waiter whose own acquire would be admitted that way must block a rival
    that would take the slot, however the plain non-gate budget reads.
    """

    NOW = 1_800_000_000

    def cfg(self, *, lending: bool) -> dict:
        return {
            "total": CAPACITY, "reserved_gate_cores": RESERVED, "gate_priority": 100,
            "total_mem_mb": 0, "per_job_mem_mb": 2048, "reserved_gate_mem_mb": 0,
            "fair_share_after_secs": AFTER, "fair_share_claim_secs": 300,
            "vm_slot_lending": int(lending), "macos_vm_cap": 2,
        }

    def lease(self, lease_id: str, repo: str, cores: int = 6) -> dict:
        return {"id": lease_id, "repo": repo, "lease_size_cores": cores,
                "lease_size_mem_mb": 0, "priority": 60, "command_kind": VM_KIND}

    def blocker(self, *, lending: bool, rival_cores: int = 6):
        import leases
        held = self.lease("held-vellum", VELLUM)
        grant = self.lease("grant-pulp", PULP, rival_cores)
        waiter = dict(self.lease("waiter-vellum", VELLUM), priority=60,
                      demand_since=self.NOW - 4 * 3600)
        return leases.fair_share_blocker(
            self.cfg(lending=lending), [waiter], [held], [held, grant], repo=PULP,
            since=self.NOW, self_waiter_id="", vm_slot_cap=4, now=self.NOW)

    def test_a_waiter_that_lending_admits_blocks_the_rival_taking_the_slot(self) -> None:
        # Its own acquire: 6 held + 6 wanted = 12 cores, over the non-gate
        # budget (6) but inside the host total (14), as the last guest slot.
        blocker = self.blocker(lending=True)
        self.assertIsNotNone(blocker)
        self.assertEqual(blocker["id"], "waiter-vellum")

    def test_without_lending_the_same_waiter_displaces_nobody(self) -> None:
        # Control: acquire would refuse it (12 > 6), so nobody yields.
        self.assertIsNone(self.blocker(lending=False))

    def test_a_rival_that_leaves_the_waiter_room_does_not_yield(self) -> None:
        # Control: a 2-core rival still leaves the waiter inside the host
        # total (6 + 2 + 6 = 14), so the waiter is not displaced.
        self.assertIsNone(self.blocker(lending=True, rival_cores=2))

    def ranked(self, *, lending: bool):
        import leases
        cfg = dict(self.cfg(lending=lending), fair_share_after_secs=0, rank_vm_waiters=1)
        held = self.lease("held-vellum", VELLUM)
        grant = dict(self.lease("grant-pulp", PULP), priority=40)
        waiter = self.lease("waiter-vellum", VELLUM)
        return leases.blocking_waiter(
            cfg, [waiter], [held], [held, grant], VM_KIND, 40, "vm", "")

    def test_the_ranked_waiter_check_uses_the_same_model(self) -> None:
        # blocking_waiter's priority ranking simulated the waiter with the plain
        # non-gate budget too: a lower-priority grant took the last slot from a
        # higher-priority waiter that lending would admit.
        blocker = self.ranked(lending=True)
        self.assertIsNotNone(blocker)
        self.assertEqual(blocker["id"], "waiter-vellum")
        self.assertIsNone(self.ranked(lending=False))


class ProposedGuestKindTests(FairShareCase):
    """The proposed guest's real kind reaches the waiter simulation.

    14 cores, two macOS slots, a 6-core non-gate budget, lending on. A starved
    Vellum waiter wants 4 cores. Two 4-core guests fit with lending (the one
    that takes the last slot is held to the host totals), so the first guest
    must not be deferred to the waiter: the waiter still fits after it. If the
    proposed guest has no macOS kind it is invisible to the lending check and
    the waiter is judged against 6 cores (4 + 4 > 6), a false deferral.
    """

    LEND = ("--vm-slot-lending", "on", "--macos-vm-cap", "2")

    def starved_waiter(self) -> int:
        self.knobs(fair=AFTER)
        starved = self.now - 4 * 3600
        self.assertEqual(
            self.run_json(LEASES, "wait", "--id", "waiter-vellum", "--cores", "4",
                          "--priority", "vm", "--kind", VM_KIND, "--lane", "waiter-vellum",
                          "--pid", str(os.getpid()), "--repo", VELLUM,
                          "--demand-since", str(starved), *self.common(), *self.LEND)[0], 0)
        return starved

    def test_acquire_does_not_defer_a_guest_the_waiter_fits_after(self) -> None:
        self.starved_waiter()
        rc, body = self.leases("acquire", "--id", "vm-pulp", "--cores", "4", "--priority", "vm",
                               "--kind", VM_KIND, "--pid", str(os.getpid()),
                               "--disk-path", str(self.disk), "--repo", PULP, *self.LEND)
        self.assertEqual(rc, 0, body)
        # The waiter then takes the last slot through lending: both fit.
        rc, body = self.leases("acquire", "--id", "vm-vellum", "--cores", "4", "--priority", "vm",
                               "--kind", VM_KIND, "--pid", str(os.getpid()),
                               "--disk-path", str(self.disk), "--repo", VELLUM,
                               "--waiter-id", "waiter-vellum", *self.LEND)
        self.assertEqual(rc, 0, body)

    def test_lease_fit_does_not_yield_a_guest_the_waiter_fits_after(self) -> None:
        self.starved_waiter()
        rc, body = self.run_json(LEASE_FIT, "--cores", "4", "--priority", "vm", "--repo", PULP,
                                 "--demand-since", "0", *self.common(), *self.LEND)
        self.assertEqual((rc, body["verdict"]), (0, "fits_now"), body)

    def test_a_grant_that_promotes_the_waiter_is_judged_at_the_promoted_priority(self) -> None:
        """Lending off, two free slots, 14 cores, a 6-core non-gate budget.

        The starved Vellum waiter (4 cores, priority 60) is not contended
        before the grant. Pulp's 4-core guest makes it contended, so acquire
        would promote it to gate priority, where both guests fit: the grant is
        not a displacement. Judging the waiter at its pre-grant priority (4 + 4
        > 6) deferred it falsely, at both entry points.
        """
        self.knobs(fair=AFTER)
        starved = self.now - 4 * 3600
        self.assertEqual(self.wait("waiter-vellum", "vm", VELLUM, starved, cores=4)[0], 0)
        rc, body = self.run_json(LEASE_FIT, "--cores", "4", "--priority", "vm", "--repo", PULP,
                                 "--demand-since", "0", *self.common())
        self.assertEqual((rc, body["verdict"]), (0, "fits_now"), body)
        rc, body = self.leases("acquire", "--id", "vm-pulp", "--cores", "4", "--priority", "vm",
                               "--kind", VM_KIND, "--pid", str(os.getpid()),
                               "--disk-path", str(self.disk), "--repo", PULP)
        self.assertEqual(rc, 0, body)
        rc, body = self.vm("vm-vellum", "vm", VELLUM, since=starved, waiter="waiter-vellum",
                           cores=4)
        self.assertEqual(rc, 0, body)
        self.assertEqual(body["lease"]["priority"], 100)

    def test_control_a_grant_the_promoted_waiter_cannot_fit_after_still_yields(self) -> None:
        # Promoted to gate priority the 6-core waiter still does not fit beside
        # a 10-core gate guest (16 > 14), so deferring the grant is right.
        self.knobs(fair=AFTER)
        starved = self.now - 4 * 3600
        self.assertEqual(self.wait("waiter-vellum", "vm", VELLUM, starved, cores=6)[0], 0)
        rc, body = self.leases("acquire", "--id", "vm-pulp", "--cores", "10", "--priority", "110",
                               "--kind", VM_KIND, "--pid", str(os.getpid()),
                               "--disk-path", str(self.disk), "--repo", PULP)
        self.assertEqual((rc, body["reason"]), (75, "deferred_to_waiter"), body)
        rc, body = self.run_json(LEASE_FIT, "--cores", "10", "--priority", "110", "--repo", PULP,
                                 "--demand-since", "0", *self.common())
        self.assertEqual((rc, body["verdict"]), (5, "yield"), body)


if __name__ == "__main__":
    unittest.main()
