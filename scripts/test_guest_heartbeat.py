#!/usr/bin/env python3
"""A frozen guest is torn down at the heartbeat threshold, not the job timeout.

A guest that hangs mid-job can keep its ssh session open, so the listener
waited for JOB_TIMEOUT (7200 s) and held the slot for two hours. The guest
launcher now writes a TARTCI_GUEST_HEARTBEAT line every 30 s through that
session; the host tears the VM down once the log has been silent for
TARTCI_GUEST_HEARTBEAT_STALE_SECS. These tests run runner.sh's own listener
function against a fake ssh whose guest stops heartbeating.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parent))
import testing_support  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "providers" / "tart-macos" / "runner.sh"
GUEST = ROOT / "providers" / "tart-macos" / "guest-aqua-runner.sh"


def function(source: str, name: str) -> str:
    match = re.search(rf"^{name}\(\)\{{\n.*?^\}}$", source, re.MULTILINE | re.DOTALL)
    if match is None:
        raise AssertionError(f"missing function {name}")
    return match.group(0)


class Listener:
    def __init__(self, test: unittest.TestCase, guest_body: str,
                 probe: str = "unreachable", reattach_body: str = "exit 0\n") -> None:
        self.tmp = Path(tempfile.mkdtemp())
        test.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.events = self.tmp / "events"
        self.events.write_text("")
        ssh = self.bin / "ssh"
        # First call streams the JIT config (stdin); the second is the runner.
        # `probe` is the fresh-connection check: alive, dead or unreachable.
        probe_body = {"alive": "echo TARTCI_PROBE alive; exit 0\n",
                      "dead": "echo TARTCI_PROBE dead; exit 0\n",
                      "unreachable": "exit 255\n"}[probe]
        ssh.write_text("#!/bin/bash\ncase \"$*\" in *jit.cfg*) cat >/dev/null; exit 0;; esac\n"
                       f"case \"$*\" in *TARTCI_PROBE*) echo probe >>{str(self.events)!r}; {probe_body};; esac\n"
                       f"case \"$*\" in *'tail -n +1 -F'*) echo reattach >>{str(self.events)!r}; {reattach_body};; esac\n"
                       + guest_body)
        ssh.chmod(0o755)

    def run(self, stale: int | None, timeout: float = 60,
            env_stale: str | None = None, idle: int = 600, cap: int | None = None,
            prelude: str = "", job_timeout: int = 7200,
            stale_action: str | None = None) -> tuple[subprocess.CompletedProcess, float]:
        """`stale` sets the listener's threshold directly; None takes it from
        runner.sh's own top-level assignment and TARTCI_GUEST_HEARTBEAT_STALE_SECS."""
        source = RUNNER.read_text()
        if stale is None:
            start = source.index('GUEST_HEARTBEAT_STALE="${TARTCI_GUEST_HEARTBEAT_STALE_SECS')
            end = source.index("esac\n", start) + len("esac\n")
            threshold = source[start:end]
        else:
            threshold = f"GUEST_HEARTBEAT_STALE={stale}\n"
        script = (
            "set -uo pipefail\n"
            f"STATE_DIR={str(self.tmp)!r}\n"
            "SSH_OPTS=(-o BatchMode=yes); SSH_KEY_PRIV=/dev/null; VM_USER=admin\n"
            "TARTCI_GUEST_PROBE_TRIES=2; TARTCI_GUEST_PROBE_RETRY_SECS=0\n"
            f"ASSIGNMENT_V2_IDLE_RETARGET_SECS=0; IDLE_TIMEOUT={idle}; JOB_WARN=600; JOB_TIMEOUT={job_timeout}\n"
            + (f"LISTENER_STARTUP_CAP={cap}\n" if cap is not None else "")
            + threshold +
            "CCACHE_MAX_SIZE=1G; CCACHE_LAYER_GUEST_PREP=''; CCACHE_LAYER_GUEST_ENV=''\n"
            "GUEST_HTTP_PROXY=''; CURRENT_GUEST_CORES=''; CURRENT_GUEST_MEM_MB=''\n"
            "CURRENT_PIP_WHEELHOUSE=0; CURRENT_ARTIFACT_CACHE=0; GUEST_PIP_WHEELHOUSE=''; GUEST_ARTIFACT_CACHE=''\n"
            "CURRENT_RUN_ID=''; CURRENT_JOB_ID=''; CURRENT_JOB_CAPTURE_STATUS=''\n"
            "REPO=Generous-Corp/pulp; CURRENT_ASSIGNMENT_QUARANTINE=none\n"
            "CURRENT_JOB_RECEIPT='{\"kind\":\"active\",\"event\":\"merge_group\"}'\n"
            f"event(){{ echo \"$*\" >>{str(self.events)!r}; }}\n"
            "note(){ :; }; heartbeat(){ :; }; stop_current_aqua_runner(){ :; }\n"
            "tartci_pool_lock_handoff_to_listener(){ return 0; }\n"
            "capture_current_job(){ return 1; }; tartci_job_claim_release(){ :; }\n"
            # Stands in for the run-wide POST; the real one is driven against a
            # fake GitHub in tests/test_current_job_lifecycle.sh.
            f"cancel_current_run(){{ echo RUN_CANCEL_POSTED cancel >>{str(self.events)!r}; }}\n"
            "finalize_listener_receipt(){ :; }; tartci_lifecycle_mark(){ :; }; runner_version_note_deprecated(){ :; }\n"
            + prelude
            + function(source, "tartci_stale_action") + "\n"
            + function(source, "handle_stalled_assignment") + "\n"
            + function(source, "tartci_guest_silent_secs") + "\n"
            + function(source, "tartci_guest_fresh_probe") + "\n"
            + function(source, "tartci_guest_reattach_stream") + "\n"
            + function(source, "run_runner_until_done_unlayered") + "\n"
            "run_runner_until_done_unlayered vm1 192.0.2.1 jit 0; echo \"rc=$?\"\n"
        )
        env = {k: v for k, v in os.environ.items()
               if k not in ("TARTCI_GUEST_HEARTBEAT_STALE_SECS", "TARTCI_STALE_ACTION")}
        if stale_action is not None:
            env["TARTCI_STALE_ACTION"] = stale_action
        env["PATH"] = f"{self.bin}:{os.environ['PATH']}"
        if env_stale is not None:
            env["TARTCI_GUEST_HEARTBEAT_STALE_SECS"] = env_stale
        started = time.monotonic()
        result = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True,
                                env=env, timeout=timeout, check=False)
        return result, time.monotonic() - started

    def event_text(self) -> str:
        return self.events.read_text()


FROZEN = ("echo 'TARTCI_GUEST_HEARTBEAT 1'\n"
          "echo 'Running job: build'\n"
          "exec sleep 300\n")
# A healthy guest whose job outlives the job timeout.
ALIVE_LONG = ("echo 'Running job: build'\n"
              "for i in $(seq 1 120); do echo \"TARTCI_GUEST_HEARTBEAT $i\"; sleep 1; done\n"
              "exit 0\n")
ALIVE = ("echo 'Running job: build'\n"
         "for i in $(seq 1 12); do echo \"TARTCI_GUEST_HEARTBEAT $i\"; sleep 1; done\n"
         "exit 0\n")


class GuestHeartbeatTests(unittest.TestCase):
    def test_a_guest_that_stops_heartbeating_is_torn_down_at_the_threshold(self) -> None:
        listener = Listener(self, FROZEN)
        result, elapsed = listener.run(stale=3)
        self.assertIn("rc=124", result.stdout, result.stderr)
        # Threshold plus one 5 s poll, never the 2 h job timeout.
        self.assertLess(elapsed, 20)
        events = listener.event_text()
        self.assertIn("guest_heartbeat_stale", events)
        self.assertIn("assigned=1", events)
        self.assertIn("RUN_CANCEL_POSTED", events,
                      "by default (cancel-run) an assigned job's run is cancelled")
        self.assertNotIn("TARTCI_GUEST_HEARTBEAT", result.stderr, "heartbeats are not echoed")

    def test_stop_runner_tears_down_a_stalled_guest_and_posts_nothing(self) -> None:
        listener = Listener(self, FROZEN)
        result, elapsed = listener.run(stale=3, stale_action="stop-runner")
        self.assertIn("rc=124", result.stdout, result.stderr)
        self.assertLess(elapsed, 20)
        events = listener.event_text()
        self.assertIn("guest_heartbeat_stale", events)
        self.assertNotIn("RUN_CANCEL_POSTED", events, "stop-runner never cancels the run")
        self.assertIn("runner_stopped reason=guest_heartbeat_stale repo=Generous-Corp/pulp", events)
        self.assertIn("event_type=merge_group stale_action=stop-runner", events)

    def test_stop_runner_tears_down_a_timed_out_job_and_posts_nothing(self) -> None:
        listener = Listener(self, ALIVE_LONG)
        result, elapsed = listener.run(stale=600, job_timeout=2, stale_action="stop-runner")
        self.assertIn("rc=124", result.stdout, result.stderr)
        # No 60 s wait for a cancel to land: the runner is killed at once.
        self.assertLess(elapsed, 20)
        events = listener.event_text()
        self.assertIn("job_timeout", events)
        self.assertNotIn("RUN_CANCEL_POSTED", events, "stop-runner never cancels the run")
        self.assertIn("runner_stopped reason=job_timeout", events)
        # scripts/job_limit_alarm.py builds its message from these fields.
        self.assertRegex(events, r"job_timeout .*elapsed_s=\d+ limit_s=2 repo=Generous-Corp/pulp")

    def test_a_timed_out_job_cancels_its_run_by_default(self) -> None:
        listener = Listener(self, ALIVE_LONG)
        result, _ = listener.run(stale=600, job_timeout=2, timeout=120)
        self.assertIn("rc=124", result.stdout, result.stderr)
        events = listener.event_text()
        self.assertIn("RUN_CANCEL_POSTED", events)
        self.assertNotIn("runner_stopped", events)

    def test_the_rendered_threshold_reaches_the_listener(self) -> None:
        # The profile renders TARTCI_GUEST_HEARTBEAT_STALE_SECS; a listener
        # that ignored it would wait the 600 s default and outlive this test.
        listener = Listener(self, FROZEN)
        result, elapsed = listener.run(stale=None, env_stale="4", timeout=40)
        self.assertIn("rc=124", result.stdout, result.stderr)
        self.assertLess(elapsed, 20)
        self.assertIn("stale_after=4s", listener.event_text())

    def test_a_malformed_threshold_falls_back_to_the_default(self) -> None:
        source = RUNNER.read_text()
        self.assertIn('case "$GUEST_HEARTBEAT_STALE" in \'\'|*[!0-9]*|0) GUEST_HEARTBEAT_STALE=600', source)

    def test_a_guest_that_keeps_heartbeating_is_left_alone(self) -> None:
        # Control, same instrument and threshold: only the guest's beats differ.
        listener = Listener(self, ALIVE)
        result, _ = listener.run(stale=3)
        self.assertIn("rc=0", result.stdout, result.stderr)
        self.assertNotIn("guest_heartbeat_stale", listener.event_text())

    def test_no_heartbeat_yet_is_not_a_frozen_guest(self) -> None:
        # Before the guest launcher's first beat (an old guest, or still
        # booting the runner) silence proves nothing; idle/job timeouts apply.
        listener = Listener(self, "echo 'starting'\nsleep 9\nexit 0\n")
        result, _ = listener.run(stale=3)
        self.assertIn("rc=0", result.stdout, result.stderr)
        self.assertNotIn("guest_heartbeat_stale", listener.event_text())


class SshSessionDropTests(unittest.TestCase):
    """The listener ssh can drop while the guest keeps working (m1)."""

    def test_ssh_options_keep_sessions_alive(self) -> None:
        for path in (RUNNER, ROOT / "providers" / "tart-macos" / "run.sh"):
            line = next(l for l in path.read_text().splitlines() if l.startswith("SSH_OPTS=("))
            for opt in ("ServerAliveInterval=15", "ServerAliveCountMax=4", "TCPKeepAlive=yes"):
                self.assertIn(opt, line, path.name)

    def test_listener_and_probe_use_the_keepalive_options(self) -> None:
        source = RUNNER.read_text()
        for name in ("run_runner_until_done_unlayered", "tartci_guest_fresh_probe",
                     "tartci_guest_reattach_stream"):
            self.assertIn('${SSH_OPTS[@]+"${SSH_OPTS[@]}"}', function(source, name), name)

    def test_stale_stream_with_a_live_guest_is_reattached_not_acted_on(self) -> None:
        # Stream goes silent (and stays open), the fresh check shows the job runs.
        listener = Listener(self, FROZEN, probe="alive", reattach_body="echo 'TARTCI_GUEST_HEARTBEAT 2'; exit 0\n")
        result, _ = listener.run(stale=3)
        events = listener.event_text()
        self.assertIn("heartbeat_ssh_reconnected", events, result.stderr)
        self.assertIn("reattach", events)
        self.assertNotIn("guest_heartbeat_stale", events)
        self.assertNotIn("cancel", events)
        self.assertIn("rc=0", result.stdout, result.stderr)

    def test_stale_stream_with_a_dead_guest_acts_as_before(self) -> None:
        for probe in ("dead", "unreachable"):
            with self.subTest(probe=probe):
                listener = Listener(self, FROZEN, probe=probe)
                result, _ = listener.run(stale=3)
                events = listener.event_text()
                self.assertIn("guest_heartbeat_stale", events, result.stderr)
                self.assertIn(f"probe={probe}", events)
                self.assertIn("cancel", events)
                self.assertNotIn("heartbeat_ssh_reconnected", events)
                self.assertIn("rc=124", result.stdout, result.stderr)

    def test_a_dropped_session_with_a_live_guest_is_reattached(self) -> None:
        # ssh dies with 255 after a beat; the guest is fine.
        dropped = "echo 'TARTCI_GUEST_HEARTBEAT 1'; echo 'Running job: build'; exit 255\n"
        listener = Listener(self, dropped, probe="alive", reattach_body="echo 'TARTCI_GUEST_HEARTBEAT 2'; exit 0\n")
        result, _ = listener.run(stale=60)
        events = listener.event_text()
        self.assertIn("heartbeat_ssh_reconnected", events, result.stderr)
        self.assertIn("stream_died=1", events)
        self.assertIn("rc=0", result.stdout, result.stderr)

    def test_a_dropped_session_with_a_dead_guest_is_not_reattached(self) -> None:
        dropped = "echo 'TARTCI_GUEST_HEARTBEAT 1'; echo 'Running job: build'; exit 255\n"
        listener = Listener(self, dropped, probe="dead")
        result, _ = listener.run(stale=60)
        self.assertNotIn("heartbeat_ssh_reconnected", listener.event_text())
        self.assertIn("listener_ssh_lost probe=dead", listener.event_text())
        self.assertIn("rc=255", result.stdout, result.stderr)

    def test_a_dropped_session_with_an_unreachable_guest_is_named_and_torn_down(self) -> None:
        dropped = "echo 'TARTCI_GUEST_HEARTBEAT 1'; echo 'Running job: build'; exit 255\n"
        listener = Listener(self, dropped, probe="unreachable")
        result, _ = listener.run(stale=60)
        events = listener.event_text()
        self.assertIn("listener_ssh_lost probe=unreachable", events)
        self.assertNotIn("heartbeat_ssh_reconnected", events)
        self.assertIn("rc=255", result.stdout, result.stderr)

    def test_reattaches_are_capped_and_a_reattach_that_dies_is_probed_again(self) -> None:
        # The guest looks alive every time, but each reattach ssh itself exits 255.
        dropped = "echo 'TARTCI_GUEST_HEARTBEAT 1'; echo 'Running job: build'; exit 255\n"
        listener = Listener(self, dropped, probe="alive", reattach_body="exit 255\n")
        result, _ = listener.run(stale=60, prelude="TARTCI_GUEST_MAX_REATTACHES=2\n")
        events = listener.event_text()
        self.assertEqual(events.count("heartbeat_ssh_reconnected"), 2, events)
        self.assertEqual(events.count("reattach\n"), 2, events)
        self.assertIn("listener_ssh_lost probe=capped reattaches=2", events)
        self.assertIn("rc=255", result.stdout, result.stderr)

    def test_the_reattach_stream_ends_when_the_launchagent_is_gone(self) -> None:
        # Run the real reattach command in a fake guest: no runner and no exit
        # record. It must end with 78, not beat until the job timeout.
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "ssh").write_text('#!/bin/bash\nexec bash -c "${@: -1}"\n')
        (bin_dir / "launchctl").write_text("#!/bin/bash\nexit 113\n")
        for name in ("ssh", "launchctl"):
            (bin_dir / name).chmod(0o755)
        (tmp / ".tartci/aqua-runner/lbl").mkdir(parents=True)
        (tmp / ".tartci/aqua-runner/lbl/runner.log").write_text("")
        script = (
            "SSH_OPTS=(); SSH_KEY_PRIV=/dev/null; VM_USER=admin\n"
            + function(RUNNER.read_text(), "tartci_guest_reattach_stream") + "\n"
            f"tartci_guest_reattach_stream 192.0.2.1 lbl {str(tmp / 'out.log')!r}\n"
            'wait "$REATTACH_SSH_PID"; echo "rc=$?"\n'
        )
        env = dict(os.environ, HOME=str(tmp), PATH=f"{bin_dir}:{os.environ['PATH']}")
        started = time.monotonic()
        result = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True,
                                env=env, timeout=30, check=False)
        self.assertIn("rc=78", result.stdout, result.stderr)
        self.assertLess(time.monotonic() - started, 10)


class GuestLauncherTests(unittest.TestCase):
    def test_the_launcher_beats_inside_its_wait_loop(self) -> None:
        body = function(GUEST.read_text(), "run_runner")
        loop = body[body.index('while [ ! -s "$root/exit" ]; do'):]
        self.assertIn("printf 'TARTCI_GUEST_HEARTBEAT %s\\n'", loop)
        self.assertIn('TARTCI_GUEST_HEARTBEAT_SECS:-30', body)

    @testing_support.requires_tomllib
    def test_the_threshold_comes_from_the_profile(self) -> None:
        import sys
        sys.path.insert(0, str(ROOT / "scripts"))
        import macos_fleet_lanes as fleet
        for profile in sorted((ROOT / "profiles").glob("*-macos-fleet.toml")):
            data = fleet.load(profile)
            for name, body in fleet.rendered_plists(data).items():
                if ".pulp-gate" in name:
                    with self.subTest(plist=name):
                        self.assertIn(b"TARTCI_GUEST_HEARTBEAT_STALE_SECS", body)


class JobLimitProfileTests(unittest.TestCase):
    """One lane's job limit is a lane key; every other lane keeps two hours."""

    @testing_support.requires_tomllib
    def test_the_limit_renders_for_its_lane_only_and_rejects_values_out_of_range(self) -> None:
        import sys
        sys.path.insert(0, str(ROOT / "scripts"))
        import macos_fleet_lanes as fleet
        body = (ROOT / "profiles" / "m1-macos-fleet.toml").read_text()
        marker = "guest_heartbeat_stale_seconds = 600\n"
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m1.toml"
            path.write_text(body.replace(marker, marker + "job_timeout_seconds = 9000\n", 1))
            rendered = fleet.rendered_plists(fleet.load(path))
            limited = sorted(name for name, plist in rendered.items()
                             if b"<key>TARTCI_JOB_TIMEOUT_SECS</key>\n\t\t<string>9000</string>" in plist)
            self.assertEqual([name.split(".m1.")[1] for name in limited],
                             ["pulp-gate.plist", "pulp-gate.slot2.plist"])
            for bad in ("1799", "10801", '"9000"', "true"):
                path.write_text(body.replace(marker, marker + f"job_timeout_seconds = {bad}\n", 1))
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "job_timeout_seconds"):
                    fleet.load(path)

    def test_the_runner_warns_at_three_quarters_of_the_lane_limit(self) -> None:
        source = RUNNER.read_text()
        lines = []
        for name in ("JOB_TIMEOUT", "JOB_WARN"):
            start = source.index(f'{name}="${{TARTCI_{name}_SECS:-')
            lines.append(source[start:source.index("esac\n", start) + len("esac\n")])
        for value, expected in ((None, "7200 5400"), ("9000", "9000 6750"), ("nope", "7200 5400")):
            env = {k: v for k, v in os.environ.items() if not k.startswith("TARTCI_JOB_")}
            if value is not None:
                env["TARTCI_JOB_TIMEOUT_SECS"] = value
            done = subprocess.run(["/bin/bash", "-uc", "".join(lines) + 'echo "$JOB_TIMEOUT $JOB_WARN"'],
                                  env=env, capture_output=True, text=True, check=True)
            self.assertEqual(done.stdout.strip(), expected, value)


class StaleActionProfileTests(unittest.TestCase):
    """The stale action is a lane key, so one host can canary stop-runner."""

    @testing_support.requires_tomllib
    def test_stale_action_renders_into_the_lane_env_and_rejects_other_values(self) -> None:
        import sys
        sys.path.insert(0, str(ROOT / "scripts"))
        import macos_fleet_lanes as fleet
        # The shipped m1 profile already canaries stop-runner on its lanes;
        # strip those lines so the test controls the one value it injects.
        body = "".join(
            line for line in (ROOT / "profiles" / "m1-macos-fleet.toml").read_text().splitlines(True)
            if not line.startswith("stale_action")
        )
        marker = "guest_heartbeat_stale_seconds = 600\n"
        self.assertIn(marker, body)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m1.toml"
            path.write_text(body.replace(marker, marker + 'stale_action = "stop-runner"\n', 1))
            rendered = fleet.rendered_plists(fleet.load(path))
            # The first lane is pulp-gate; its slot2 supervisor must carry the
            # knob too (two of the audited cancels, the release tag among them,
            # came from slot2).
            for suffix in (".m1.pulp-gate.plist", ".m1.pulp-gate.slot2.plist"):
                plist = next(body for name, body in rendered.items() if name.endswith(suffix))
                self.assertIn(b"TARTCI_STALE_ACTION", plist, suffix)
                self.assertIn(b"stop-runner", plist, suffix)
            path.write_text(body.replace(marker, marker + 'stale_action = "cancel-job"\n', 1))
            with self.assertRaisesRegex(ValueError, "stale_action"):
                fleet.load(path)
        # Only the m1 canary sets it: every other shipped profile keeps the
        # default cancel-run.
        for profile in sorted((ROOT / "profiles").glob("*-macos-fleet.toml")):
            if profile.name == "m1-macos-fleet.toml":
                continue
            with self.subTest(profile=profile.name):
                self.assertNotIn(b"TARTCI_STALE_ACTION",
                                 b"".join(fleet.rendered_plists(fleet.load(profile)).values()))


if __name__ == "__main__":
    unittest.main()
