#!/usr/bin/env python3
"""Run the host-native Spectr release listener with a signing preflight."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import subprocess
import sys

from python_child import child_python

REPO = "danielraffel/spectr"
LABELS = {"self-hosted", "macOS", "ARM64", "spectr-release"}
WORKFLOWS = {"Spectr Release", "Spectr Intel installer backfill"}


def validate_registration(registration: dict, runner_id: int) -> None:
    labels = registration.get("labels")
    if (registration.get("id") != runner_id or not isinstance(labels, list)
            or any(not isinstance(label, dict) for label in labels)
            or len(labels) != len(LABELS)
            or {label.get("name") for label in labels} != LABELS):
        raise ValueError("release runner must carry only self-hosted, macOS, ARM64, spectr-release")


def validate_job(env: dict) -> None:
    if (env.get("GITHUB_REPOSITORY") != REPO
            or env.get("GITHUB_WORKFLOW") not in WORKFLOWS
            or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or not env.get("GITHUB_REF", "").startswith("refs/heads/release/v")
            or env.get("GITHUB_REF_PROTECTED") != "true"):
        raise ValueError("signing requires a dispatched Spectr release on a protected release branch")


def preflight(runner_dir: Path, pulp: Path, github_cli: Path, pulp_root: Path) -> None:
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise ValueError("signing requires the native Apple silicon release host")
    probe = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.hv_vmm_present"],
                           capture_output=True, text=True, timeout=10, check=True)
    if probe.stdout.strip() != "0":
        raise ValueError("this runner cannot sign: virtual machines are forbidden")
    # .runner contains the registration ID, not the runner credential.
    metadata = json.loads((runner_dir / ".runner").read_text())
    runner_id = metadata.get("agentId")
    if (type(runner_id) is not int or runner_id <= 0
            or metadata.get("gitHubUrl", "").rstrip("/") != f"https://github.com/{REPO}"):
        raise ValueError("runner registration must belong to danielraffel/spectr")
    result = subprocess.run([str(github_cli), "api", f"repos/{REPO}/actions/runners/{runner_id}"],
                            capture_output=True, text=True, timeout=30, check=True)
    validate_registration(json.loads(result.stdout), runner_id)
    # The installed host CLI owns signing checks. Never expose its diagnostic output.
    result = subprocess.run([str(pulp), "ship", "doctor"], cwd=pulp_root,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    if result.returncode:
        raise ValueError("this runner cannot sign: host pulp ship doctor failed; repair host signing configuration")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runner-dir", type=Path, required=True)
    parser.add_argument("--pulp", type=Path, required=True)
    parser.add_argument("--github-cli", type=Path, required=True)
    parser.add_argument("--pulp-root", type=Path, required=True)
    parser.add_argument("--job-start", action="store_true")
    args = parser.parse_args(argv)
    try:
        if not all(path.is_absolute() for path in (args.runner_dir, args.pulp, args.github_cli, args.pulp_root)):
            raise ValueError("runner directory and installed tool paths must be absolute")
        if args.job_start:
            validate_job(os.environ)
        preflight(args.runner_dir, args.pulp, args.github_cli, args.pulp_root)
        if args.job_start:
            return 0
        script = Path(__file__).resolve()
        env = dict(os.environ, ACTIONS_RUNNER_HOOK_JOB_STARTED=str(script.with_name("spectr-release-job-start.sh")),
                   TARTCI_RELEASE_PYTHON=child_python(), TARTCI_RELEASE_PREFLIGHT=str(script),
                   TARTCI_RELEASE_RUNNER_DIR=str(args.runner_dir), TARTCI_RELEASE_PULP=str(args.pulp),
                   TARTCI_RELEASE_GITHUB_CLI=str(args.github_cli), TARTCI_RELEASE_PULP_ROOT=str(args.pulp_root))
        os.chdir(args.runner_dir)
        os.execve(str(args.runner_dir / "run.sh"), [str(args.runner_dir / "run.sh")], env)
    except ValueError as exc:
        print(f"tartci: {exc}", file=sys.stderr)
    except (OSError, subprocess.SubprocessError):
        print("tartci: this runner cannot sign: host preflight could not be verified", file=sys.stderr)
    return 78


if __name__ == "__main__":
    sys.exit(main())
