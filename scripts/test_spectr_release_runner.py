"""Host-only signing and release label isolation contracts; no real signing."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import plistlib
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import spectr_release_runner as release

ROOT = Path(__file__).resolve().parent.parent


class SigningBoundaryTests(unittest.TestCase):
    def registration(self, labels=None):
        return {"id": 42, "name": "spectr-release-host", "status": "online", "busy": False,
                "labels": [{"id": i, "name": name, "type": "custom" if name == "spectr-release" else "read-only"}
                           for i, name in enumerate(labels or sorted(release.LABELS))]}

    def test_host_registration_excludes_every_build_and_gate_label(self):
        release.validate_registration(self.registration(), 42)
        for label in ("spectr-build", "spectr-build-vm", "spectr-gate-fast", "pulp-gate-fast", "unknown"):
            with self.subTest(label=label), self.assertRaises(ValueError):
                release.validate_registration(self.registration([*release.LABELS, label]), 42)
        for value in ({}, {"id": 42, "labels": []}, self.registration(["spectr-release"])):
            with self.assertRaises(ValueError):
                release.validate_registration(value, 42)

    def test_only_protected_release_dispatch_can_reach_host_signing(self):
        env = dict(GITHUB_REPOSITORY=release.REPO, GITHUB_WORKFLOW="Spectr Release",
                   GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/heads/release/v1.0.14",
                   GITHUB_REF_PROTECTED="true")
        release.validate_job(env)
        for key, value in (("GITHUB_EVENT_NAME", "pull_request"), ("GITHUB_EVENT_NAME", "merge_group"),
                           ("GITHUB_REF", "refs/heads/feature"), ("GITHUB_REF_PROTECTED", "false"),
                           ("GITHUB_REPOSITORY", "other/repo"), ("GITHUB_WORKFLOW", "Spectr M5 Product Acceptance")):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                release.validate_job(dict(env, **{key: value}))
        with self.assertRaises(ValueError):
            release.validate_job({})

    def test_guest_release_fails_before_checkout_but_acceptance_can_run(self):
        hook = ROOT / "providers/tart-macos/guest-signing-preflight.sh"
        for workflow in release.WORKFLOWS | {"Spectr M5 Product Acceptance"}:
            result = subprocess.run(["/bin/bash", str(hook)], capture_output=True, text=True,
                                    env={"GITHUB_REPOSITORY": release.REPO, "GITHUB_WORKFLOW": workflow})
            self.assertEqual(result.returncode, 78 if workflow in release.WORKFLOWS else 0)
            if workflow in release.WORKFLOWS:
                self.assertIn("this runner cannot sign", result.stderr)
        source = (ROOT / "providers/tart-macos/runner.sh").read_text()
        self.assertIn("ACTIONS_RUNNER_HOOK_JOB_STARTED=%s/.tartci/bin/guest-signing-preflight.sh", source)
        self.assertIn('<"$TARTCI_ROOT/providers/tart-macos/guest-signing-preflight.sh"', source)

    def test_guest_sources_and_rendered_profiles_have_no_signing_paths(self):
        forbidden = r"(?i)(?:signing_secrets_root|signing_keychain_root|signing-secrets|signing-keychains|/secrets|Keychains|\.p8\b)"
        for path in (ROOT / "providers/tart-macos/runner.sh", ROOT / "scripts/macos_fleet_lanes.py"):
            with self.subTest(path=path):
                source = path.read_text()
                if path.suffix == ".py":
                    tree = ast.parse(source)
                    source = ast.get_source_segment(source, next(node for node in tree.body
                                                                 if isinstance(node, ast.FunctionDef) and node.name == "lane_plist"))
                self.assertIsNone(re.search(forbidden, source), str(path))
    def test_preflight_never_runs_real_tools_or_exposes_doctor_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / ".runner").write_text(json.dumps({"agentId": 42, "gitHubUrl": f"https://github.com/{release.REPO}"}))
            results = [subprocess.CompletedProcess([], 0, "0\n"),
                       subprocess.CompletedProcess([], 0, json.dumps(self.registration())),
                       subprocess.CompletedProcess([], 1)]
            with patch.object(release.platform, "system", return_value="Darwin"), \
                    patch.object(release.platform, "machine", return_value="arm64"), \
                    patch.object(release.subprocess, "run", side_effect=results) as run:
                with self.assertRaisesRegex(ValueError, "host pulp ship doctor failed"):
                    release.preflight(directory, Path("/installed/pulp"), Path("/installed/ghapp"), Path("/trusted/pulp"))
                doctor = run.call_args_list[-1]
                self.assertEqual(doctor.args[0], ["/installed/pulp", "ship", "doctor"])
                self.assertEqual(doctor.kwargs["stdout"], subprocess.DEVNULL)
                self.assertEqual(doctor.kwargs["stderr"], subprocess.DEVNULL)
                self.assertEqual(doctor.kwargs["timeout"], 60)
                self.assertEqual(doctor.kwargs["cwd"], Path("/trusted/pulp"))

    def test_vm_and_unknown_host_refuse_before_registration_or_signing(self):
        for output in ("1\n", "", "unknown"):
            with patch.object(release.platform, "system", return_value="Darwin"), \
                    patch.object(release.platform, "machine", return_value="arm64"), \
                    patch.object(release.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)) as run:
                with self.assertRaisesRegex(ValueError, "virtual machines are forbidden"):
                    release.preflight(Path("/unused"), Path("/unused/pulp"), Path("/unused/ghapp"), Path("/trusted/pulp"))
                self.assertEqual(run.call_count, 1)

    def test_failed_preflight_never_starts_listener(self):
        with patch.object(release, "preflight", side_effect=ValueError("this runner cannot sign")), \
                patch.object(release.os, "execve") as start, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(release.main(["--runner-dir", "/unused", "--pulp", "/installed/pulp",
                                           "--github-cli", "/installed/ghapp", "--pulp-root", "/trusted/pulp"]), 78)
            start.assert_not_called()

    def test_native_service_uses_preflight_wrapper(self):
        template = ROOT / "launchd/actions.runner.danielraffel-spectr.spectr-release-native.plist.template"
        body = plistlib.loads(template.read_bytes())
        self.assertEqual(body["ProgramArguments"][:2],
                         ["/usr/bin/python3", "$SUPPORT_ROOT/scripts/spectr_release_runner.py"])
        self.assertEqual(body["ThrottleInterval"], 300)
        self.assertTrue(body["KeepAlive"])

    def test_listener_gets_installed_job_hook(self):
        with patch.object(release, "preflight"), patch.object(release.os, "chdir"), \
                patch.object(release.os, "execve", side_effect=SystemExit(0)) as start:
            with self.assertRaises(SystemExit):
                release.main(["--runner-dir", "/runner", "--pulp", "/installed/pulp", "--github-cli", "/installed/ghapp", "--pulp-root", "/trusted/pulp"])
            env = start.call_args.args[2]
            self.assertEqual(Path(env["ACTIONS_RUNNER_HOOK_JOB_STARTED"]), ROOT / "scripts/spectr-release-job-start.sh")
            self.assertEqual(env["TARTCI_RELEASE_PULP"], "/installed/pulp")
            self.assertEqual(start.call_args.args[0], "/runner/run.sh")


if __name__ == "__main__":
    unittest.main()
