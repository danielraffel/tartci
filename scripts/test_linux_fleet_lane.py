#!/usr/bin/env python3
"""The isolated Linux fleet lane: runner contract, guest checks, profile, alarm.

A [[linux_lane]] serves one workflow of a repository whose PR code is
untrusted. These tests pin what makes that safe: a bounded job time, no host
mount, Softnet, a hardened guest login, golden checks before registration, a
profile schema that refuses anything wider, and an alarm for a queued job.
"""
from __future__ import annotations

import copy
import json
import os
import plistlib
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
    "TARTCI_LINUX_MIN_RUNNER_VERSION": "2.333.0",
    "TARTCI_LINUX_MAX_JOB_SECS": "3600",
}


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


class IsolationConfigTests(unittest.TestCase):
    def problems(self, env: dict, labels: str = LANE_LABELS, workflow: str = "ci",
                 priority: str = "vm") -> subprocess.CompletedProcess:
        script = (f"source {MONITOR}; source {VM_LEASE} >/dev/null 2>&1; source {ISOLATION}; "
                  f"tartci_linux_lane_config_problems '{labels}' '{workflow}' '{priority}'")
        clean = {k: v for k, v in os.environ.items() if not k.startswith("TARTCI_LINUX_")}
        return subprocess.run(["bash", "-c", script], env={**clean, **env},
                              capture_output=True, text=True, check=False)

    def test_strict_contract_passes(self) -> None:
        proc = self.problems(STRICT_ENV)
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_unset_knobs_keep_the_pulp_lane_unchanged(self) -> None:
        self.assertEqual(self.problems({}).returncode, 0)

    def test_isolated_lane_refuses_each_weakening(self) -> None:
        weakenings = {
            "TARTCI_LINUX_HOST_CACHE": "1",
            "TARTCI_LINUX_GUEST_NET": "shared",
            "TARTCI_LINUX_GUEST_HARDEN": "0",
            "TARTCI_LINUX_GOLDEN_CHECKS": "",
            "TARTCI_LINUX_MAX_JOB_SECS": "",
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

    def test_malformed_values_fail_closed(self) -> None:
        for key, value in (("TARTCI_LINUX_HOST_CACHE", "no"), ("TARTCI_LINUX_GUEST_NET", "bridged"),
                           ("TARTCI_LINUX_GOLDEN_CHECKS", "../x"),
                           ("TARTCI_LINUX_MIN_RUNNER_VERSION", "latest"),
                           ("TARTCI_LINUX_MAX_JOB_SECS", "soon"),
                           ("TARTCI_LINUX_ISOLATED_LANE", "yes")):
            with self.subTest(key=key):
                self.assertEqual(self.problems({**STRICT_ENV, key: value}).returncode, 1)

    def run_options(self, env: dict) -> list[str]:
        clean = {k: v for k, v in os.environ.items() if not k.startswith("TARTCI_LINUX_")}
        proc = subprocess.run(
            ["bash", "-c", f"source {ISOLATION}; tartci_linux_tart_run_options /cache/ccache-linux"],
            env={**clean, **env}, capture_output=True, text=True, check=True)
        return proc.stdout.split()

    def test_isolated_lane_boots_softnet_with_no_host_mount(self) -> None:
        """C1/C2: no --dir at all; Softnet blocks guest-to-guest and LAN."""
        self.assertEqual(self.run_options(STRICT_ENV), ["--net-softnet"])
        self.assertEqual(self.run_options({}), ["--dir=ccache:/cache/ccache-linux"])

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
    def fake_guest(self, root: Path, *, sshd_t: str, passwd_status: str) -> dict:
        bin_dir = root / "bin"
        bin_dir.mkdir(exist_ok=True)
        write_exe(bin_dir / "sudo", '[ "$1" = -n ] && shift\nexec "$@"\n')
        write_exe(bin_dir / "install", "exit 0\n")
        write_exe(bin_dir / "chmod", "exit 0\n")
        write_exe(bin_dir / "systemctl", "exit 0\n")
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
        (home / ".ssh/authorized_keys").write_text("ssh-ed25519 AAAA host\n")
        bin_dir = root / "bin"
        bin_dir.mkdir()
        # PATH is this directory alone, so a host jq or gh cannot pass a check.
        for tool in ("awk", "tr", "bash"):
            (bin_dir / tool).symlink_to(next(
                str(Path(d) / tool) for d in ("/usr/bin", "/bin") if (Path(d) / tool).exists()))
        for tool in ("jq", "gh", "git", "usermod"):
            write_exe(bin_dir / tool, "exit 0\n")
        write_exe(bin_dir / "sudo", "exit 0\n")
        write_exe(bin_dir / "python3", "echo 3.12.3\n")
        write_exe(bin_dir / "uname", "echo aarch64\n")
        write_exe(home / "actions-runner/bin/Runner.Listener", "echo 2.338.2\n")
        os_release = root / "os-release"
        os_release.write_text('ID=ubuntu\nVERSION_ID="24.04"\n')
        if mutate:
            mutate(root, home, bin_dir, os_release)
        env = {"PATH": str(bin_dir), "HOME": str(home),
               "TARTCI_GOLDEN_OS_RELEASE": str(os_release)}
        return subprocess.run(["/bin/bash", str(CHECKS), "fleet-ci", "2.333.0"], env=env,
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
            "old python": lambda r, h, b, o: write_exe(b / "python3", "echo 3.10.12\n"),
            "old runner": lambda r, h, b, o: write_exe(
                h / "actions-runner/bin/Runner.Listener", "echo 2.320.0\n"),
            "not 24.04": lambda r, h, b, o: o.write_text('ID=ubuntu\nVERSION_ID="26.04"\n'),
            "registered runner": lambda r, h, b, o: (h / "actions-runner/.credentials").write_text("{}"),
            "ssh key": lambda r, h, b, o: (h / ".ssh/id_ed25519").write_text("KEY"),
            "gh token": lambda r, h, b, o: ((h / ".config/gh").mkdir(parents=True),
                                            (h / ".config/gh/hosts.yml").write_text("x")),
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

    def test_m5studio_lane_is_declared_disabled_and_not_rendered(self) -> None:
        data = self.data()
        lane = data["linux_lane"][0]
        self.assertEqual(lane["repo"], "danielraffel/fleet-handbook")
        self.assertEqual(lane["workflow"], "ci")
        self.assertEqual(lane["labels"], LANE_LABELS.split(","))
        self.assertFalse(lane["enabled"])
        self.assertFalse(any("linux-fleet" in name for name in self.m.rendered_plists(data)))

    def test_enabled_lane_renders_the_isolation_contract(self) -> None:
        data = self.data()
        data["linux_lane"][0]["enabled"] = True
        plists = {k: plistlib.loads(v) for k, v in self.m.rendered_plists(data).items()
                  if "linux-fleet" in k}
        self.assertEqual(len(plists), 2)
        for value in plists.values():
            env = value["EnvironmentVariables"]
            for key, expected in STRICT_ENV.items():
                self.assertEqual(env[key], expected, key)
            self.assertEqual(env["TARTCI_LAUNCH_PROVIDER"], "linux")
            self.assertEqual(env["TARTCI_VM_LEASE_PRIORITY"], "vm")
            self.assertEqual(env["TARTCI_RUNNER_LABELS"], LANE_LABELS)
            self.assertEqual(env["TARTCI_RUNNER_WORKFLOW_NAME"], "ci")
            self.assertEqual(env["TARTCI_RUNNER_REPO"], "danielraffel/fleet-handbook")
            self.assertNotIn("TARTCI_CI_CACHE", env)
            self.assertTrue(value["ProgramArguments"][0].endswith("tartci-launcher"))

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
            "two workflows": mutated(workflow="ci,Review verdict"),
            "big vm": mutated(vm_cores=4),
            "three vms": mutated(supervisors=3),
            "no max job": mutated(max_job_seconds=KeyError),
            "unbounded job": mutated(max_job_seconds=86400 * 5),
            "no alarm": mutated(queued_alarm_seconds=KeyError),
            "unknown key": mutated(host_cache=True),
            "priority key": mutated(priority="gate"),
            "bad checks": mutated(golden_checks="none"),
            "enabled string": mutated(enabled="yes"),
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    self.check(data)


class QueueAlarmTests(unittest.TestCase):
    LANE = {"host": "m5studio", "id": "fleet-handbook-ci", "repo": "o/r", "workflow": "ci",
            "labels": LANE_LABELS.split(","), "queued_alarm_seconds": 1800}
    NOW = 1_800_000_000.0

    def stamp(self, age: float) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.NOW - age))

    def fake_run(self, jobs: list[dict], fail: bool = False):
        def run(argv, **kwargs):
            if fail:
                return subprocess.CompletedProcess(argv, 1, "", "boom")
            path = argv[2]
            if "/jobs" in path:
                out = {"jobs": jobs}
            elif "status=queued" in path:
                out = {"workflow_runs": [{"id": 7, "name": "ci"}, {"id": 8, "name": "other"}]}
            else:
                out = {"workflow_runs": []}
            return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")
        return run

    def alarm(self, jobs, fail=False):
        sent = []
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        out = __import__("linux_lane_queue_alarm").alert_pass(
            now=self.NOW, lanes=[self.LANE], run=self.fake_run(jobs, fail),
            notify=lambda state, key, text: sent.append((key, text)) or {"sent": True},
            state_dir=Path(temp.name))
        return out, sent

    def job(self, age, labels=LANE_LABELS, status="queued", job_id=1):
        return {"id": job_id, "name": "tests", "status": status, "run_id": 7,
                "labels": labels.split(","), "created_at": self.stamp(age)}

    def test_job_queued_past_the_threshold_alarms_once(self) -> None:
        out, sent = self.alarm([self.job(2400), self.job(60, job_id=2)])
        self.assertEqual(len(sent), 1)
        self.assertIn("m5studio/fleet-handbook-ci:1", sent[0][0])
        self.assertEqual(len(out["overdue"]["m5studio/fleet-handbook-ci"]), 1)

    def test_young_running_or_foreign_jobs_do_not_alarm(self) -> None:
        _, sent = self.alarm([self.job(600), self.job(4000, status="in_progress"),
                              self.job(4000, labels="ubuntu-latest")])
        self.assertEqual(sent, [])

    def test_reads_only_enabled_lanes_from_the_profiles(self) -> None:
        try:
            import tomllib  # noqa: F401
        except ModuleNotFoundError:
            self.skipTest("3.11-only: the alarm reads profiles with tomllib")
        alarm = __import__("linux_lane_queue_alarm")
        self.assertEqual(alarm.enabled_lanes([PROFILE]), [])
        with tempfile.TemporaryDirectory() as temp:
            enabled = Path(temp) / "x-macos-fleet.toml"
            enabled.write_text(PROFILE.read_text().replace("enabled = false", "enabled = true"))
            lanes = alarm.enabled_lanes([enabled])
        self.assertEqual([(lane["host"], lane["id"], lane["queued_alarm_seconds"]) for lane in lanes],
                         [("m5studio", "fleet-handbook-ci", 1800)])

    def test_failed_read_is_reported_not_silent(self) -> None:
        out, sent = self.alarm([], fail=True)
        self.assertEqual(sent, [])
        self.assertIn("m5studio/fleet-handbook-ci", out["failed"])


if __name__ == "__main__":
    unittest.main()
