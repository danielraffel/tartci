#!/usr/bin/env python3
"""Tests for the host-level pool opt-out helpers (providers/common/pool.lib.sh)."""

from __future__ import annotations

import os
import json
import plistlib
import re
import shlex
import subprocess
import tempfile
import textwrap
import unittest
import resource
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "providers" / "common" / "pool.lib.sh"


def bounded_nproc() -> None:
    current = len(subprocess.check_output(
        ["ps", "-u", str(os.getuid()), "-o", "pid="]
    ).splitlines())
    resource.setrlimit(resource.RLIMIT_NPROC, (current + 300, current + 300))


def _bash(script: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", script],
        text=True,
        capture_output=True,
        check=False,
        env={**os.environ, **(env or {})},
    )


class ParticipationTests(unittest.TestCase):
    def test_absent_file_defaults_to_participating(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "nope"
            proc = _bash(f"source {LIB}; tartci_pool_read_participation {f}")
            self.assertEqual(proc.stdout.strip(), "1", proc.stderr)

    def test_explicit_zero_is_opted_out(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "p"
            f.write_text("0\n")
            proc = _bash(f"source {LIB}; tartci_pool_read_participation {f}")
            self.assertEqual(proc.stdout.strip(), "0", proc.stderr)

    def test_garbage_defaults_to_participating(self) -> None:
        # A corrupt/unexpected value must never silently pull a host out.
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "p"
            f.write_text("banana\n")
            proc = _bash(f"source {LIB}; tartci_pool_read_participation {f}")
            self.assertEqual(proc.stdout.strip(), "1", proc.stderr)

    def test_write_then_read_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "sub" / "p"  # exercises mkdir -p
            proc = _bash(
                f"source {LIB}; tartci_pool_write_participation 0 {f}; "
                f"tartci_pool_read_participation {f}"
            )
            self.assertEqual(proc.stdout.strip(), "0", proc.stderr)
            self.assertEqual(Path(f).read_text().strip(), "0")


class AdmissionStateTests(unittest.TestCase):
    def test_state_survives_new_shell_and_on_reopens_admission(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "pool-state"
            participation = Path(td) / "participation"
            env = {
                "TARTCI_POOL_STATE_FILE": str(state),
                "TARTCI_POOL_PARTICIPATION_FILE": str(participation),
            }
            first = _bash(
                f"source {LIB}; tartci_pool_write_state draining; "
                "tartci_pool_write_participation 0; tartci_pool_read_state",
                env,
            )
            self.assertEqual(first.stdout.strip(), "draining", first.stderr)
            rejoined = _bash(
                f"source {LIB}; tartci_pool_read_state; "
                "tartci_pool_admission_open; echo open=$?",
                env,
            )
            self.assertEqual(rejoined.stdout.splitlines(), ["draining", "open=1"])
            reopened = _bash(
                f"source {LIB}; tartci_pool_write_state on; "
                "tartci_pool_write_participation 1; tartci_pool_admission_open; "
                "echo open=$?",
                env,
            )
            self.assertEqual(reopened.stdout.strip(), "open=0", reopened.stderr)

    def test_legacy_participation_zero_infers_off(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            participation = Path(td) / "participation"
            participation.write_text("0\n")
            proc = _bash(
                f"source {LIB}; tartci_pool_read_state",
                {
                    "TARTCI_POOL_STATE_FILE": str(Path(td) / "absent"),
                    "TARTCI_POOL_PARTICIPATION_FILE": str(participation),
                },
            )
            self.assertEqual(proc.stdout.strip(), "off", proc.stderr)

    def test_default_state_is_on_so_missing_state_cannot_wedge_host(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc = _bash(
                f"source {LIB}; tartci_pool_read_state; "
                "tartci_pool_admission_open; echo open=$?",
                {
                    "TARTCI_POOL_STATE_FILE": str(Path(td) / "absent-state"),
                    "TARTCI_POOL_PARTICIPATION_FILE": str(Path(td) / "absent-part"),
                },
            )
            self.assertEqual(proc.stdout.splitlines(), ["on", "open=0"])

    def test_participation_zero_closes_provider_admission_before_state_flip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state"
            participation = Path(td) / "participation"
            state.write_text("on\n")
            participation.write_text("0\n")
            proc = _bash(
                f"source {LIB}; tartci_pool_admission_open; echo open=$?",
                {
                    "TARTCI_POOL_STATE_FILE": str(state),
                    "TARTCI_POOL_PARTICIPATION_FILE": str(participation),
                },
            )
            self.assertEqual(proc.stdout.strip(), "open=1", proc.stderr)


class TransitionLockHandoffTests(unittest.TestCase):
    def test_lock_health_json_types_absent_owned_orphaned_and_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "transition.lock"
            absent = _bash(
                f"source {LIB}; tartci_pool_lock_health_json",
                {"TARTCI_POOL_TRANSITION_LOCK": str(lock)},
            )
            self.assertEqual(json.loads(absent.stdout)["state"], "absent")

            owned = _bash(
                f"source {LIB}; tartci_pool_lock_acquire; tartci_pool_lock_health_json; tartci_pool_lock_release",
                {"TARTCI_POOL_TRANSITION_LOCK": str(lock)},
            )
            owned_value = json.loads(owned.stdout)
            self.assertEqual(owned_value["state"], "owned")
            self.assertIsInstance(owned_value["inode"], int)
            self.assertIs(owned_value["owner_alive"], True)

            lock.mkdir()
            (lock / "pid").write_text("99999999\n")
            orphaned = _bash(
                f"source {LIB}; tartci_pool_lock_health_json",
                {"TARTCI_POOL_TRANSITION_LOCK": str(lock)},
            )
            self.assertEqual(json.loads(orphaned.stdout)["state"], "orphaned")
            (lock / "pid").write_text("not-a-pid\n")
            invalid = _bash(
                f"source {LIB}; tartci_pool_lock_health_json",
                {"TARTCI_POOL_TRANSITION_LOCK": str(lock)},
            )
            self.assertEqual(json.loads(invalid.stdout)["state"], "invalid")

            for malformed in ("file", "symlink"):
                with self.subTest(malformed=malformed):
                    for child in lock.iterdir():
                        child.unlink()
                    lock.rmdir()
                    if malformed == "file":
                        lock.write_text("not a lock directory")
                    else:
                        lock.symlink_to(Path(td) / "missing")
                    result = _bash(
                        f"source {LIB}; tartci_pool_lock_health_json",
                        {"TARTCI_POOL_TRANSITION_LOCK": str(lock)},
                    )
                    value = json.loads(result.stdout)
                    self.assertIs(value["present"], True)
                    self.assertEqual(value["state"], "invalid")
                    lock.unlink()
                    lock.mkdir()

    def test_lock_absence_probe_refuses_files_directories_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "transition.lock"
            for kind in ("file", "directory", "symlink"):
                with self.subTest(kind=kind):
                    if lock.is_symlink() or lock.is_file():
                        lock.unlink()
                    elif lock.is_dir():
                        lock.rmdir()
                    if kind == "file":
                        lock.write_text("blocked")
                    elif kind == "directory":
                        lock.mkdir()
                    else:
                        lock.symlink_to(Path(td) / "missing")
                    result = _bash(
                        f"source {LIB}; tartci_pool_lock_absent",
                        {"TARTCI_POOL_TRANSITION_LOCK": str(lock)},
                    )
                    self.assertNotEqual(result.returncode, 0)

    def test_runner_worker_probe_refuses_unavailable_or_active_evidence(self) -> None:
        unavailable = _bash(f"source {LIB}; tartci_pool_zero_runner_workers", {"TARTCI_POOL_PS_BIN": "/bin/false"})
        self.assertNotEqual(unavailable.returncode, 0)
        with tempfile.TemporaryDirectory() as td:
            active_probe = Path(td) / "ps-active"
            active_probe.write_text(
                "#!/bin/sh\nprintf '%s\\n' '/opt/actions-runner/bin/Runner.Worker --job 7'\n"
            )
            active_probe.chmod(0o755)
            active = _bash(
                f"source {LIB}; tartci_pool_zero_runner_workers",
                {"TARTCI_POOL_PS_BIN": str(active_probe)},
            )
            self.assertNotEqual(active.returncode, 0)

    def test_runner_worker_probe_ignores_unrelated_process_rows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "ps-unrelated"
            script.write_text("#!/bin/sh\nprintf '%s\\n' unrelated-daemon another-process\n")
            script.chmod(0o755)
            result = _bash(f"source {LIB}; tartci_pool_zero_runner_workers", {"TARTCI_POOL_PS_BIN": str(script)})
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_lock_health_is_read_only_and_reports_identity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "transition.lock"
            proc = _bash(
                f"source {LIB}; tartci_pool_lock_acquire; tartci_pool_lock_health; tartci_pool_lock_release",
                {"TARTCI_POOL_TRANSITION_LOCK": str(lock)},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            fields = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
            self.assertEqual(fields["lock_present"], "true")
            self.assertTrue(fields["lock_inode"].isdigit())
            self.assertTrue(fields["lock_mtime"].isdigit())
            self.assertTrue(fields["owner_pid"].isdigit())
            self.assertEqual(fields["owner_alive"], "true")
            self.assertTrue(fields["owner_start"])
            self.assertTrue(fields["boot_id"])
            self.assertFalse(lock.exists())

    def test_lock_identity_fence_refuses_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "transition.lock"
            proc = _bash(
                f"source {LIB}; tartci_pool_lock_acquire; "
                "identity=$(tartci_pool_lock_identity \"$TARTCI_POOL_TRANSITION_LOCK\"); "
                "pid=$(cat \"$TARTCI_POOL_TRANSITION_LOCK/pid\"); "
                "mv \"$TARTCI_POOL_TRANSITION_LOCK\" \"$TARTCI_POOL_TRANSITION_LOCK.old\"; mkdir \"$TARTCI_POOL_TRANSITION_LOCK\"; "
                "tartci_pool_lock_identity_matches \"$TARTCI_POOL_TRANSITION_LOCK\" \"$identity\" \"$pid\"; echo rc=$?",
                {"TARTCI_POOL_TRANSITION_LOCK": str(lock)},
            )
            self.assertEqual(proc.stdout.strip(), "rc=1", proc.stderr)

    def test_lock_identity_fence_refuses_pid_start_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "transition.lock"
            proc = _bash(
                f"source {LIB}; tartci_pool_lock_acquire; "
                "identity=$(tartci_pool_lock_identity \"$TARTCI_POOL_TRANSITION_LOCK\"); "
                "pid=$(cat \"$TARTCI_POOL_TRANSITION_LOCK/pid\"); "
                "tartci_pool_lock_identity_matches \"$TARTCI_POOL_TRANSITION_LOCK\" \"$identity\" \"$pid\" definitely-not-this-start; echo rc=$?; "
                "tartci_pool_lock_release",
                {"TARTCI_POOL_TRANSITION_LOCK": str(lock)},
            )
            self.assertEqual(proc.stdout.strip(), "rc=1", proc.stderr)

    def test_live_listener_handoff_releases_global_transition_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "transition.lock"
            proc = _bash(
                f"source {LIB}; "
                "tartci_pool_lock_acquire; "
                "sleep 30 & listener=$!; "
                "tartci_pool_lock_handoff_to_listener \"$listener\"; handoff=$?; "
                "kill -0 \"$listener\" && alive=yes || alive=no; "
                "tartci_pool_lock_acquire; reacquire=$?; tartci_pool_lock_release; "
                "kill \"$listener\"; wait \"$listener\" 2>/dev/null || true; "
                f"[ -d {lock} ] && held=yes || held=no; "
                "echo handoff=$handoff alive=$alive reacquire=$reacquire held=$held",
                {"TARTCI_POOL_TRANSITION_LOCK": str(lock)},
            )
            self.assertEqual(
                proc.stdout.strip(),
                "handoff=0 alive=yes reacquire=0 held=no",
                proc.stderr,
            )

    def test_dead_listener_keeps_transition_lock_owned_for_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "transition.lock"
            proc = _bash(
                f"source {LIB}; "
                "tartci_pool_lock_acquire; "
                "(exit 0) & listener=$!; wait \"$listener\"; "
                "tartci_pool_lock_handoff_to_listener \"$listener\"; rc=$?; "
                f"[ -d {lock} ] && held=yes || held=no; "
                "tartci_pool_lock_release; echo rc=$rc held=$held",
                {"TARTCI_POOL_TRANSITION_LOCK": str(lock)},
            )
            self.assertEqual(proc.stdout.strip(), "rc=1 held=yes", proc.stderr)

    def test_listener_cannot_handoff_an_unowned_transition_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "transition.lock"
            lock.mkdir()
            (lock / "pid").write_text("999999\n")
            proc = _bash(
                f"source {LIB}; "
                "sleep 30 & listener=$!; "
                "tartci_pool_lock_handoff_to_listener \"$listener\"; rc=$?; "
                "kill \"$listener\"; wait \"$listener\" 2>/dev/null || true; "
                f"[ -d {lock} ] && held=yes || held=no; "
                "echo rc=$rc held=$held",
                {"TARTCI_POOL_TRANSITION_LOCK": str(lock)},
            )
            self.assertEqual(proc.stdout.strip(), "rc=1 held=yes", proc.stderr)


class RunnerAgentEnumerationTests(unittest.TestCase):
    def _fixture_dir(self, td: str) -> Path:
        d = Path(td) / "LaunchAgents"
        d.mkdir()
        # active runner agents (should match) — incl. the bare `tart-runner`
        # (the macOS GATE lane), which MUST be covered or `pool off` leaves the
        # gate serving.
        for name in (
            "com.danielraffel.pulp.tart-runner.plist",
            "com.danielraffel.pulp.tart-runner-linux.plist",
            "com.danielraffel.pulp.tart-runner-macos-gate-slot2.plist",
            "com.danielraffel.pulp.qemu-runner-windows.plist",
            "com.danielraffel.forge.tart-runner-macos.plist",
            "com.danielraffel.vellum.tart-runner-macos.plist",
            "com.danielraffel.tartci.tart-runner-macos-fleet.m1.forge-gate.plist",
            "actions.runner.danielraffel-pulp.pulp-preamble-m5.plist",
        ):
            (d / name).write_text("<plist/>")
        # non-runner or inactive (should NOT match)
        for name in (
            "com.danielraffel.pulp.queue-saturation.plist",  # not a runner
            "com.danielraffel.pulp.tart-runner-linux.plist.pre-engage.bak",  # .bak
            "com.danielraffel.pulp.tart-runner-macos.plist.disabled-20260611",  # disabled
            "com.apple.something.plist",  # unrelated
        ):
            (d / name).write_text("<plist/>")
        return d

    def test_enumerates_only_active_runner_agents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = self._fixture_dir(td)
            proc = _bash(f"source {LIB}; tartci_pool_runner_agents {d} | sort")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            got = sorted(l for l in proc.stdout.splitlines() if l.strip())
            self.assertEqual(
                got,
                [
                    "actions.runner.danielraffel-pulp.pulp-preamble-m5",
                    "com.danielraffel.forge.tart-runner-macos",
                    "com.danielraffel.pulp.qemu-runner-windows",
                    "com.danielraffel.pulp.tart-runner",
                    "com.danielraffel.pulp.tart-runner-linux",
                    "com.danielraffel.pulp.tart-runner-macos-gate-slot2",
                    "com.danielraffel.tartci.tart-runner-macos-fleet.m1.forge-gate",
                    "com.danielraffel.vellum.tart-runner-macos",
                ],
            )

    def test_missing_dir_is_empty_not_error(self) -> None:
        proc = _bash(f"source {LIB}; tartci_pool_runner_agents /no/such/dir; echo rc=$?")
        self.assertIn("rc=0", proc.stdout)
        self.assertEqual([l for l in proc.stdout.splitlines() if l != "rc=0"], [])

class RunnerAgentLoadedTests(unittest.TestCase):
    def test_toml_selector_uses_capable_unversioned_python3(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bindir = Path(td) / "bin"
            bindir.mkdir()
            fake = bindir / "python3"
            fake.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = -c ]; then exit 0; fi\n"
                "printf '%s\\n' \"$1\"\n"
            )
            fake.chmod(0o755)
            for versioned in ("python3.11", "python3.12"):
                unavailable = bindir / versioned
                unavailable.write_text("#!/bin/sh\nexit 1\n")
                unavailable.chmod(0o755)
            proc = _bash(
                f"source {shlex.quote(str(ROOT / 'tartci'))} >/dev/null; "
                "tartci_toml_python selected-marker",
                # Shadow host-provided versioned interpreters so this fixture
                # proves the unversioned-python3 branch rather than depending
                # on the runner image.
                # A fleet host has a python.pin, lane plists and a launchd
                # label that resolve before PATH does; point them at nothing.
                {"PATH": f"{bindir}:/bin:/usr/bin", "TARTCI_PYTHON": "",
                 "TARTCI_HOME": str(Path(td) / "home"), "TARTCI_LAUNCHD": "",
                 "XPC_SERVICE_NAME": "", "HOME": str(Path(td) / "home"),
                 "TARTCI_LAUNCH_AGENTS_DIR": str(Path(td) / "agents")},
            )
            self.assertEqual(proc.stdout.strip(), "selected-marker", proc.stderr)

    def test_toml_helpers_use_supported_python_selection(self) -> None:
        # The resolver lives in a lib the shim sources, so provider scripts an
        # operator runs directly can use the same one.
        lib = (ROOT / "providers" / "common" / "toml-python.lib.sh").read_text()
        source = (ROOT / "tartci").read_text() + lib
        self.assertIn('. "$HERE/providers/common/toml-python.lib.sh"', source)
        self.assertIn("tartci_toml_python()", source)
        self.assertIn("TARTCI_PYTHON", source)
        self.assertIn("/opt/homebrew/bin/python3.11", source)
        self.assertNotIn(
            'exec python3 "$HERE/scripts/macos_fleet_lanes.py"', source
        )

    def test_no_toml_reading_helper_is_launched_with_a_bare_python3(self) -> None:
        """A bare python3 under ssh/launchd is /usr/bin/python3 3.9: a helper
        that reads the fleet profile then misreports it as absent (pool on
        refused with "Tart store unavailable")."""
        import re
        source = (ROOT / "tartci").read_text()
        readers = sorted(path.name for path in (ROOT / "scripts").glob("*.py")
                         if not path.name.startswith("test_")
                         and "tomllib" in path.read_text())
        # Control: the fleet profile readers this guards are among them.
        self.assertIn("network_profile.py", readers)
        self.assertIn("tartci_launchd_watchdog.py", readers)
        bare = [name for name in readers
                if re.search(r'(?<![\w/-])python3 "\$HERE/scripts/' + re.escape(name), source)]
        self.assertEqual(bare, [])
        self.assertIn('tartci_toml_python "$HERE/scripts/network_profile.py" reconcile', source)

    def _fake_launchctl(self, td: str) -> Path:
        bindir = Path(td) / "bin"
        bindir.mkdir()
        launchctl = bindir / "launchctl"
        launchctl.write_text(
            "#!/usr/bin/env python3\n"
            "import signal\n"
            "import sys\n"
            "signal.signal(signal.SIGPIPE, signal.SIG_DFL)\n"
            "label = 'com.example.loaded'\n"
            "if sys.argv[1] == 'print':\n"
            "    raise SystemExit(0 if sys.argv[2] == f'gui/501/{label}' else 3)\n"
            "if sys.argv[1] == 'list':\n"
            "    print(f'42\\t0\\t{label}')\n"
            "    for index in range(100000):\n"
            "        print(f'{index}\\t0\\tcom.example.tail.{index}')\n"
            "    raise SystemExit(0)\n"
            "raise SystemExit(2)\n"
        )
        launchctl.chmod(0o755)
        return bindir

    def test_loaded_probe_uses_exact_launchd_domain_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bindir = self._fake_launchctl(td)
            proc = _bash(
                f"source {LIB}; "
                "tartci_pool_agent_loaded com.example.loaded; echo loaded=$?; "
                "tartci_pool_agent_loaded com.example.absent; echo absent=$?",
                {
                    "PATH": f"{bindir}:{os.environ['PATH']}",
                    "TARTCI_POOL_UID": "501",
                },
            )
            self.assertEqual(proc.stdout.splitlines(), ["loaded=0", "absent=3"], proc.stderr)

    def test_loaded_probe_avoids_early_match_pipefail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bindir = self._fake_launchctl(td)
            proc = _bash(
                f"source {LIB}; set -o pipefail; "
                "launchctl list | grep -qF com.example.loaded; legacy=$?; "
                "tartci_pool_agent_loaded com.example.loaded; current=$?; "
                "echo legacy=$legacy current=$current",
                {
                    "PATH": f"{bindir}:{os.environ['PATH']}",
                    "TARTCI_POOL_UID": "501",
                },
            )
            fields = dict(field.split("=") for field in proc.stdout.strip().split())
            self.assertNotEqual(fields["legacy"], "0", proc.stderr)
            self.assertEqual(fields["current"], "0", proc.stderr)

    def test_pool_status_uses_loaded_probe_for_both_output_modes(self) -> None:
        source = (ROOT / "tartci").read_text()
        status = source.index("    status)", source.index("cmd_pool()"))
        end = source.index("\n      ;;", status)
        body = source[status:end]
        self.assertEqual(body.count('tartci_pool_agent_loaded "$label"'), 2)
        self.assertNotIn("launchctl list", body)


class PoolCommandHelpTests(unittest.TestCase):
    def test_managed_plist_without_receipt_is_broken_and_require_ready_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            agents = home / "Library/LaunchAgents"
            agents.mkdir(parents=True)
            state = home / ".config/tartci"
            state.mkdir(parents=True)
            (state / "pool-state").write_text("on\n")
            (state / "native-build-participation").write_text("1\n")
            label = "com.danielraffel.tartci.tart-runner-macos-fleet.test.gate"
            with (agents / f"{label}.plist").open("wb") as handle:
                plistlib.dump({"Label": label, "ProgramArguments": ["/bin/true"]}, handle)
            env = {**os.environ, "HOME": str(home)}
            observed = subprocess.run(
                [str(ROOT / "tartci"), "pool", "status", "--json"],
                text=True, capture_output=True, check=False, env=env,
            )
            self.assertEqual(observed.returncode, 0, observed.stderr)
            body = json.loads(observed.stdout)
            self.assertTrue(body["fleet"]["managed"])
            self.assertFalse(body["fleet"]["fleet_ready"])
            self.assertEqual(
                body["fleet"]["problems"][0]["code"], "receipt_mismatch"
            )
            required = subprocess.run(
                [str(ROOT / "tartci"), "pool", "status", "--json", "--require-ready"],
                text=True, capture_output=True, check=False, env=env,
            )
            self.assertEqual(required.returncode, 8, required.stderr)

            # The JSON carries None; the human-readable rendering is what an
            # operator acts on, so assert the text itself cannot be read as a
            # count of zero running supervisors.
            human = subprocess.run(
                [str(ROOT / "tartci"), "pool", "status"],
                text=True, capture_output=True, check=False, env=env,
            )
            self.assertEqual(human.returncode, 0, human.stderr)
            self.assertIn(
                "verified running supervisors: unknown", human.stdout
            )
            self.assertNotIn("verified running supervisors: 0", human.stdout)
            # The detail must travel with the code -- "unknown" without a
            # reason is just a quieter dead end. The cause varies (absent
            # receipt here, a root mismatch when run from a source checkout),
            # so assert the code carries a detail rather than one phrasing.
            self.assertIn("problem: receipt_mismatch: ", human.stdout)

    def test_unavailable_toml_interpreter_reports_unknown_not_zero(self) -> None:
        """The probe that cannot run must not render as a probe that found nothing.

        This branch is reached on a host whose PATH resolves only a Python
        without tomllib -- the same PATH shape a LaunchAgent inherits. It is a
        different code path from a bad receipt but the identical reading error,
        so it gets its own control rather than riding on the other test.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            agents = home / "Library/LaunchAgents"
            agents.mkdir(parents=True)
            state = home / ".config/tartci"
            state.mkdir(parents=True)
            (state / "pool-state").write_text("on\n")
            (state / "native-build-participation").write_text("1\n")
            label = "com.danielraffel.tartci.tart-runner-macos-fleet.test.gate"
            with (agents / f"{label}.plist").open("wb") as handle:
                plistlib.dump({"Label": label, "ProgramArguments": ["/bin/true"]}, handle)
            # /bin/sh resolves but has no tomllib, so the resolver exits 127.
            env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "TARTCI_PYTHON": "/bin/sh"}

            def bounded() -> None:
                bounded_nproc()

            body = json.loads(subprocess.run(
                [str(ROOT / "tartci"), "pool", "status", "--json"],
                text=True, capture_output=True, check=False, env=env, timeout=10,
                preexec_fn=bounded,
            ).stdout)
            self.assertEqual(
                body["fleet"]["problems"][0]["code"],
                "python_toml_interpreter_unavailable",
            )
            self.assertIsNone(body["fleet"]["verified_running_supervisors"])

            human = subprocess.run(
                [str(ROOT / "tartci"), "pool", "status"],
                text=True, capture_output=True, check=False, env=env, timeout=10,
                preexec_fn=bounded,
            )
            self.assertEqual(human.returncode, 0, human.stderr)
            self.assertIn("verified running supervisors: unknown", human.stdout)
            self.assertNotIn("verified running supervisors: 0", human.stdout)

    def _run_pool(
        self, root: Path, *args: str
    ) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
        home = root / "home"
        agents = home / "Library" / "LaunchAgents"
        agents.mkdir(parents=True)
        (agents / "actions.runner.owner.repo.preamble.plist").write_text("plist\n")

        state = root / "state"
        participation = root / "participation"
        state.write_text("on\n")
        participation.write_text("1\n")

        fake_bin = root / "bin"
        fake_bin.mkdir()
        launchctl_log = root / "launchctl.log"
        nohup_log = root / "nohup.log"
        for name, body in {
            "scutil": "#!/bin/sh\nprintf 'test-host\\n'\n",
            "launchctl": "#!/bin/sh\nprintf '%s\\n' \"$*\" >>\"$FAKE_LAUNCHCTL_LOG\"\n",
            "nohup": "#!/bin/sh\nprintf '%s\\n' \"$*\" >>\"$FAKE_NOHUP_LOG\"\n",
        }.items():
            script = fake_bin / name
            script.write_text(body)
            script.chmod(0o755)

        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "PATH": f"{fake_bin}:{env['PATH']}",
                "FAKE_LAUNCHCTL_LOG": str(launchctl_log),
                "FAKE_NOHUP_LOG": str(nohup_log),
                "TARTCI_POOL_STATE_FILE": str(state),
                "TARTCI_POOL_PARTICIPATION_FILE": str(participation),
                "TARTCI_POOL_TRANSITION_LOCK": str(root / "lock"),
                "TARTCI_POOL_PERSISTENT_HOLD_FILE": str(
                    root / "persistent-runner-admission-hold"
                ),
            }
        )
        proc = subprocess.run(
            [str(ROOT / "tartci"), "pool", *args],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        return proc, launchctl_log, nohup_log

    def test_help_is_read_only_for_every_pool_subcommand(self) -> None:
        for subcommand in (None, "on", "drain", "undrain", "off", "status", "repair-lock"):
            with self.subTest(
                subcommand=subcommand
            ), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                args = ("--help",) if subcommand is None else (subcommand, "--help")
                proc, launchctl_log, nohup_log = self._run_pool(root, *args)

                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("usage: tartci pool", proc.stdout)
                self.assertEqual((root / "participation").read_text(), "1\n")
                self.assertEqual((root / "state").read_text(), "on\n")
                self.assertFalse(launchctl_log.exists(), f"launchctl called for {subcommand}")
                self.assertFalse(nohup_log.exists(), f"watcher launched for {subcommand}")

    def test_pool_on_preserves_network_profile_failure_cause(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            profile = root / "home" / ".config" / "tartci" / "network-profile.toml"
            profile.parent.mkdir(parents=True)
            profile.write_text("schema_version = 2\n", encoding="utf-8")
            proc, launchctl_log, _ = self._run_pool(root, "on")
            self.assertEqual(proc.returncode, 6, proc.stderr)
            self.assertIn("network profile requires schema_version = 1", proc.stderr)
            self.assertNotIn("opt-in network profile did not converge", proc.stderr)
            self.assertFalse(launchctl_log.exists(), "failed admission must not load a controller")


class PersistentRunnerDrainTests(unittest.TestCase):
    def _fake_path(self, td: str) -> tuple[Path, Path]:
        bindir = Path(td) / "bin"
        bindir.mkdir()
        log = Path(td) / "launchctl.log"
        (bindir / "launchctl").write_text(
            "#!/bin/sh\n"
            'echo "$*" >> "$FAKE_LAUNCHCTL_LOG"\n'
            '[ "$1" = print ] && exit 1\n'
            "exit 0\n"
        )
        for path in bindir.iterdir():
            path.chmod(0o755)
        return bindir, log

    def test_active_worker_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            agents = Path(td) / "agents"
            agents.mkdir()
            (agents / "actions.runner.owner.repo.preamble.plist").write_text("<plist/>")
            bindir, log = self._fake_path(td)
            state = Path(td) / "state"
            state.write_text("draining\n")
            hold = Path(td) / "hold"
            hold.write_text("held-idle\n")
            proc = _bash(
                f"source {LIB}; "
                "tartci_pool_agent_pid() { echo 42; }; "
                "tartci_pool_pid_tree_has_worker() { return 0; }; "
                f"tartci_pool_quiesce_persistent_agents {agents}; echo rc=$?",
                {
                    "PATH": f"{bindir}:{os.environ['PATH']}",
                    "FAKE_LAUNCHCTL_LOG": str(log),
                    "TARTCI_POOL_STATE_FILE": str(state),
                    "TARTCI_POOL_PERSISTENT_HOLD_FILE": str(hold),
                    "TARTCI_POOL_TRANSITION_LOCK": str(Path(td) / "lock"),
                    # A fake host must not inherit the real host's fleet
                    # receipt: it decides which agents a transition owns.
                    "TARTCI_POOL_FLEET_RECEIPT": str(Path(td) / "absent-receipt.json"),
                },
            )
            self.assertEqual(proc.stdout.strip(), "rc=1", proc.stderr)
            self.assertNotIn("bootout", log.read_text() if log.exists() else "")

    def test_idle_persistent_runner_is_booted_out(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            agents = Path(td) / "agents"
            agents.mkdir()
            label = "actions.runner.owner.repo.preamble"
            (agents / f"{label}.plist").write_text("<plist/>")
            bindir, log = self._fake_path(td)
            state = Path(td) / "state"
            state.write_text("draining\n")
            hold = Path(td) / "hold"
            hold.write_text("held-idle\n")
            proc = _bash(
                f"source {LIB}; "
                "tartci_pool_agent_pid() { echo 42; }; "
                "tartci_pool_pid_tree_has_worker() { return 1; }; "
                f"tartci_pool_quiesce_persistent_agents {agents}; echo rc=$?",
                {
                    "PATH": f"{bindir}:{os.environ['PATH']}",
                    "FAKE_LAUNCHCTL_LOG": str(log),
                    "TARTCI_POOL_STATE_FILE": str(state),
                    "TARTCI_POOL_PERSISTENT_HOLD_FILE": str(hold),
                    "TARTCI_POOL_TRANSITION_LOCK": str(Path(td) / "lock"),
                    # A fake host must not inherit the real host's fleet
                    # receipt: it decides which agents a transition owns.
                    "TARTCI_POOL_FLEET_RECEIPT": str(Path(td) / "absent-receipt.json"),
                },
            )
            self.assertEqual(proc.stdout.strip(), "rc=0", proc.stderr)
            self.assertIn(f"bootout gui/", log.read_text())
            self.assertIn(label, log.read_text())

    def test_idle_runner_quiesces_while_sibling_worker_finishes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            agents = Path(td) / "agents"
            agents.mkdir()
            busy = "actions.runner.owner.repo.busy"
            idle = "actions.runner.owner.repo.idle"
            for label in (busy, idle):
                (agents / f"{label}.plist").write_text("<plist/>")
            bindir, log = self._fake_path(td)
            state = Path(td) / "state"
            state.write_text("draining\n")
            hold = Path(td) / "hold"
            hold.write_text("held-idle\n")
            proc = _bash(
                f"source {LIB}; "
                f'tartci_pool_agent_pid() {{ case "$1" in *busy) echo 41;; *) echo 42;; esac; }}; '
                'tartci_pool_pid_tree_has_worker() { [ "$1" = 41 ]; }; '
                f"tartci_pool_quiesce_persistent_agents {agents}; echo rc=$?",
                {
                    "PATH": f"{bindir}:{os.environ['PATH']}",
                    "FAKE_LAUNCHCTL_LOG": str(log),
                    "TARTCI_POOL_STATE_FILE": str(state),
                    "TARTCI_POOL_PERSISTENT_HOLD_FILE": str(hold),
                    "TARTCI_POOL_TRANSITION_LOCK": str(Path(td) / "lock"),
                    # A fake host must not inherit the real host's fleet
                    # receipt: it decides which agents a transition owns.
                    "TARTCI_POOL_FLEET_RECEIPT": str(Path(td) / "absent-receipt.json"),
                },
            )
            self.assertEqual(proc.stdout.strip(), "rc=1", proc.stderr)
            calls = log.read_text()
            self.assertIn(idle, calls)
            self.assertNotIn(f"bootout gui/{os.getuid()}/{busy}", calls)

    def test_non_draining_state_supersedes_watcher_before_bootout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            agents = Path(td) / "agents"
            agents.mkdir()
            label = "actions.runner.owner.repo.preamble"
            (agents / f"{label}.plist").write_text("<plist/>")
            bindir, log = self._fake_path(td)
            state = Path(td) / "state"
            state.write_text("on\n")
            hold = Path(td) / "hold"
            hold.write_text("held-idle\n")
            proc = _bash(
                f"source {LIB}; "
                "tartci_pool_agent_pid() { echo 42; }; "
                "tartci_pool_pid_tree_has_worker() { return 1; }; "
                f"tartci_pool_quiesce_persistent_agents {agents}; echo rc=$?",
                {
                    "PATH": f"{bindir}:{os.environ['PATH']}",
                    "FAKE_LAUNCHCTL_LOG": str(log),
                    "TARTCI_POOL_PERSISTENT_HOLD_FILE": str(hold),
                    "TARTCI_POOL_TRANSITION_LOCK": str(Path(td) / "lock"),
                    # A fake host must not inherit the real host's fleet
                    # receipt: it decides which agents a transition owns.
                    "TARTCI_POOL_FLEET_RECEIPT": str(Path(td) / "absent-receipt.json"),
                    "TARTCI_POOL_STATE_FILE": str(state),
                },
            )
            self.assertEqual(proc.stdout.strip(), "rc=1", proc.stderr)
            self.assertNotIn("bootout", log.read_text() if log.exists() else "")

    def test_failed_bootout_keeps_watcher_pending_for_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            agents = Path(td) / "agents"
            agents.mkdir()
            label = "actions.runner.owner.repo.preamble"
            (agents / f"{label}.plist").write_text("<plist/>")
            state = Path(td) / "state"
            state.write_text("draining\n")
            hold = Path(td) / "hold"
            hold.write_text("held-idle\n")
            calls = Path(td) / "calls"
            proc = _bash(
                f"source {LIB}; "
                "tartci_pool_agent_pid() { echo 42; }; "
                "tartci_pool_pid_tree_has_worker() { return 1; }; "
                f'launchctl() {{ echo "$*" >> {calls}; return 0; }}; '
                f"tartci_pool_quiesce_persistent_agents {agents}; echo rc=$?",
                {
                    "TARTCI_POOL_STATE_FILE": str(state),
                    "TARTCI_POOL_PERSISTENT_HOLD_FILE": str(hold),
                    "TARTCI_POOL_TRANSITION_LOCK": str(Path(td) / "lock"),
                    # A fake host must not inherit the real host's fleet
                    # receipt: it decides which agents a transition owns.
                    "TARTCI_POOL_FLEET_RECEIPT": str(Path(td) / "absent-receipt.json"),
                },
            )
            self.assertEqual(proc.stdout.strip(), "rc=1", proc.stderr)
            self.assertIn("bootout", calls.read_text())

    def test_persistent_runner_requires_authoritative_hold_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            agents = Path(td) / "agents"
            agents.mkdir()
            label = "actions.runner.owner.repo.preamble"
            (agents / f"{label}.plist").write_text("<plist/>")
            bindir, log = self._fake_path(td)
            proc = _bash(
                f"source {LIB}; tartci_pool_quiesce_persistent_agents {agents}; echo rc=$?",
                {
                    "PATH": f"{bindir}:{os.environ['PATH']}",
                    "FAKE_LAUNCHCTL_LOG": str(log),
                    "TARTCI_POOL_PERSISTENT_HOLD_FILE": str(Path(td) / "absent"),
                    "TARTCI_POOL_TRANSITION_LOCK": str(Path(td) / "lock"),
                    # A fake host must not inherit the real host's fleet
                    # receipt: it decides which agents a transition owns.
                    "TARTCI_POOL_FLEET_RECEIPT": str(Path(td) / "absent-receipt.json"),
                },
            )
            self.assertEqual(proc.stdout.strip(), "rc=1", proc.stderr)
            self.assertNotIn("bootout", log.read_text() if log.exists() else "")

    def test_provider_only_host_needs_no_hold_or_watcher_work(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            agents = Path(td) / "agents"
            agents.mkdir()
            proc = _bash(
                f"source {LIB}; tartci_pool_quiesce_persistent_agents {agents}; echo rc=$?",
                {
                    "TARTCI_POOL_PERSISTENT_HOLD_FILE": str(Path(td) / "absent"),
                    "TARTCI_POOL_TRANSITION_LOCK": str(Path(td) / "lock"),
                    # A fake host must not inherit the real host's fleet
                    # receipt: it decides which agents a transition owns.
                    "TARTCI_POOL_FLEET_RECEIPT": str(Path(td) / "absent-receipt.json"),
                },
            )
            self.assertEqual(proc.stdout.strip(), "rc=0", proc.stderr)


class ProviderAdmissionContractTests(unittest.TestCase):
    def test_installer_rederives_persistent_authority_from_locked_profile(self) -> None:
        source = (ROOT / "scripts/install_macos_fleet.sh").read_text()
        locked = source.index('locked_config="$stage_dir/profile.toml"')
        snapshot_parse = source.index(
            'fleet.persistent_plist_records(data, Path(sys.argv[3]))', locked
        )
        persistent_preflight = source.index(
            'assert_agent_unloaded "$label" "declared persistent"',
            snapshot_parse,
        )
        self.assertLess(locked, snapshot_parse)
        self.assertLess(snapshot_parse, persistent_preflight)

    def test_every_provider_refuses_existing_transition_lock_before_allocation(self) -> None:
        cases = {
            # The macOS lease is taken inside boot_vm_to_ssh, which run_one calls.
            "providers/tart-macos/runner.sh": 'boot_vm_to_ssh "$i"',
            "providers/tart-linux/runner.sh": "tartci_acquire_vm_lease",
            "providers/qemu-windows/runner.sh": "allocate_ssh_port",
        }
        for relative, allocation in cases.items():
            with self.subTest(provider=relative):
                source = (ROOT / relative).read_text()
                run_one = source.index("run_one(){")
                next_boundary = source.find("\n}\n", run_one)
                body = source[run_one:next_boundary]
                probe = body.index("tartci_pool_lock_absent")
                self.assertLess(probe, body.index(allocation))
                self.assertIn("deferring without boot", body)

    def test_pool_on_kickstarts_bootstrapped_services_before_admission(self) -> None:
        source = (ROOT / "tartci").read_text()
        start = source.index("    on|off)", source.index("cmd_pool()"))
        end = source.index("    repair-lock)", start)
        body = source[start:end]
        bootstrap = body.index('launchctl bootstrap "gui/$(id -u)"')
        kickstart = body.index('launchctl kickstart "$launchd_target"', bootstrap)
        state_on = body.index("tartci_pool_write_state on", kickstart)
        self.assertLess(bootstrap, kickstart)
        self.assertLess(kickstart, state_on)
        self.assertNotIn('kickstart -k "$launchd_target"', body)

    def linux_open(self, state: str, hold: str | None, *, participation: str = "0",
                   ttl: str = "300") -> list[str]:
        with tempfile.TemporaryDirectory() as td:
            env = {
                "TARTCI_POOL_STATE_FILE": str(Path(td) / "state"),
                "TARTCI_POOL_PARTICIPATION_FILE": str(Path(td) / "part"),
                "TARTCI_POOL_LINUX_HOLD_FILE": str(Path(td) / "hold"),
                "TARTCI_POOL_LINUX_HOLD_TTL": ttl,
            }
            (Path(td) / "state").write_text(state + "\n")
            (Path(td) / "part").write_text(participation + "\n")
            if hold is not None:
                (Path(td) / "hold").write_text(hold + "\n")
            # The runner's exact form: a crash here kills the supervisor.
            proc = _bash(
                f"source {LIB}; tartci_pool_admission_open; echo any=$?; "
                "if ! tartci_pool_admission_open_linux; then echo linux=1; else echo linux=0; fi",
                env,
            )
            return proc.stdout.split()

    def alive(self) -> str:
        return str(os.getpid())

    def dead_pid(self) -> str:
        child = subprocess.Popen(["true"])
        child.wait()
        return str(child.pid)

    def test_linux_keeps_admitting_while_a_drain_waits_only_on_macos(self) -> None:
        import time
        fresh = f"{int(time.time())} {self.alive()}"
        # Control: the pool-wide gate still refuses the same drain.
        self.assertEqual(self.linux_open("draining", fresh), ["any=1", "linux=0"])

    def test_linux_hold_never_opens_an_off_pool_or_a_stale_or_missing_hold(self) -> None:
        import time
        now, pid = int(time.time()), self.alive()
        closed = ["any=1", "linux=1"]
        self.assertEqual(self.linux_open("off", f"{now} {pid}"), closed)
        self.assertEqual(self.linux_open("draining", f"{now - 3600} {pid}"), closed)
        self.assertEqual(self.linux_open("draining", None), closed)
        self.assertEqual(self.linux_open("draining", f"{now + 3600} {pid}"), closed)

    def test_a_malformed_hold_reads_closed_and_never_kills_the_runner(self) -> None:
        import time
        now, pid = int(time.time()), self.alive()
        closed = ["any=1", "linux=1"]
        for bad in ("soon", f"089 {pid}", f"0{now} {pid}", f"{now}", f"{now} 0",
                    f"{now} x", "9" * 23 + f" {pid}", f"{now} 0{pid}", ""):
            with self.subTest(hold=bad):
                self.assertEqual(self.linux_open("draining", bad), closed)

    def test_a_hold_from_a_dead_update_reads_closed(self) -> None:
        import time
        self.assertEqual(self.linux_open("draining", f"{int(time.time())} {self.dead_pid()}"),
                         ["any=1", "linux=1"])

    def test_any_pool_state_write_removes_the_hold(self) -> None:
        import time
        with tempfile.TemporaryDirectory() as td:
            hold = Path(td) / "hold"
            hold.write_text(f"{int(time.time())} {self.alive()}\n")
            env = {"TARTCI_POOL_STATE_FILE": str(Path(td) / "state"),
                   "TARTCI_POOL_LINUX_HOLD_FILE": str(hold)}
            _bash(f"source {LIB}; tartci_pool_write_state draining", env)
            self.assertFalse(hold.exists())

    def test_an_open_pool_is_open_for_linux_without_a_hold(self) -> None:
        self.assertEqual(self.linux_open("on", None, participation="1"), ["any=0", "linux=0"])

    def test_only_the_linux_provider_uses_the_hold(self) -> None:
        linux = (ROOT / "providers/tart-linux/runner.sh").read_text()
        self.assertEqual(linux.count("tartci_pool_admission_open_linux"), 2)
        for relative in ("providers/tart-macos/runner.sh", "providers/qemu-windows/runner.sh"):
            self.assertNotIn("_open_linux", (ROOT / relative).read_text())

    def test_every_provider_gates_immediately_before_jit_mint(self) -> None:
        for relative in (
            "providers/tart-macos/runner.sh",
            "providers/tart-linux/runner.sh",
            "providers/qemu-windows/runner.sh",
        ):
            with self.subTest(provider=relative):
                source = (ROOT / relative).read_text()
                # The last occurrence is the executable POST (headers may name it).
                mint = source.rindex("generate-jitconfig")
                gate = source.rfind("tartci_pool_admission_open", 0, mint)
                self.assertGreater(gate, mint - 1200, f"late/missing admission gate in {relative}")
                lock = source.rfind("tartci_pool_lock_acquire", 0, gate)
                release = source.find("tartci_pool_lock_release", mint)
                self.assertGreater(lock, mint - 1600, f"missing mint lock in {relative}")
                self.assertGreater(release, mint, f"mint lock not released in {relative}")

    def test_every_provider_hands_transition_to_live_listener_before_waiting(self) -> None:
        cases = {
            "providers/tart-linux/runner.sh": ("CURRENT_RUNNER_PID=$!", "tartci_monitor_runner_assignment"),
            "providers/qemu-windows/runner.sh": ("runner_pid=$!", "runner_start=\"$(now_epoch)\""),
        }
        for relative, (spawn, wait_boundary) in cases.items():
            with self.subTest(provider=relative):
                source = (ROOT / relative).read_text()
                mint = source.rindex("generate-jitconfig")
                spawn_at = source.index(spawn, mint)
                handoff = source.index("tartci_pool_lock_handoff_to_listener", spawn_at)
                wait_at = source.index(wait_boundary, handoff)
                self.assertLess(spawn_at, handoff)
                self.assertLess(handoff, wait_at)

        mac = (ROOT / "providers/tart-macos/runner.sh").read_text()
        run_listener = mac[
            mac.index("run_runner_until_done(){") : mac.index("install_and_preflight_aqua_runner(){")
        ]
        spawn_at = run_listener.index("ssh_pid=$!")
        handoff = run_listener.index("tartci_pool_lock_handoff_to_listener", spawn_at)
        wait_at = run_listener.index("start=\"$(date +%s)\"", handoff)
        self.assertLess(spawn_at, handoff)
        self.assertLess(handoff, wait_at)

        windows = (ROOT / "providers/qemu-windows/runner.sh").read_text()
        linux = (ROOT / "providers/tart-linux/runner.sh").read_text()
        self.assertNotIn("assigned=1\n      tartci_pool_lock_release", mac)
        self.assertNotIn("runner_assigned=1\n      tartci_pool_lock_release", windows)
        self.assertNotIn("mark_runner_assigned(){ tartci_pool_lock_release", linux)

    def test_drain_closes_shared_participation_before_state_transition(self) -> None:
        source = (ROOT / "tartci").read_text()
        drain = source.index("    drain)")
        watcher = source.index("    _drain-watch)", drain)
        body = source[drain:watcher]
        self.assertLess(
            body.index("tartci_pool_write_participation 0"),
            body.index("tartci_pool_write_state draining"),
        )

    def test_pool_on_invalidates_old_persistent_hold_receipt(self) -> None:
        source = (ROOT / "tartci").read_text()
        on_off = source.index("    on|off)")
        drain = source.index("    drain)", on_off)
        body = source[on_off:drain]
        self.assertIn('rm -f "$TARTCI_POOL_PERSISTENT_HOLD_FILE"', body)

    def test_emergency_off_bypasses_cooperative_transition_lock(self) -> None:
        source = (ROOT / "tartci").read_text()
        on_off = source.index("    on|off)")
        drain = source.index("    drain)", on_off)
        body = source[on_off:drain]
        off = body.index('if [ "$sub" = off ]')
        acquire = body.index("tartci_pool_lock_acquire")
        self.assertGreater(acquire, off)
        self.assertIn("Emergency stop deliberately bypasses", body)

    def test_orphan_lock_repair_is_fail_closed(self) -> None:
        source = (ROOT / "tartci").read_text()
        repair = source.index("    repair-lock)")
        status = source.index("    status)", repair)
        body = source[repair:status]
        self.assertIn('tartci_pool_read_participation)" = 0', body)
        self.assertIn('tartci_pool_read_state)" != on', body)
        self.assertIn('kill -0 "$owner"', body)
        self.assertIn("owner pid is missing or malformed", body)


class TransitionOwnershipTests(unittest.TestCase):
    """A pool transition must stop exactly what its inverse can start.

    `tartci pool on` activates only the services the installed fleet receipt
    names, and deliberately refuses to start unreceipted persistent or legacy
    runner services. `pool off` and `pool drain` once acted on every runner
    agent on disk, so they retired lanes no `pool on` would ever bring back —
    twice taking down a foreign repository's persistent Actions runner that was
    the sole server of a required check, silently, because the plist stayed on
    disk. An operation that stops more than its inverse starts is not a pause,
    it is a deletion.
    """

    FLEET_LABEL = "com.danielraffel.tartci.tart-runner-macos-fleet.studio.pulp-gate"
    UNOWNED_PERSISTENT = "actions.runner.danielraffel-Shipyard.Shipyard-studio-02"
    UNOWNED_LEGACY = "com.danielraffel.pulp.tart-runner-macos-release"

    def _host(
        self,
        root: Path,
        *,
        receipt: dict | None,
        labels: tuple[str, ...],
    ) -> tuple[Path, Path, dict[str, str]]:
        """A fake host: an agents dir, an optional fleet receipt, fake launchctl."""
        home = root / "home"
        agents = home / "Library" / "LaunchAgents"
        agents.mkdir(parents=True)
        for label in labels:
            with (agents / f"{label}.plist").open("wb") as handle:
                plistlib.dump(
                    {"Label": label, "ProgramArguments": ["/bin/true"]}, handle
                )
        config = home / ".config" / "tartci"
        config.mkdir(parents=True)
        if receipt is not None:
            (config / "macos-fleet-install.json").write_text(json.dumps(receipt))

        fake_bin = root / "bin"
        fake_bin.mkdir()
        launchctl_log = root / "launchctl.log"
        for name, body in {
            "scutil": "#!/bin/sh\nprintf 'test-host\\n'\n",
            # Logs every invocation; `print` answers the way launchd does for
            # an unloaded service (exit 113, "Could not find service"), so a
            # label reads as stopped AND provably idle, and `bootout` reports
            # the service was there to stop.
            "launchctl": (
                "#!/bin/sh\n"
                'printf \'%s\\n\' "$*" >>"$FAKE_LAUNCHCTL_LOG"\n'
                'if [ "$1" = print ]; then\n'
                '  echo "Could not find service \\"$2\\" in domain" >&2; exit 113\n'
                "fi\n"
                "exit 0\n"
            ),
            "nohup": "#!/bin/sh\nprintf '%s\\n' \"$*\" >>\"$FAKE_NOHUP_LOG\"\n",
        }.items():
            script = fake_bin / name
            script.write_text(body)
            script.chmod(0o755)

        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "PATH": f"{fake_bin}:{env['PATH']}",
                "FAKE_LAUNCHCTL_LOG": str(launchctl_log),
                "FAKE_NOHUP_LOG": str(root / "nohup.log"),
                "TARTCI_POOL_STATE_FILE": str(root / "state"),
                "TARTCI_POOL_PARTICIPATION_FILE": str(root / "participation"),
                "TARTCI_POOL_TRANSITION_LOCK": str(root / "lock"),
                "TARTCI_POOL_PERSISTENT_HOLD_FILE": str(root / "hold"),
            }
        )
        return agents, launchctl_log, env

    def _pool(self, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(ROOT / "tartci"), "pool", *args],
            cwd=ROOT, env=env, text=True, capture_output=True, check=False,
        )

    @staticmethod
    def _receipt(*labels: str) -> dict:
        return {
            "schema": 3,
            "plists": {f"{label}.plist": {"sha256": "x"} for label in labels},
            "persistent_plists": {},
        }

    # ── the regression ──────────────────────────────────────────────────────

    def test_pool_off_does_not_stop_a_runner_it_cannot_restore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, log, env = self._host(
                root,
                receipt=self._receipt(self.FLEET_LABEL),
                labels=(self.FLEET_LABEL, self.UNOWNED_PERSISTENT, self.UNOWNED_LEGACY),
            )
            proc = self._pool(env, "off")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            calls = log.read_text()

            # Control: the transition ran and did stop what it owns. Without
            # this, "the unowned runner was not touched" would also be the
            # reading for a `pool off` that did nothing at all.
            self.assertIn(f"bootout gui/{os.getuid()}/{self.FLEET_LABEL}", calls)
            self.assertIn(f"disable gui/{os.getuid()}/{self.FLEET_LABEL}", calls)

            # The finding: neither unowned service was stopped, and — the part
            # that made recovery non-obvious — neither was left `disabled` in
            # the launchd user domain, where a bare `bootstrap` fails with an
            # uninformative "Input/output error".
            for label in (self.UNOWNED_PERSISTENT, self.UNOWNED_LEGACY):
                self.assertNotIn(f"bootout gui/{os.getuid()}/{label}", calls)
                self.assertNotIn(f"disable gui/{os.getuid()}/{label}", calls)

    def test_undrain_reverses_only_a_drain(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, log, env = self._host(
                root, receipt=self._receipt(self.FLEET_LABEL),
                labels=(self.FLEET_LABEL, self.UNOWNED_PERSISTENT))
            # Control: undrain refuses unless the pool is draining.
            refused = self._pool(env, "undrain")
            self.assertEqual(refused.returncode, 5)
            self.assertFalse(log.exists() and "enable" in log.read_text())
            (root / "state").write_text("draining\n")
            (root / "participation").write_text("0\n")
            proc = self._pool(env, "undrain")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual((root / "state").read_text(), "on\n")
            self.assertEqual((root / "participation").read_text(), "1\n")
            calls = log.read_text()
            self.assertIn(f"enable gui/{os.getuid()}/{self.FLEET_LABEL}", calls)
            self.assertNotIn(self.UNOWNED_PERSISTENT, calls)
            for verb in ("bootstrap", "bootout", "kickstart"):
                self.assertNotIn(verb, calls)

    def _breaker(self, root: Path, value: dict | None = None) -> Path:
        path = root / "home" / ".tartci" / "state" / "runner-breaker" / "breaker.json"
        if value is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(value))
        return path

    def test_undrain_resets_the_runner_breaker(self) -> None:
        # The runner breaker drains a host whose guest runners never reach
        # GitHub (m5 on a travel network); `pool undrain` is its reset.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, _, env = self._host(root, receipt=self._receipt(self.FLEET_LABEL),
                                   labels=(self.FLEET_LABEL,))
            breaker = self._breaker(root, {"state": "open", "streak": [{"vm": "v", "at": 1}],
                                           "drain": {"by_breaker": True}, "trips": [{"at": "t", "cause": "never_connected"}]})
            (root / "state").write_text("draining\n")
            (root / "participation").write_text("0\n")
            proc = self._pool(env, "undrain")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual((root / "state").read_text(), "on\n")
            value = json.loads(breaker.read_text())
            self.assertEqual((value["state"], value["streak"]), ("closed", []))
            self.assertEqual(value["trips"], [{"at": "t", "cause": "never_connected"}], "trip history is kept")

    def test_undrain_resets_a_breaker_whose_own_drain_was_refused(self) -> None:
        # The capacity floor can refuse the breaker's drain; the breaker then
        # holds the lanes by itself with the pool still on. Undrain must still
        # reset it, or there is no manual reset at all.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, log, env = self._host(root, receipt=self._receipt(self.FLEET_LABEL),
                                     labels=(self.FLEET_LABEL,))
            breaker = self._breaker(root, {"state": "open", "streak": [],
                                           "drain": {"by_breaker": False, "rc": 11}})
            proc = self._pool(env, "undrain")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("runner breaker reset", proc.stdout)
            self.assertEqual(json.loads(breaker.read_text())["state"], "closed")
            self.assertFalse(log.exists() and "enable" in log.read_text(),
                             "nothing to undrain: no agent was touched")

    def test_undrain_resets_a_malformed_breaker_file_while_the_pool_is_on(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, _, env = self._host(root, receipt=self._receipt(self.FLEET_LABEL),
                                   labels=(self.FLEET_LABEL,))
            breaker = self._breaker(root, {"state": "closed", "streak": [],
                                           "evidence": [{"vm": "v"}]})
            proc = self._pool(env, "undrain")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("runner breaker reset", proc.stdout)
            self.assertEqual(json.loads(breaker.read_text())["state"], "closed")
            self.assertNotIn("evidence", json.loads(breaker.read_text()))

    def test_an_operator_drain_is_never_the_breakers_to_lift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, _, env = self._host(root, receipt=self._receipt(self.FLEET_LABEL),
                                   labels=(self.FLEET_LABEL,))
            breaker = self._breaker(root, {"state": "open", "streak": [],
                                           "drain": {"by_breaker": True}})
            proc = self._pool(env, "drain")
            self.assertEqual((root / "state").read_text(), "draining\n", proc.stderr)
            self.assertFalse(json.loads(breaker.read_text())["drain"]["by_breaker"])

    def test_pool_off_names_every_runner_it_left_alone(self) -> None:
        # Leaving a lane running is only safe if it is said out loud: the 2026
        # outages were invisible because the plist stayed on disk and nothing
        # reported the lane as out of scope.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, _, env = self._host(
                root,
                receipt=self._receipt(self.FLEET_LABEL),
                labels=(self.FLEET_LABEL, self.UNOWNED_PERSISTENT),
            )
            proc = self._pool(env, "off")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("not touched by pool off", proc.stdout)
            self.assertIn(self.UNOWNED_PERSISTENT, proc.stdout)
            self.assertIn("pool on", proc.stdout)

    def test_pool_drain_does_not_disable_a_runner_it_cannot_restore(self) -> None:
        # `launchctl disable` survives a reboot and is exactly what `pool on`
        # reverses — for receipted services only. Drain carries the same
        # asymmetry as off and needs the same scope.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, log, env = self._host(
                root,
                receipt=self._receipt(self.FLEET_LABEL),
                labels=(self.FLEET_LABEL, self.UNOWNED_PERSISTENT),
            )
            proc = self._pool(env, "drain")
            calls = log.read_text() if log.exists() else ""
            self.assertIn(f"disable gui/{os.getuid()}/{self.FLEET_LABEL}", calls)
            self.assertNotIn(f"disable gui/{os.getuid()}/{self.UNOWNED_PERSISTENT}", calls)
            self.assertIn(self.UNOWNED_PERSISTENT, proc.stdout)

    def test_unmanaged_host_still_stops_every_runner_agent(self) -> None:
        # No receipt and no fleet plists: `pool on` enumerates and activates
        # every runner agent there, so `off` stopping all of them is already
        # symmetric. Scoping must not quietly strip an unmanaged host of its
        # ability to opt out.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, log, env = self._host(
                root,
                receipt=None,
                labels=(self.UNOWNED_PERSISTENT, self.UNOWNED_LEGACY),
            )
            proc = self._pool(env, "off")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            calls = log.read_text()
            for label in (self.UNOWNED_PERSISTENT, self.UNOWNED_LEGACY):
                self.assertIn(f"bootout gui/{os.getuid()}/{label}", calls)
            self.assertNotIn("not touched by pool off", proc.stdout)

    def test_pool_status_reports_which_runners_a_transition_owns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, _, env = self._host(
                root,
                receipt=self._receipt(self.FLEET_LABEL),
                labels=(self.FLEET_LABEL, self.UNOWNED_PERSISTENT),
            )
            proc = self._pool(env, "status", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            owned = {
                row["label"]: row["pool_owned"]
                for row in json.loads(proc.stdout)["runners"]
            }
            self.assertEqual(
                owned,
                {self.FLEET_LABEL: True, self.UNOWNED_PERSISTENT: False},
            )

    # ── the ownership helpers ───────────────────────────────────────────────

    def _owned(self, agents: Path, receipt: Path | None) -> list[str]:
        env = {"TARTCI_POOL_FLEET_RECEIPT": str(receipt) if receipt else "/nonexistent"}
        proc = _bash(f"source {LIB}; tartci_pool_owned_runner_agents {agents}", env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.split()

    def test_receipt_services_reads_lane_and_persistent_plists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            receipt = Path(td) / "receipt.json"
            receipt.write_text(
                json.dumps(
                    {
                        "schema": 4,
                        "plists": {f"{self.FLEET_LABEL}.plist": {}},
                        "persistent_plists": {
                            "actions.runner.danielraffel-pulp.pulp-preamble-m5.plist": {}
                        },
                    }
                )
            )
            proc = _bash(f"source {LIB}; tartci_pool_receipt_services {receipt}")
            self.assertEqual(
                sorted(proc.stdout.split()),
                sorted(
                    [
                        self.FLEET_LABEL,
                        "actions.runner.danielraffel-pulp.pulp-preamble-m5",
                    ]
                ),
                proc.stderr,
            )

    def test_declared_persistent_runner_is_owned_and_stoppable(self) -> None:
        # The inverse guard: a persistent Actions runner the profile declares
        # IS receipted, so `pool on` restores it and `pool off` must still stop
        # it. Scoping must not turn every actions.runner.* service untouchable.
        declared = "actions.runner.danielraffel-pulp.pulp-preamble-m5"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            receipt = self._receipt(self.FLEET_LABEL)
            receipt["persistent_plists"] = {f"{declared}.plist": {"sha256": "x"}}
            _, log, env = self._host(
                root,
                receipt=receipt,
                labels=(self.FLEET_LABEL, declared, self.UNOWNED_PERSISTENT),
            )
            proc = self._pool(env, "off")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            calls = log.read_text()
            self.assertIn(f"bootout gui/{os.getuid()}/{declared}", calls)
            self.assertNotIn(f"bootout gui/{os.getuid()}/{self.UNOWNED_PERSISTENT}", calls)

    def test_unreadable_receipt_falls_back_to_tartcis_own_fleet_plists(self) -> None:
        # A fleet host whose receipt is corrupt can still be stopped, but only
        # over the plists tartci renders itself. Anything else keeps its own
        # authority until the receipt is repaired — the safe direction, since
        # the failure mode being fixed is stopping too much.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agents = root / "agents"
            agents.mkdir()
            for label in (self.FLEET_LABEL, self.UNOWNED_PERSISTENT):
                (agents / f"{label}.plist").write_text("<plist/>")
            receipt = root / "receipt.json"
            receipt.write_text("{ this is not json")
            self.assertEqual(self._owned(agents, receipt), [self.FLEET_LABEL])

    def test_receipt_naming_an_uninstalled_service_owns_nothing_extra(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agents = root / "agents"
            agents.mkdir()
            (agents / f"{self.FLEET_LABEL}.plist").write_text("<plist/>")
            receipt = root / "receipt.json"
            receipt.write_text(
                json.dumps(
                    self._receipt(self.FLEET_LABEL, f"{self.FLEET_LABEL}.slot2")
                )
            )
            self.assertEqual(self._owned(agents, receipt), [self.FLEET_LABEL])

    def test_membership_survives_pipefail_and_a_long_set(self) -> None:
        # `printf | grep -Fxq` reports FAILURE for a match under `set -o
        # pipefail` once the set outgrows the pipe buffer: grep exits on the
        # first match and printf takes SIGPIPE. The repo already carries one
        # scar from that shape (tartci_pool_agent_loaded); the ownership probe
        # must not reintroduce it, and it is size-dependent, so prove it on a
        # set far larger than a pipe buffer with the hit at the very front.
        # The set is built inside the shell, not passed through argv: Linux caps
        # a single argument at 128 KiB (MAX_ARG_STRLEN) where macOS does not, so
        # handing it over as an argument passes locally and dies in CI with
        # `Argument list too long`.
        target = self.UNOWNED_PERSISTENT
        proc = _bash(
            f"source {LIB}\n"
            "set -o pipefail\n"
            "haystack=\"$(awk 'BEGIN { print \"" + target + "\"; "
            'for (i = 0; i < 20000; i++) printf "filler.label.%05d\\n", i }\')"\n'
            f'printf \'%s\\n\' "$haystack" | grep -Fxq "{target}"; legacy=$?\n'
            f'tartci_pool_label_in_set "{target}" "$haystack"; current=$?\n'
            'tartci_pool_label_in_set absent.label "$haystack"; miss=$?\n'
            'echo legacy=$legacy current=$current miss=$miss bytes=${#haystack}\n'
        )
        fields = dict(f.split("=") for f in proc.stdout.strip().split())
        # Control: the set really is far larger than any pipe buffer, and the
        # pipeline shape really does fail on a match at this size — so a passing
        # `current` is evidence about the helper, not about the host.
        self.assertGreater(int(fields["bytes"]), 256 * 1024, proc.stderr)
        self.assertNotEqual(fields["legacy"], "0", proc.stderr)
        self.assertEqual(fields["current"], "0", proc.stderr)
        self.assertEqual(fields["miss"], "1", proc.stderr)

    def test_membership_matches_whole_labels_only(self) -> None:
        for label, haystack, expected in (
            ("a.b", "a.b\nc.d", "rc=0"),
            ("a.b", "a.b.slot2\nc.d", "rc=1"),  # prefix must not match
            ("b", "a.b\nc.d", "rc=1"),          # suffix must not match
            ("a.b", "", "rc=1"),
        ):
            with self.subTest(label=label, haystack=haystack):
                proc = _bash(
                    f"source {LIB}; tartci_pool_label_in_set "
                    f"{shlex.quote(label)} {shlex.quote(haystack)}; echo rc=$?"
                )
                self.assertEqual(proc.stdout.strip(), expected, proc.stderr)

    def test_host_with_no_runner_agents_owns_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            agents = Path(td) / "agents"
            agents.mkdir()
            self.assertEqual(self._owned(agents, None), [])

    # ── drift guards ────────────────────────────────────────────────────────

    @staticmethod
    def _raw_enumerations(body: str) -> list[str]:
        """Lines calling the unscoped enumeration, not the owned/unowned pair."""
        return [
            line.strip()
            for line in body.splitlines()
            if re.search(r"(?<![\w-])tartci_pool_runner_agents\b", line)
        ]

    def test_only_read_only_surfaces_enumerate_unowned_runner_agents(self) -> None:
        # The defect was a single enumeration call in a destructive loop, so
        # catch the next one at the source: name every place the unscoped
        # enumeration may still be called, and require the rest to go through
        # the receipt-owned subset.
        source = (ROOT / "tartci").read_text()
        on_off = source.index("    on|off)")
        drain = source.index("    drain)", on_off)
        watch = source.index("    _drain-watch)", drain)
        status = source.index("    status)", watch)

        # `on` on an unmanaged host activates the full enumeration; that IS the
        # restorative set, which is why `off` may mirror it there.
        self.assertEqual(
            self._raw_enumerations(source[on_off:drain]),
            ['activation_agents="$(tartci_pool_runner_agents "$agents_dir")"'],
        )
        # Nothing destructive may widen its own scope.
        self.assertEqual(self._raw_enumerations(source[drain:watch]), [])
        self.assertEqual(self._raw_enumerations(source[watch:status]), [])
        # Control: `status` reports the full inventory on purpose, so a scan
        # that finds nothing anywhere is a broken scan, not a clean repo.
        self.assertNotEqual(self._raw_enumerations(source[status:]), [])

    def test_the_drain_watcher_bootouts_only_receipt_owned_listeners(self) -> None:
        helper = LIB.read_text()
        start = helper.index("tartci_pool_quiesce_persistent_agents_unlocked()")
        end = helper.index("tartci_pool_quiesce_persistent_agents()", start)
        body = helper[start:end]
        self.assertIn("launchctl bootout", body)  # control: it is destructive
        self.assertEqual(self._raw_enumerations(body), [])

    def test_destructive_loops_iterate_the_receipt_owned_set(self) -> None:
        source = (ROOT / "tartci").read_text()
        on_off = source.index("    on|off)")
        drain = source.index("    drain)", on_off)
        status = source.index("    status)", drain)

        # `off` shares its loop with `on`; the ternary picks the enumeration.
        transition = source[on_off:drain]
        self.assertIn(
            '|| tartci_pool_owned_runner_agents "$agents_dir")', transition
        )
        self.assertNotIn('|| tartci_pool_runner_agents "$agents_dir")', transition)

        drain_body = source[drain:status]
        self.assertIn('$(tartci_pool_owned_runner_agents "$agents_dir")', drain_body)
        self.assertNotIn('$(tartci_pool_runner_agents "$agents_dir")', drain_body)

        # The drain watcher bootouts a persistent listener; same scope.
        self.assertIn(
            'persistent="$(tartci_pool_owned_runner_agents "$dir" | grep',
            LIB.read_text(),
        )

    def test_pool_ownership_reads_the_same_receipt_keys_activation_prints(self) -> None:
        # `pool on` activates `macos_fleet_lanes.py verify-installed
        # --print-services`. The ownership helper re-reads that receipt
        # structurally rather than re-running the heavyweight verification, so
        # the two must name the same keys. A new owned key added there without
        # teaching the pool helper would silently shrink `off` again.
        lanes = (ROOT / "scripts" / "macos_fleet_lanes.py").read_text()
        start = lanes.index("if args.print_services:")
        block = lanes[start:start + 400]
        printed = {
            key for key in ("plists", "persistent_plists") if f'"{key}"' in block
        }
        self.assertEqual(printed, {"plists", "persistent_plists"}, block)
        self.assertNotIn("receipt_value[\"lane", block)

        helper = LIB.read_text()
        start = helper.index("tartci_pool_receipt_services()")
        end = helper.index("tartci_pool_fleet_managed()", start)
        self.assertIn('for key in ("plists", "persistent_plists"):', helper[start:end])


if __name__ == "__main__":
    unittest.main(verbosity=2)
