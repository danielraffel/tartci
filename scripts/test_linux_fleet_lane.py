#!/usr/bin/env python3
"""The isolated Linux fleet lane: runner contract, guest checks, profile, alarm.

A [[linux_lane]] serves workflows of a repository whose PR code is
untrusted. These tests pin what makes that safe: a bounded job time, no host
mount, Softnet, a hardened guest login, golden checks before registration, a
profile schema that refuses anything wider, and an alarm for a queued job.
"""
from __future__ import annotations

import copy
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import heartbeat_phases

MONITOR = ROOT / "providers/common/runner-assignment.lib.sh"
VM_LEASE = ROOT / "providers/common/vm-lease.lib.sh"
ISOLATION = ROOT / "providers/tart-linux/lane-isolation.lib.sh"
RUNNER = ROOT / "providers/tart-linux/runner.sh"
HARDEN = ROOT / "providers/tart-linux/guest-harden.sh"
CHECKS = ROOT / "providers/tart-linux/golden-checks.sh"
PROFILE = ROOT / "profiles/m5studio-macos-fleet.toml"
LANE_LABELS = "self-hosted,Linux,ARM64,fleet-handbook-ci"
STRICT_ENV = {
    "TARTCI_LINUX_ISOLATED_LANE": "1",
    "TARTCI_LINUX_HOST_CACHE": "0",
    "TARTCI_LINUX_GUEST_NET": "softnet",
    "TARTCI_LINUX_GUEST_HARDEN": "1",
    "TARTCI_LINUX_GOLDEN_CHECKS": "fleet-ci",
    "TARTCI_LINUX_MIN_RUNNER_VERSION": "2.338.2",
    "TARTCI_LINUX_MAX_JOB_SECS": "3600",
    "TARTCI_LINUX_MAX_LOG_MB": "16",
    "TARTCI_LINUX_HOST_KEY_SOURCE": "virtio",
}
SOFTNET_SHA256 = "5982c8cde55cd039d4aa71add54356224b8b8a040df1a8786f16327b421f701d"


def write_exe(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + textwrap.dedent(body))
    path.chmod(0o755)


class MaxJobTimeTests(unittest.TestCase):
    """C4: a job past the lane's bound is killed and its VM discarded."""

    def run_monitor(self, max_job: str) -> tuple[subprocess.CompletedProcess, Path]:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        script = root / "harness.sh"
        script.write_text(textwrap.dedent(f"""\
            #!/usr/bin/env bash
            set -u
            source {MONITOR}
            cleanup() {{ printf deleted > "$TEST_ROOT/vm.deleted"; }}
            ( echo 'Running job: tests'; trap 'exit 0' TERM; sleep 4;
              printf done > "$TEST_ROOT/job.finished" ) > "$TEST_ROOT/runner.log" 2>&1 &
            pid=$!
            tartci_monitor_runner_assignment "$pid" "$TEST_ROOT/runner.log" 60 cleanup 0.1 "" "" "{max_job}"
            """))
        proc = subprocess.run(["bash", str(script)], env={**os.environ, "TEST_ROOT": str(root)},
                              capture_output=True, text=True, timeout=20, check=False)
        return proc, root

    def test_job_past_max_is_killed_and_vm_discarded(self) -> None:
        started = time.monotonic()
        proc, root = self.run_monitor("1")
        self.assertEqual(proc.returncode, 125, proc.stderr)
        self.assertLess(time.monotonic() - started, 3.5)
        self.assertIn("runner_job=max_job_time", proc.stderr)
        self.assertTrue((root / "vm.deleted").is_file())
        self.assertFalse((root / "job.finished").exists())

    def test_without_max_the_job_finishes(self) -> None:
        proc, root = self.run_monitor("")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((root / "job.finished").is_file())

    def test_malformed_max_fails_closed(self) -> None:
        for bad in ("0", "-5", "1h", "999999"):
            with self.subTest(bad=bad):
                proc, root = self.run_monitor(bad)
                self.assertEqual(proc.returncode, 2, proc.stderr)


class HeartbeatVocabularyTests(unittest.TestCase):
    def test_every_linux_writer_phase_is_classified(self) -> None:
        source = RUNNER.read_text()
        phases = set(re.findall(r"linux_heartbeat\s+([a-z-]+)", source))
        self.assertEqual(phases, set(heartbeat_phases.LINUX_HEARTBEAT_PHASES))
        self.assertEqual(heartbeat_phases.classify("pool-off"), heartbeat_phases.IDLE)


class IsolationConfigTests(unittest.TestCase):
    def problems(self, env: dict, labels: str = LANE_LABELS, workflow: str = "ci",
                 priority: str = "vm") -> subprocess.CompletedProcess:
        script = (f"source {MONITOR}; source {VM_LEASE} >/dev/null 2>&1; source {ISOLATION}; "
                  f"tartci_linux_lane_config_problems '{labels}' '{workflow}' '{priority}'")
        clean = {k: v for k, v in os.environ.items()
                 if not k.startswith("TARTCI_LINUX_") and k != "TARTCI_RUNNER_WORKFLOW_NAMES"}
        return subprocess.run(["bash", "-c", script], env={**clean, **env},
                              capture_output=True, text=True, check=False)

    def test_strict_contract_passes(self) -> None:
        proc = self.problems(STRICT_ENV)
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_isolated_lane_accepts_plural_workflow_setting(self) -> None:
        proc = self.problems({**STRICT_ENV, "TARTCI_RUNNER_WORKFLOW_NAMES": "ci\nReview verdict"},
                             workflow="")
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_isolated_lane_rejects_blank_plural_workflow_setting(self) -> None:
        proc = self.problems({**STRICT_ENV, "TARTCI_RUNNER_WORKFLOW_NAMES": "\n \r\n"})
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("TARTCI_RUNNER_WORKFLOW_NAMES", proc.stdout)

    def test_unset_knobs_keep_the_pulp_lane_unchanged(self) -> None:
        self.assertEqual(self.problems({}).returncode, 0)

    def test_isolated_lane_refuses_each_weakening(self) -> None:
        weakenings = {
            "TARTCI_LINUX_HOST_CACHE": "1",
            "TARTCI_LINUX_GUEST_NET": "shared",
            "TARTCI_LINUX_GUEST_HARDEN": "0",
            "TARTCI_LINUX_GOLDEN_CHECKS": "",
            "TARTCI_LINUX_MAX_JOB_SECS": "",
            "TARTCI_LINUX_MAX_LOG_MB": "",
            "TARTCI_LINUX_HOST_KEY_SOURCE": "",
        }
        for key, value in weakenings.items():
            with self.subTest(key=key):
                proc = self.problems({**STRICT_ENV, key: value})
                self.assertEqual(proc.returncode, 1)
                self.assertIn(key, proc.stdout)

    def test_isolated_lane_refuses_gate_priority_pulp_labels_and_no_workflow(self) -> None:
        self.assertEqual(self.problems(STRICT_ENV, priority="gate").returncode, 1)
        self.assertEqual(self.problems(STRICT_ENV, priority="110").returncode, 1)
        self.assertEqual(self.problems(
            STRICT_ENV, labels="self-hosted,Linux,ARM64,pulp-build-linux").returncode, 1)
        self.assertEqual(self.problems(STRICT_ENV, workflow="").returncode, 1)
        # GitHub matches labels case-insensitively.
        self.assertEqual(self.problems(
            STRICT_ENV, labels="self-hosted,Linux,ARM64,Pulp-Build-Linux").returncode, 1)

    def test_isolated_lane_requires_virtio_host_keys(self) -> None:
        for value in ("", "network", "pinned"):
            with self.subTest(value=value):
                proc = self.problems({**STRICT_ENV, "TARTCI_LINUX_HOST_KEY_SOURCE": value})
                self.assertEqual(proc.returncode, 1, proc.stdout)

    def test_malformed_values_fail_closed(self) -> None:
        for key, value in (("TARTCI_LINUX_HOST_CACHE", "no"), ("TARTCI_LINUX_GUEST_NET", "bridged"),
                           ("TARTCI_LINUX_GOLDEN_CHECKS", "../x"),
                           ("TARTCI_LINUX_MIN_RUNNER_VERSION", "latest"),
                           ("TARTCI_LINUX_MAX_JOB_SECS", "soon"),
                           ("TARTCI_LINUX_MAX_LOG_MB", "0"),
                           ("TARTCI_LINUX_MAX_LOG_MB", "big"),
                           ("TARTCI_LINUX_HOST_KEY_SOURCE", "network"),
                           ("TARTCI_LINUX_ISOLATED_LANE", "yes")):
            with self.subTest(key=key):
                self.assertEqual(self.problems({**STRICT_ENV, key: value}).returncode, 1)

    def run_options(self, env: dict) -> list[str]:
        clean = {k: v for k, v in os.environ.items() if not k.startswith("TARTCI_LINUX_")}
        proc = subprocess.run(
            ["bash", "-c", 'tart() { [ "$*" = "run --help" ] || return 99; '
             'printf "%s\\n" "  --no-graphics" "  --no-audio"; }; '
             'source "$1"; tartci_linux_tart_run_options /cache/ccache-linux',
             "test", str(ISOLATION)],
            env={**clean, **env}, capture_output=True, text=True, check=True)
        return proc.stdout.split()

    def test_isolated_lane_boots_softnet_with_no_host_mount(self) -> None:
        """C1/C2: no --dir at all; Softnet blocks guest-to-guest and LAN."""
        self.assertEqual(self.run_options(STRICT_ENV), ["--no-audio", "--net-softnet"])
        self.assertEqual(self.run_options({}), ["--no-audio", "--dir=ccache:/cache/ccache-linux"])

    def test_smoke_requires_the_isolated_lane(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "bin").mkdir()
            for tool in ("tart", "ghapp", "ssh"):
                write_exe(root / "bin" / tool, f'echo "{tool} $*" >> "{root}/calls.log"\n')
            env = {"HOME": str(root), "PATH": f"{root}/bin:/usr/bin:/bin",
                   "TART_HOME": str(root / "vms"), "TARTCI_GH_CLI": "ghapp"}
            proc = subprocess.run(["bash", str(RUNNER), "--smoke"], env=env, cwd=root,
                                  capture_output=True, text=True, timeout=60, check=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("--smoke proves an isolated lane", proc.stderr)
            self.assertFalse((root / "calls.log").exists())

    def test_supervisor_refuses_to_start_without_the_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "bin").mkdir()
            for tool in ("tart", "ghapp", "ssh"):
                write_exe(root / "bin" / tool, f'echo "{tool} $*" >> "{root}/calls.log"\n')
            env = {"HOME": str(root), "PATH": f"{root}/bin:/usr/bin:/bin",
                   "TART_HOME": str(root / "vms"), "TARTCI_GH_CLI": "ghapp",
                   "TARTCI_RUNNER_LABELS": LANE_LABELS, "TARTCI_RUNNER_WORKFLOW_NAME": "ci",
                   **STRICT_ENV, "TARTCI_LINUX_HOST_CACHE": "1"}
            proc = subprocess.run(["bash", str(RUNNER), "--once"], env=env, cwd=root,
                                  capture_output=True, text=True, timeout=60, check=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("invalid Linux lane isolation configuration", proc.stderr)
            self.assertFalse((root / "calls.log").exists(), "nothing may run before the check")


class QueueDemandTests(unittest.TestCase):
    def scan(self, **settings: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_exe(root / "tart", "exit 1\n")
            write_exe(root / "fake-gh", f"""\
                case "$2" in
                  rate_limit)
                    echo '{{"resources":{{"core":{{"limit":5000,"remaining":4999}}}}}}' ;;
                  */actions/workflows\\?*)
                    echo '{{"total_count":2,"workflows":[{{"id":412736730,"name":"ci"}},{{"id":412741997,"name":"Review verdict"}}]}}' ;;
                  */workflows/412736730/runs\\?status=queued\\&*)
                    echo '{{"total_count":1,"workflow_runs":[{{"id":50696280636,"name":"ci","status":"queued","event":"pull_request"}}]}}' ;;
                  */actions/runs\\?status=queued\\&*)
                    echo '{{"total_count":3,"workflow_runs":[{{"id":50714099864,"name":"Review verdict","status":"queued","event":"issue_comment"}},{{"id":50696280636,"name":"ci","status":"queued","event":"pull_request"}},{{"id":9,"name":"Review verdict trigger","status":"queued","event":"issue_comment"}}]}}' ;;
                  */runs\\?status=*) echo '{{"total_count":0,"workflow_runs":[]}}' ;;
                  */runs/50696280636/jobs\\?*)
                    echo '{{"total_count":1,"jobs":[{{"id":156435564235,"name":"python-39","status":"queued","labels":{json.dumps(LANE_LABELS.split(","))}}}]}}' ;;
                  */runs/50714099864/jobs\\?*)
                    echo '{{"total_count":1,"jobs":[{{"id":156491101287,"name":"review-verdict","status":"queued","labels":{json.dumps(LANE_LABELS.split(","))}}}]}}' ;;
                  *) exit 1 ;;
                esac
            """)
            # Run the supervisor's scan without entering the VM loop.
            startup, separator, _ = RUNNER.read_text().partition("\nrun_one(){")
            self.assertTrue(separator)
            env = {"HOME": temp, "PATH": f"{temp}:{Path(sys.executable).parent}:/usr/bin:/bin",
                   "TART_HOME": str(root / "vms"), "TARTCI_GH_CLI": "fake-gh",
                   "TARTCI_RUNNER_REPO": "danielraffel/fleet-handbook",
                   "TARTCI_RUNNER_LABELS": LANE_LABELS, "TARTCI_QUEUE_STAGGER_MAX_SECS": "0",
                   **settings}
            return subprocess.run(["bash", "-c", startup + "\nqueued_work", str(RUNNER)],
                                  env=env, cwd=root, capture_output=True, text=True, timeout=30)

    def test_plural_counts_queued_jobs_in_both_workflows(self) -> None:
        proc = self.scan(TARTCI_RUNNER_WORKFLOW_NAME="ci",
                         TARTCI_RUNNER_WORKFLOW_NAMES="ci\nReview verdict")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "2", proc.stderr)

    def test_singular_counts_queued_jobs_in_one_workflow(self) -> None:
        proc = self.scan(TARTCI_RUNNER_WORKFLOW_NAME="ci")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "1", proc.stderr)


def lib_call(script: str, env: dict | None = None, stdin: str | None = None) -> subprocess.CompletedProcess:
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("TARTCI_LINUX_", "TARTCI_SOFTNET"))}
    return subprocess.run(["bash", "-c", f"source {MONITOR}; source {ISOLATION}; {script}"],
                          env={**clean, **(env or {})}, input=stdin, capture_output=True,
                          text=True, timeout=120, check=False)


class ListenerLogCapTests(unittest.TestCase):
    """T1: a job writing endlessly to the listener cannot fill the host disk."""

    def test_capped_writer_keeps_the_cap_and_drains_without_sigpipe(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "runner-output.log"
            proc = lib_call(
                f"head -c 104857600 /dev/zero | tartci_linux_capped_writer {out} 1048576; "
                'echo "rc=${PIPESTATUS[0]},${PIPESTATUS[1]}"')
            self.assertIn("rc=0,0", proc.stdout, proc.stderr)
            self.assertEqual(out.stat().st_size, 1048576)

    def test_assignment_is_seen_through_the_writer_while_the_job_runs(self) -> None:
        """R1: the monitor must see "Running job:" promptly, not at job end."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            script = root / "harness.sh"
            script.write_text(textwrap.dedent(f"""\
                #!/usr/bin/env bash
                set -u
                source {MONITOR}; source {ISOLATION}
                cleanup() {{ :; }}
                assigned() {{ date +%s > "$TEST_ROOT/assigned_at"; }}
                ( echo 'Running job: tests'; sleep 4; date +%s > "$TEST_ROOT/finished_at" ) \
                  > >(tartci_linux_capped_writer "$TEST_ROOT/runner.log" 16777216) 2>&1 &
                pid=$!
                tartci_monitor_runner_assignment "$pid" "$TEST_ROOT/runner.log" 60 cleanup 0.2 assigned
                """))
            proc = subprocess.run(["bash", str(script)], env={**os.environ, "TEST_ROOT": str(root)},
                                  capture_output=True, text=True, timeout=30, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((root / "assigned_at").exists(), proc.stderr)
            assigned = int((root / "assigned_at").read_text())
            finished = int((root / "finished_at").read_text())
            self.assertLessEqual(assigned, finished - 2,
                                 "assignment was only seen when the job ended")

    def test_runner_caps_the_listener_log_and_its_copy(self) -> None:
        text = RUNNER.read_text()
        self.assertIn('tartci_linux_capped_writer "$logdir/runner-output.log" "$MAX_LOG_BYTES"', text)
        self.assertIn('tail -c 262144 "$logdir/runner-output.log"', text)
        self.assertNotIn('>"$logdir/runner-output.log" 2>&1 &', text)


class SupervisorHeartbeatTests(unittest.TestCase):
    """A Linux supervisor remains observable while VM admission waits."""

    def test_lease_wait_and_pool_off_paths_refresh_a_persistent_heartbeat(self) -> None:
        text = RUNNER.read_text()
        start = text.index("linux_heartbeat(){")
        body = text[start:text.index("\n\n", start)]
        self.assertIn('persistent "$LINUX_HEARTBEAT_STATE_DIR"', body)
        self.assertIn('LINUX_HEARTBEAT_RUNNER', body)
        loop = text[text.index("while true; do", text.index("if [ \"$LOOP\" = 1 ]")):]
        self.assertIn("linux_heartbeat pool-off", loop)
        self.assertIn("linux_heartbeat waiting-lease", loop)
        self.assertIn("linux_heartbeat waiting", loop)

    def test_a_running_job_keeps_the_persistent_heartbeat_fresh(self) -> None:
        text = RUNNER.read_text()
        loop = text[text.index("while true; do", text.index("if [ \"$LOOP\" = 1 ]")):]
        start = loop.index("linux_job_keepalive_start")
        run = loop.index('run_one "$i"')
        stop = loop.index("linux_job_keepalive_stop", run)
        self.assertLess(start, run)
        self.assertLess(run, stop)
        # A finished job leaves a current idle heartbeat, not the last stale one.
        self.assertIn("linux_heartbeat waiting", loop[loop.index('if run_one "$i"'):])
        self.assertEqual(heartbeat_phases.classify("job-active"), heartbeat_phases.BUSY)
        body = text[text.index("linux_job_keepalive_start(){"):text.index("MAX_JOB_SECS=")]
        self.assertIn("linux_heartbeat job-active", body)
        self.assertIn('kill -0 "$owner"', body)

    def test_only_the_loop_supervisor_writes_the_startup_heartbeat(self) -> None:
        # One-shot, smoke and early-failure exits must not leave a persistent
        # heartbeat: the EXIT cleanup only removes per-VM state.
        text = RUNNER.read_text()
        call = 'linux_heartbeat waiting || die "failed to write Linux supervisor heartbeat"'
        self.assertEqual(text.count(call), 1)
        loop_at = text.index('if [ "$LOOP" = 1 ]; then')
        else_at = text.index("\nelse\n", loop_at)
        self.assertTrue(loop_at < text.index(call) < else_at,
                        "startup heartbeat must sit inside the LOOP branch only")
        # Every validation that can die early runs before the heartbeat.
        self.assertLess(text.index("invalid Linux lane isolation configuration"), text.index(call))
        self.assertLess(text.index("golden checks need the supervisor public key"), text.index(call))
        # The one-shot/smoke branch never writes one.
        oneshot = text[else_at:]
        self.assertNotIn("linux_heartbeat", oneshot)

    def test_a_probe_turn_is_handed_back_when_no_runner_launches(self) -> None:
        # r19-f1: the loop is granted a breaker probe before it looks at demand.
        # Every branch that launches nothing must cancel it, or the lane
        # refreshes the grant forever while the other lanes back off.
        text = RUNNER.read_text()
        loop = text[text.index("while true; do", text.index('if [ "$LOOP" = 1 ]')):]
        for reason in ("pool_off", "scan_blind", "pre_launch", "host_saturated", "no_demand"):
            self.assertIn(f"linux_runner_breaker_cancel {reason}", loop)
        self.assertIn("LINUX_RUNNER_LAUNCHED=1", text)
        # The one-shot entrypoint and every exit go through the cleanup trap.
        discard = text[text.index("discard_current_linux_vm(){"):]
        self.assertIn("linux_runner_breaker_cancel pre_launch",
                      discard[:discard.index("tartci_pool_lock_release")])
        self.assertIn("trap discard_current_linux_vm EXIT", text)

        import runner_breaker as rb

        def probe_holder(launched: str) -> object:
            with tempfile.TemporaryDirectory() as raw:
                tmp = Path(raw)
                old = os.environ.get("TARTCI_RUNNER_BREAKER_DIR")
                os.environ["TARTCI_RUNNER_BREAKER_DIR"] = str(tmp / "b")
                self.addCleanup(lambda: os.environ.pop("TARTCI_RUNNER_BREAKER_DIR", None)
                                if old is None else os.environ.__setitem__(
                                    "TARTCI_RUNNER_BREAKER_DIR", old))
                base = time.time() - 100000
                for at in (0, 400, 800):
                    rb.record("never_connected", "lane-a", "vm", None, now=base + at)
                self.assertEqual(rb.check("tart-linux-1")["action"], "probe")
                start = text.index("linux_runner_breaker_call(){")
                cstart = text.index("linux_runner_breaker_cancel(){")
                script = (
                    f"LINUX_RUNNER_BREAKER_DIR={tmp / 'b'}\n"
                    f"LINUX_RUNNER_BREAKER_SCRIPT={ROOT / 'scripts/runner_breaker.py'}\n"
                    f"{text[start:text.index(chr(10) + '}' + chr(10), start) + 3]}\n"
                    f"{text[cstart:text.index(chr(10) + '}' + chr(10), cstart) + 3]}\n"
                    f"LINUX_RUNNER_LAUNCHED={launched}\nTARTCI_QUEUE_LANE_ID=tart-linux-1\n"
                    "linux_runner_breaker_cancel no_demand\n")
                subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True)
                return rb.read_state().get("probe")

        self.assertIsNone(probe_holder("0"), "no runner launched: the probe turn is released")
        self.assertIsNotNone(probe_holder("1"), "a launched runner keeps its probe until it reports")

    def test_linux_lane_state_uses_the_configured_lane_directory(self) -> None:
        state = ROOT / "providers/common/vm-state.lib.sh"
        self.assertIn(
            'tart-linux) printf \'%s\' "${TARTCI_LINUX_STATE_DIR:-${TARTCI_STATE_DIR:-',
            state.read_text(),
        )


class GuestHostKeyTests(unittest.TestCase):
    """T4/R2: the guest's fresh host key comes through the guest agent, and ssh
    refuses any other key."""

    def write(self, line: str) -> tuple[subprocess.CompletedProcess, Path]:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        out = Path(temp.name) / "known_hosts"
        return lib_call(f"tartci_linux_write_vm_known_hosts {out} \"$KEY\"", {"KEY": line}), out

    def test_one_ed25519_key_is_written_under_the_alias(self) -> None:
        proc, out = self.write("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGuestKey root@guest")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(out.read_text(),
                         "tartci-linux-guest ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGuestKey\n")
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)

    def test_anything_else_is_refused(self) -> None:
        for line in ("", "ssh-rsa AAAAB3NzaC1yc2E x", "ssh-ed25519 not-base64!",
                     "@cert-authority * ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIx"):
            with self.subTest(line=line):
                proc, out = self.write(line)
                self.assertEqual(proc.returncode, 1)
                self.assertFalse(out.exists())

    def test_pinned_options(self) -> None:
        options = lib_call("tartci_linux_pinned_ssh_options /x/known_hosts").stdout.split("\n")
        for option in ("StrictHostKeyChecking=yes", "UserKnownHostsFile=/x/known_hosts",
                       "HostKeyAlias=tartci-linux-guest", "UpdateHostKeys=no",
                       "GlobalKnownHostsFile=/dev/null"):
            self.assertIn(option, options)

    @unittest.skipUnless(Path("/etc/ssh/ssh_host_ed25519_key.pub").exists(), "needs a local sshd key")
    def test_a_server_presenting_another_key_is_refused(self) -> None:
        """The mismatch path, against this host's own sshd on 127.0.0.1."""
        import socket
        try:
            socket.create_connection(("127.0.0.1", 22), timeout=2).close()
        except OSError:
            self.skipTest("no local sshd")
        real = Path("/etc/ssh/ssh_host_ed25519_key.pub").read_text().strip()
        with tempfile.TemporaryDirectory() as temp:
            other = Path(temp) / "other"
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(other)], check=True)
            results = {}
            for name, line in (("real", real), ("other", (Path(f"{other}.pub")).read_text().strip())):
                kh = Path(temp) / f"{name}.known_hosts"
                self.assertEqual(lib_call(f"tartci_linux_write_vm_known_hosts {kh} \"$KEY\"",
                                          {"KEY": line}).returncode, 0)
                options = lib_call(f"tartci_linux_pinned_ssh_options {kh}").stdout.split()
                results[name] = subprocess.run(
                    ["ssh", "-v", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                     *options, "-o", "PreferredAuthentications=none", "-o", "PubkeyAuthentication=no",
                     "127.0.0.1", "true"], capture_output=True, text=True, timeout=30, check=False,
                    stdin=subprocess.DEVNULL)
            self.assertIn("Authentications that can continue", results["real"].stderr)
            self.assertIn("Host key verification failed", results["other"].stderr)
            self.assertNotIn("Authentications that can continue", results["other"].stderr)

    def test_the_key_is_pinned_through_the_guest_agent_before_any_ssh(self) -> None:
        text = RUNNER.read_text()
        self.assertIn('tart exec "$vm" cat /etc/ssh/ssh_host_ed25519_key.pub', text)
        self.assertIn("ssh-keygen -A", text)
        start = text.index("run_one(){")
        body = text[start:text.index("\ni=0\n", start)]
        self.assertLess(body.index("isolated_pin_guest_host_key"), body.index("ssh -n"))
        self.assertIn('SSH_OPTS=(${SSH_DENY_OPTS[@]+"${SSH_DENY_OPTS[@]}"})', body)
        self.assertIn("UserKnownHostsFile=/dev/null", text)

    def test_the_golden_gets_its_own_host_keys_at_bake(self) -> None:
        text = (ROOT / "providers/tart-linux/provision.sh").read_text()
        self.assertIn("sudo rm -f /etc/ssh/ssh_host_*_key /etc/ssh/ssh_host_*_key.pub", text)
        self.assertIn("sudo ssh-keygen -A", text)


class LiveSshdProofTests(unittest.TestCase):
    """T5: the running sshd must offer publickey only, proved from the host."""

    def offers(self, text: str) -> int:
        return lib_call("tartci_linux_offers_publickey_only", stdin=text).returncode

    def test_publickey_only_passes(self) -> None:
        self.assertEqual(self.offers("debug1: Authentications that can continue: publickey\n"), 0)

    def test_password_or_silence_fails(self) -> None:
        self.assertEqual(self.offers(
            "debug1: Authentications that can continue: publickey,password\n"), 1)
        self.assertEqual(self.offers(
            "debug1: Authentications that can continue: publickey,keyboard-interactive\n"), 1)
        self.assertEqual(self.offers("Host key verification failed.\n"), 1)


class SoftnetPreflightTests(unittest.TestCase):
    """T6: Softnet must be a root-owned setuid copy outside Homebrew."""

    def preflight(self, env: dict) -> subprocess.CompletedProcess:
        return lib_call("tartci_linux_softnet_preflight",
                        {"TARTCI_SOFTNET_SHA256": SOFTNET_SHA256, **env})

    def test_refuses_unset_homebrew_and_user_owned(self) -> None:
        self.assertEqual(self.preflight({}).returncode, 1)
        self.assertEqual(self.preflight({"TARTCI_SOFTNET_BIN": "/opt/homebrew/bin/softnet"}).returncode, 1)
        with tempfile.TemporaryDirectory() as temp:
            fake = Path(temp) / "softnet"
            write_exe(fake, "exit 0\n")
            proc = self.preflight({"TARTCI_SOFTNET_BIN": str(fake), "PATH": f"{temp}:/usr/bin:/bin"})
            self.assertEqual(proc.returncode, 1)
            self.assertIn("not root", proc.stdout)

    def test_refuses_a_softnet_that_is_not_first_on_path(self) -> None:
        proc = self.preflight({"TARTCI_SOFTNET_BIN": "/usr/local/libexec/tartci-softnet/softnet",
                               "PATH": "/usr/bin:/bin"})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("first softnet on PATH", proc.stdout)

    def test_root_setuid_check(self) -> None:
        if os.uname().sysname != "Darwin":
            self.skipTest("uses macOS's setuid /usr/bin/sudo")
        self.assertEqual(lib_call("_tartci_linux_root_setuid_file /usr/bin/sudo").returncode, 0)
        self.assertEqual(lib_call("_tartci_linux_root_setuid_file /usr/bin/true").returncode, 1)

    def test_refuses_without_an_expected_hash(self) -> None:
        proc = lib_call("tartci_linux_softnet_preflight",
                        {"TARTCI_SOFTNET_BIN": "/usr/local/libexec/tartci-softnet/softnet"})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("TARTCI_SOFTNET_SHA256", proc.stdout)

    def test_hash_comparison(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            f = Path(temp) / "bin"
            f.write_bytes(b"softnet 0.23.0\n")
            import hashlib
            good = hashlib.sha256(f.read_bytes()).hexdigest()
            self.assertEqual(lib_call(f"_tartci_linux_sha256_is {f} {good}").returncode, 0)
            self.assertEqual(lib_call(f"_tartci_linux_sha256_is {f} {SOFTNET_SHA256}").returncode, 1)

    def test_preflight_checks_the_hash_after_ownership(self) -> None:
        text = ISOLATION.read_text()
        start = text.index("tartci_linux_softnet_preflight() {")
        body = text[start:text.index("\n}\n", start)]
        self.assertLess(body.index("_tartci_linux_root_setuid_file"), body.index("_tartci_linux_sha256_is"))

    def test_supervisor_runs_the_preflight_at_start(self) -> None:
        text = RUNNER.read_text()
        self.assertIn('die "Softnet cannot run as root for this lane: $softnet_problem"', text)


class ServeProviderGuardTests(unittest.TestCase):
    def test_serve_refuses_a_lane_of_another_provider(self) -> None:
        """An older launcher asks for `serve macos`; a Linux lane must not run
        as a macOS lane (which would take a macOS gate slot)."""
        with tempfile.TemporaryDirectory() as temp:
            proc = subprocess.run(
                ["bash", str(ROOT / "tartci"), "serve", "macos", "--once"],
                env={"HOME": temp, "PATH": "/usr/bin:/bin", "TARTCI_LAUNCH_PROVIDER": "linux"},
                cwd=temp, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(proc.returncode, 78, proc.stderr)
        self.assertIn("refusing 'serve macos'", proc.stderr)


class RunnerOrderingTests(unittest.TestCase):
    """Hardening and golden checks run before the JIT mint; the host cache
    steps run only when the host cache is on."""

    def setUp(self) -> None:
        self.text = RUNNER.read_text()
        start = self.text.index("run_one(){")
        self.body = self.text[start:self.text.index("\ni=0\n", start)]

    def test_guest_checks_precede_registration(self) -> None:
        mint = self.body.index("generate-jitconfig")
        self.assertLess(self.body.index("tartci_linux_offers_publickey_only"), mint)
        self.assertLess(self.body.index('if [ "$SMOKE" = 1 ]'), mint)
        self.assertLess(self.body.index("guest-harden.sh"), mint)
        self.assertLess(self.body.index("golden-checks.sh"), mint)
        self.assertLess(self.body.index("guest_harden_failed"), mint)
        self.assertLess(self.body.index("golden_check_failed"), mint)

    def test_host_cache_steps_are_guarded(self) -> None:
        for needle in ('tartci_prepare_disk_root "$CACHE_ROOT/ccache-linux"',
                       "prepare-ccache.sh", "virtiofs"):
            with self.subTest(needle=needle):
                at = self.body.index(needle)
                guard = self.body.rfind("if tartci_linux_host_cache_enabled; then", 0, at)
                self.assertGreater(guard, 0, needle)
                self.assertNotIn("\n  fi\n", self.body[guard:at])
        self.assertNotIn("--dir=", self.body)

    def test_max_job_is_passed_to_the_monitor(self) -> None:
        self.assertIn('linux_runner_authoritatively_busy "$MAX_JOB_SECS"', self.body)

    def test_isolated_lane_drops_host_ssh_config_and_agent(self) -> None:
        for option in ("-F /dev/null", "IdentityAgent=none", "ForwardAgent=no"):
            self.assertIn(option, self.text)
        self.assertIn("unset SSH_AUTH_SOCK", self.text)


class GuestScriptTests(unittest.TestCase):
    def fake_guest(self, root: Path, *, sshd_t: str, passwd_status: str, reload_rc: int = 0) -> dict:
        bin_dir = root / "bin"
        bin_dir.mkdir(exist_ok=True)
        write_exe(bin_dir / "sudo", '[ "$1" = -n ] && shift\nexec "$@"\n')
        write_exe(bin_dir / "install", "exit 0\n")
        write_exe(bin_dir / "chmod", "exit 0\n")
        write_exe(bin_dir / "systemctl", f"exit {reload_rc}\n")
        write_exe(bin_dir / "tee", f'cat > "{root}/dropin"\n')
        write_exe(bin_dir / "sshd", f"printf '%s\\n' {' '.join(repr(x) for x in sshd_t.splitlines())}\n")
        write_exe(bin_dir / "passwd",
                  f'[ "$1" = -S ] && echo "admin {passwd_status} 2026-01-01 0 99999 7 -1"; exit 0\n')
        write_exe(bin_dir / "id", "echo admin\n")
        return {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(root)}

    GOOD_SSHD = "passwordauthentication no\nkbdinteractiveauthentication no\npermitrootlogin no"

    def harden(self, **kwargs) -> subprocess.CompletedProcess:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = self.fake_guest(Path(temp.name), **kwargs)
        return subprocess.run(["bash", str(HARDEN)], env=env, capture_output=True, text=True,
                              timeout=30, check=False)

    def test_harden_proves_key_only_login(self) -> None:
        proc = self.harden(sshd_t=self.GOOD_SSHD, passwd_status="L")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_harden_fails_when_the_sshd_reload_fails(self) -> None:
        proc = self.harden(sshd_t=self.GOOD_SSHD, passwd_status="L", reload_rc=1)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("reload failed", proc.stdout)

    def test_harden_fails_when_password_login_survives(self) -> None:
        proc = self.harden(sshd_t=self.GOOD_SSHD.replace("passwordauthentication no",
                                                         "passwordauthentication yes"),
                           passwd_status="L")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FAIL sshd", proc.stdout)
        proc = self.harden(sshd_t=self.GOOD_SSHD, passwd_status="P")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FAIL password", proc.stdout)

    def golden(self, mutate=None) -> subprocess.CompletedProcess:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        home = root / "home"
        (home / "actions-runner/bin").mkdir(parents=True)
        (home / ".ssh").mkdir()
        (home / ".ssh/authorized_keys").write_text("# baked\nssh-ed25519 AAAAsupervisor host\n")
        bin_dir = root / "bin"
        bin_dir.mkdir()
        # PATH is this directory alone, so a host jq or gh cannot pass a check.
        for tool in ("awk", "tr", "bash", "grep", "sed"):
            (bin_dir / tool).symlink_to(next(
                str(Path(d) / tool) for d in ("/usr/bin", "/bin") if (Path(d) / tool).exists()))
        for tool in ("jq", "gh", "git", "usermod", "curl", "ssh-keygen", "shellcheck"):
            write_exe(bin_dir / tool, "exit 0\n")
        write_exe(bin_dir / "sudo", '[ "$1" = -n ] && shift\n[ "$#" -eq 1 ] && [ "$1" = true ] && exit 0\nexec "$@"\n')
        write_exe(bin_dir / "sshd", "echo 'authorizedkeysfile .ssh/authorized_keys .ssh/authorized_keys2'\n")
        write_exe(bin_dir / "id", "echo admin\n")
        write_exe(bin_dir / "python3", "echo 3.12.3\n")
        write_exe(bin_dir / "uname", "echo aarch64\n")
        write_exe(home / "actions-runner/bin/Runner.Listener", "echo 2.338.2\n")
        os_release = root / "os-release"
        os_release.write_text('ID=ubuntu\nVERSION_ID="24.04"\n')
        if mutate:
            mutate(root, home, bin_dir, os_release)
        env = {"PATH": str(bin_dir), "HOME": str(home),
               "TARTCI_GOLDEN_OS_RELEASE": str(os_release)}
        return subprocess.run(["/bin/bash", str(CHECKS), "fleet-ci", "2.333.0", "AAAAsupervisor"], env=env,
                              capture_output=True, text=True, timeout=30, check=False)

    def test_golden_checks_pass_on_a_complete_golden(self) -> None:
        proc = self.golden()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("FAIL", proc.stdout)

    def test_golden_checks_refuse_each_gap(self) -> None:
        def rm(name):
            return lambda root, home, bin_dir, osr: (bin_dir / name).unlink()
        cases = {
            "no gh": rm("gh"),
            "no jq": rm("jq"),
            "no curl": rm("curl"),
            "no ssh-keygen": rm("ssh-keygen"),
            "old python": lambda r, h, b, o: write_exe(b / "python3", "echo 3.10.12\n"),
            "old runner": lambda r, h, b, o: write_exe(
                h / "actions-runner/bin/Runner.Listener", "echo 2.320.0\n"),
            "not 24.04": lambda r, h, b, o: o.write_text('ID=ubuntu\nVERSION_ID="26.04"\n'),
            "registered runner": lambda r, h, b, o: (h / "actions-runner/.credentials").write_text("{}"),
            "ssh key": lambda r, h, b, o: (h / ".ssh/id_ed25519").write_text("KEY"),
            "gh token": lambda r, h, b, o: ((h / ".config/gh").mkdir(parents=True),
                                            (h / ".config/gh/hosts.yml").write_text("x")),
            "extra authorized key": lambda r, h, b, o: (h / ".ssh/authorized_keys").write_text(
                "ssh-ed25519 AAAAsupervisor host\nssh-ed25519 AAAAintruder x\n"),
            "other authorized key": lambda r, h, b, o: (h / ".ssh/authorized_keys").write_text(
                "ssh-ed25519 AAAAintruder x\n"),
            "key in authorized_keys2": lambda r, h, b, o: (h / ".ssh/authorized_keys2").write_text(
                "ssh-ed25519 AAAAintruder x\n"),
            "sshd -T unreadable": lambda r, h, b, o: write_exe(b / "sshd", "exit 1\n"),
        }
        for name, mutate in cases.items():
            with self.subTest(name=name):
                proc = self.golden(mutate)
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn("TARTCI_GOLDEN_CHECK FAIL", proc.stdout)


class ProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        try:
            import tomllib  # noqa: F401
        except ModuleNotFoundError:
            raise unittest.SkipTest("profiles need tomllib")
        import macos_fleet_lanes
        cls.m = macos_fleet_lanes

    def data(self) -> dict:
        return self.m.load(PROFILE)

    def check(self, data: dict) -> None:
        self.m.validate_linux_lanes(data)

    def test_repo_with_a_macos_lane_is_refused_even_when_allowlisted(self) -> None:
        data = copy.deepcopy(self.data())
        data["lane"][0]["repo"] = "danielraffel/fleet-handbook"
        with self.assertRaises(ValueError):
            self.check(data)

    def test_m5studio_lane_is_enabled_and_rendered(self) -> None:
        data = self.data()
        lane = data["linux_lane"][0]
        self.assertEqual(lane["repo"], "danielraffel/fleet-handbook")
        self.assertEqual(lane["workflows"], ["ci", "Review verdict", "publish pass manifest"])
        self.assertEqual(lane["labels"], LANE_LABELS.split(","))
        self.assertTrue(lane["enabled"])
        self.assertEqual(
            sorted(name for name in self.m.rendered_plists(data) if "linux-fleet" in name),
            ["com.danielraffel.tartci.tart-runner-linux-fleet.m5studio.fleet-handbook-ci.plist",
             "com.danielraffel.tartci.tart-runner-linux-fleet.m5studio.fleet-handbook-ci.slot2.plist"])

    def test_fleet_handbook_profiles_render_every_workflow(self) -> None:
        hosts = set()
        for profile in sorted((ROOT / "profiles").glob("*-macos-fleet.toml")):
            data = self.m.load(profile)
            for lane in data.get("linux_lane", []):
                if lane["id"] != "fleet-handbook-ci":
                    continue
                hosts.add(data["host"]["id"])
                with self.subTest(profile=profile.name):
                    env = self.m.linux_lane_plist(data, lane)["EnvironmentVariables"]
                    self.assertEqual(env.get("TARTCI_RUNNER_WORKFLOW_NAMES"), "ci\nReview verdict\npublish pass manifest")
                    self.assertNotIn("TARTCI_RUNNER_WORKFLOW_NAME", env)
        self.assertTrue({"m1", "studio", "m5", "m5studio"} <= hosts)

    def test_linux_lane_still_renders_the_singular_workflow(self) -> None:
        data = self.data()
        lane = data["linux_lane"][0]
        lane["workflow"] = lane.pop("workflows")[0]
        self.check(data)
        env = self.m.linux_lane_plist(data, lane)["EnvironmentVariables"]
        self.assertEqual(env["TARTCI_RUNNER_WORKFLOW_NAME"], "ci")
        self.assertNotIn("TARTCI_RUNNER_WORKFLOW_NAMES", env)

    def test_enabled_lane_renders_the_isolation_contract(self) -> None:
        data = self.data()
        data["linux_lane"][0]["enabled"] = True
        plists = {k: plistlib.loads(v) for k, v in self.m.rendered_plists(data).items()
                  if "linux-fleet" in k}
        # One plist per supervisor; every slot carries the same contract.
        self.assertEqual(len(plists), 2)
        for value in plists.values():
            env = value["EnvironmentVariables"]
            for key, expected in STRICT_ENV.items():
                self.assertEqual(env[key], expected, key)
            self.assertEqual(env["TARTCI_SOFTNET_SHA256"], SOFTNET_SHA256)
            self.assertEqual(env["TARTCI_SOFTNET_BIN"], "/usr/local/libexec/tartci-softnet/softnet")
            self.assertTrue(env["PATH"].startswith("/usr/local/libexec/tartci-softnet:"))
            self.assertEqual(env["TARTCI_LAUNCH_PROVIDER"], "linux")
            self.assertEqual(env["TARTCI_VM_LEASE_PRIORITY"], "vm")
            self.assertEqual(env["TARTCI_RUNNER_LABELS"], LANE_LABELS)
            self.assertEqual(env["TARTCI_RUNNER_WORKFLOW_NAMES"], "ci\nReview verdict\npublish pass manifest")
            self.assertEqual(env["TARTCI_RUNNER_REPO"], "danielraffel/fleet-handbook")
            self.assertNotIn("TARTCI_CI_CACHE", env)
            self.assertTrue(value["ProgramArguments"][0].endswith("tartci-launcher"))

    def test_the_profile_breaker_switch_reaches_the_linux_lane(self) -> None:
        for setting, expected in ((False, "0"), (None, None)):
            data = copy.deepcopy(self.data())
            data["linux_lane"][0]["enabled"] = True
            data["host"].pop("runner_breaker", None)
            if setting is not None:
                data["host"]["runner_breaker"] = setting
            envs = [plistlib.loads(v)["EnvironmentVariables"]
                    for k, v in self.m.rendered_plists(data).items() if "linux-fleet" in k]
            self.assertEqual(len(envs), 2)
            for env in envs:
                self.assertEqual(env.get("TARTCI_RUNNER_BREAKER"), expected)

    def test_schema_refuses_anything_wider(self) -> None:
        def mutated(**changes):
            data = copy.deepcopy(self.data())
            lane = data["linux_lane"][0]
            for key, value in changes.items():
                if value is KeyError:
                    lane.pop(key)
                else:
                    lane[key] = value
            return data
        cases = {
            "pulp label": mutated(labels=["self-hosted", "Linux", "ARM64", "pulp-build-linux"]),
            "macos lane label": mutated(labels=["self-hosted", "Linux", "ARM64", "spectr-build"]),
            "extra label": mutated(labels=LANE_LABELS.split(",") + ["more"]),
            "two workflows": mutated(workflow="ci,Review verdict", workflows=KeyError),
            "no workflow field": mutated(workflows=KeyError),
            "both workflow fields": mutated(workflow="ci"),
            "empty workflow list": mutated(workflows=[]),
            "multiline name": mutated(workflows=["ci\nReview verdict"]),
            "duplicate name": mutated(workflows=["ci", "ci"]),
            "big vm": mutated(vm_cores=4),
            "three vms": mutated(supervisors=3),
            "no max job": mutated(max_job_seconds=KeyError),
            "unbounded job": mutated(max_job_seconds=86400 * 5),
            "no alarm": mutated(queued_alarm_seconds=KeyError),
            "unknown key": mutated(host_cache=True),
            "priority key": mutated(priority="gate"),
            "bad checks": mutated(golden_checks="none"),
            "enabled string": mutated(enabled="yes"),
            "pulp label, other case": mutated(labels=["self-hosted", "Linux", "ARM64", "Pulp-Build"]),
            "macos label, other case": mutated(labels=["self-hosted", "Linux", "ARM64", "Spectr-Build"]),
            "repo not allowlisted": mutated(repo="danielraffel/other"),
            "repo with a macos lane": mutated(repo="Generous-Corp/pulp"),
            "registry golden": mutated(golden="ghcr.io/x/linux:latest"),
            "no budget": mutated(host_non_gate_cores=KeyError),
            "over budget": mutated(vm_cores=2, supervisors=2, host_non_gate_cores=3),
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    self.check(data)


class QueueAlarmTests(unittest.TestCase):
    LANE = {"host": "m5studio", "id": "fleet-handbook-ci", "repo": "o/r", "workflow": "ci",
            "enabled": True, "labels": LANE_LABELS.split(","), "queued_alarm_seconds": 1800}
    NOW = 1_800_000_000.0

    def setUp(self) -> None:
        self.alarm_mod = __import__("linux_lane_queue_alarm")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.sent: list = []
        self.alarm_mod.SHORT_READ_PAUSE_SECS = 0

    def stamp(self, age: float) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.NOW - age))

    def fake_run(self, jobs: list, fail: bool = False, total: int | None = None):
        def run(argv, **kwargs):
            if fail:
                return subprocess.CompletedProcess(argv, 1, "", "boom")
            path = argv[2]
            if "/jobs" in path:
                out = {"total_count": len(jobs), "jobs": jobs}
            elif "status=queued" in path:
                rows = [{"id": 7, "name": "ci"}, {"id": 8, "name": "other"}]
                out = {"total_count": total if total is not None else len(rows), "workflow_runs": rows}
            else:
                out = {"total_count": 0, "workflow_runs": []}
            return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")
        return run

    def alarm(self, jobs, *, fail=False, total=None, now=None, lane=None):
        return self.alarm_mod.alert_pass(
            now=self.NOW if now is None else now, lanes=[lane or self.LANE],
            run=self.fake_run(jobs, fail, total),
            notify=lambda state, key, text: self.sent.append((key, text)) or {"sent": True},
            state_dir=self.state)

    def job(self, age, labels=LANE_LABELS, status="queued", job_id=1):
        return {"id": job_id, "name": "tests", "status": status, "run_id": 7,
                "labels": labels.split(","), "created_at": self.stamp(age)}

    def test_unserved_job_past_the_threshold_alarms(self) -> None:
        out = self.alarm([self.job(2400), self.job(60, job_id=2)])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("m5studio/fleet-handbook-ci:unserved:1", self.sent[0][0])
        self.assertIn("nothing is serving it", self.sent[0][1])
        self.assertEqual(len(out["overdue"]["m5studio/fleet-handbook-ci unserved"]), 1)

    def test_a_burst_behind_running_jobs_waits_for_the_backlog_threshold(self) -> None:
        running = self.job(600, status="in_progress", job_id=9)
        self.alarm([self.job(2400), running])
        self.assertEqual(self.sent, [])
        self.alarm([self.job(6000), running], now=self.NOW + 400)
        self.assertEqual(self.sent, [], "a one-supervisor lane is busy for hours on a burst")
        self.alarm([self.job(30000), running], now=self.NOW + 800)
        self.assertEqual(len(self.sent), 1)
        self.assertIn(":backlog:", self.sent[0][0])

    def test_labels_match_case_insensitively(self) -> None:
        self.alarm([self.job(2400, labels="self-hosted,linux,arm64,FLEET-HANDBOOK-CI")])
        self.assertEqual(len(self.sent), 1)

    def test_young_running_or_foreign_jobs_do_not_alarm(self) -> None:
        self.alarm([self.job(600), self.job(4000, labels="ubuntu-latest")])
        self.assertEqual(self.sent, [])

    def test_a_disabled_lane_is_still_checked(self) -> None:
        self.alarm([self.job(2400)], lane=dict(self.LANE, enabled=False))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("DISABLED", self.sent[0][1])

    def test_alarm_checks_both_workflows(self) -> None:
        lane = dict(self.LANE, workflows=["ci", "Review verdict"])
        del lane["workflow"]
        self.assertTrue(self.alarm_mod._valid_lane(lane))
        run = self.fake_run([self.job(2400)])

        def both_workflows(argv, **kwargs):
            proc = run(argv, **kwargs)
            return subprocess.CompletedProcess(argv, proc.returncode,
                                               proc.stdout.replace('"other"', '"Review verdict"'))

        self.assertEqual(len(self.alarm_mod.lane_jobs(lane, both_workflows)), 2)

    def test_a_disabled_lane_with_an_enabled_sibling_does_not_alarm(self) -> None:
        enabled = dict(self.LANE, host="m5studio", workflows=["ci", "Review verdict"])
        del enabled["workflow"]
        disabled = dict(self.LANE, host="m1", enabled=False)
        out = self.alarm_mod.alert_pass(
            now=self.NOW, lanes=[disabled, enabled], run=self.fake_run([self.job(2400)]),
            notify=lambda state, key, text: self.sent.append((key, text)) or {"sent": True},
            state_dir=self.state)
        self.assertEqual([key.split(":")[0] for key, _ in self.sent], ["m5studio/fleet-handbook-ci"])
        self.assertNotIn("m1/fleet-handbook-ci unserved", out["overdue"])

    def test_disabled_lanes_alarm_when_no_host_serves_the_label(self) -> None:
        # Control: the same two lanes, none enabled, so the label is truly unserved.
        out = self.alarm_mod.alert_pass(
            now=self.NOW, lanes=[dict(self.LANE, host="m1", enabled=False),
                                 dict(self.LANE, host="m3", enabled=False)],
            run=self.fake_run([self.job(2400)]),
            notify=lambda state, key, text: self.sent.append((key, text)) or {"sent": True},
            state_dir=self.state)
        self.assertEqual(len(out["overdue"]), 2)

    def test_a_disabled_lane_for_a_different_label_is_not_covered_by_the_sibling(self) -> None:
        other = dict(self.LANE, host="m1", enabled=False, labels=["self-hosted", "Linux", "x"])
        self.assertEqual(len(self.alarm_mod.alarmed_lanes([self.LANE, other])), 2)

    def test_a_truncated_page_is_a_failed_read(self) -> None:
        out = self.alarm([self.job(2400)], total=500)
        self.assertIn("m5studio/fleet-handbook-ci", out["failed"])
        self.assertEqual(self.sent, [])

    def test_a_short_page_that_agrees_on_the_second_read_is_not_a_failure(self) -> None:
        reads = {"n": 0}
        base = self.fake_run([self.job(2400)])

        def flaky(argv, **kwargs):
            if "status=queued" in argv[2]:
                reads["n"] += 1
                rows = [{"id": 7, "name": "ci"}]
                total = 3 if reads["n"] == 1 else 1
                return subprocess.CompletedProcess(argv, 0, json.dumps(
                    {"total_count": total, "workflow_runs": rows}), "")
            return base(argv, **kwargs)

        out = self.alarm_mod.alert_pass(
            now=self.NOW, lanes=[self.LANE], run=flaky, sleep=lambda _: None,
            notify=lambda state, key, text: self.sent.append((key, text)) or {"sent": True},
            state_dir=self.state)
        self.assertEqual(out["failed"], {})
        self.assertEqual(len(self.sent), 1, "the overdue job is still reported")

    def test_a_short_page_that_never_agrees_is_a_failed_read_naming_the_counts(self) -> None:
        out = self.alarm([self.job(2400)], total=11)
        self.assertIn("short read: GitHub listed 2 of 11", out["failed"]["m5studio/fleet-handbook-ci"])

    def test_failures_alternating_with_good_passes_tell_the_owner_once_per_episode(self) -> None:
        # Fail every other pass for six hours: the window slides many times.
        for n in range(36):
            self.alarm([], fail=(n % 2 == 0), now=self.NOW + n * 600)
        blind = [key for key, text in self.sent if key.startswith("readfail:") and "BLIND" in text]
        self.assertGreaterEqual(len(blind), 1)
        self.assertEqual(len(set(blind)), 1, "one key for the whole episode")
        # A quiet window ends the episode; the next burst is a new one.
        later = self.NOW + 36 * 600 + 2 * self.alarm_mod.FAIL_WINDOW_SECS
        for n in range(3):
            self.alarm([], now=later + n * 400)
        for n in range(3):
            self.alarm([], fail=True, now=later + 3 * 400 + n * 400)
        keys = {key for key, _ in self.sent if key.startswith("readfail:")}
        self.assertEqual(len(keys), 2)

    def test_an_episode_does_not_outlive_a_gap_with_no_passes(self) -> None:
        for n in range(3):
            self.alarm([], fail=True, now=self.NOW + n * 400)
        first = {key for key, _ in self.sent if key.startswith("readfail:")}
        later = self.NOW + 3 * self.alarm_mod.FAIL_WINDOW_SECS
        for n in range(3):
            self.alarm([], fail=True, now=later + n * 400)
        both = {key for key, _ in self.sent if key.startswith("readfail:")}
        self.assertEqual(len(first), 1)
        self.assertEqual(len(both), 2, "the new burst is a new episode, not suppressed by the old key")

    def test_a_garbled_episode_start_in_the_stamp_does_not_stop_the_check(self) -> None:
        (self.state / self.alarm_mod.STATE_NAME).write_text(json.dumps(
            {"read_at": 0, "failures": 5, "failing_since": 1, "recent_failures": [self.NOW - 10],
             "episode_start": "soon"}))
        out = self.alarm([], fail=True)
        self.assertIn("consecutive_failures", out)

    def test_widely_spaced_failures_do_not_alarm(self) -> None:
        for n in range(4):
            self.alarm([], fail=True, now=self.NOW + n * 2 * self.alarm_mod.FAIL_WINDOW_SECS)
            self.alarm([], now=self.NOW + n * 2 * self.alarm_mod.FAIL_WINDOW_SECS + 400)
        self.assertEqual([k for k, _ in self.sent if k.startswith("readfail:")], [])

    def test_three_failed_passes_tell_the_owner_once(self) -> None:
        for n in range(5):
            out = self.alarm([], fail=True, now=self.NOW + n * 400)
        self.assertEqual(out["consecutive_failures"], 5)
        readfail = [key for key, _ in self.sent if key.startswith("readfail:")]
        # notify_once dedups by key; the key is stable for the episode.
        self.assertEqual(len(set(readfail)), 1)
        self.assertGreaterEqual(len(readfail), 1)
        self.alarm([], now=self.NOW + 5 * 400)
        self.assertEqual(json.loads((self.state / self.alarm_mod.STATE_NAME).read_text())["failures"], 0)

    def test_no_tomllib_is_a_warning(self) -> None:
        from unittest import mock
        with mock.patch.dict(sys.modules, {"tomllib": None}):
            out = self.alarm_mod.alert_pass(now=self.NOW, state_dir=self.state)
        self.assertIn("NOT checked", out["warn"])

    def test_reads_every_declared_lane_from_the_profiles(self) -> None:
        try:
            import tomllib  # noqa: F401
        except ModuleNotFoundError:
            self.skipTest("3.11-only: the alarm reads profiles with tomllib")
        lanes = self.alarm_mod.declared_lanes([PROFILE])
        self.assertEqual([(lane["host"], lane["id"], lane["enabled"]) for lane in lanes],
                         [("m5studio", "fleet-handbook-ci", True)])


if __name__ == "__main__":
    unittest.main()
