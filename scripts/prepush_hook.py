#!/usr/bin/env python3
"""Run TartCI's fast push checks on the commits Git is about to send."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from prepush_select import select


class PushCheckError(Exception):
    pass


def git(*args, **kwargs):
    return subprocess.run(["git", *args], stdout=subprocess.PIPE, check=True, **kwargs).stdout


def pushed_changes(lines, remote):
    changes = {}
    for line in lines:
        fields = line.split()
        if len(fields) != 4:
            raise PushCheckError("invalid ref update from Git")
        local_ref, local_oid, remote_ref, remote_oid = fields
        if (not remote_ref.startswith("refs/") or
                (local_ref == "(delete)") != (local_oid == "0" * len(local_oid)) or
                len(local_oid) != len(remote_oid) or
                any(not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid)
                    for oid in (local_oid, remote_oid))):
            raise PushCheckError("invalid ref update from Git")
        if local_ref == "(delete)" or local_oid == remote_oid:
            continue

        tip = git("rev-parse", "--verify", local_oid + "^{commit}").decode().strip()
        base = remote_oid
        if base == "0" * len(base):
            base = new_ref_base(tip, remote)

        paths = git("diff", "--name-only", "--no-renames", "-z", base, tip, "--")
        if paths:
            changes.setdefault(tip, set()).update(os.fsdecode(paths).rstrip("\0").split("\0"))
    return changes


def new_ref_base(tip, remote):
    # A new ref has no old tip. Use remote main's common history when available.
    main_ref = f"refs/remotes/{remote}/main"
    result = subprocess.run(["git", "show-ref", "--verify", "--quiet", main_ref])
    if result.returncode != 1:
        result.check_returncode()
    if result.returncode == 0:
        common = subprocess.run(
            ["git", "merge-base", tip, main_ref], stdout=subprocess.PIPE, text=True
        )
        if common.returncode != 1:
            common.check_returncode()
            return common.stdout.strip()
    return git("hash-object", "-t", "tree", "--stdin", input=b"").decode().strip()


def check_snapshot(tip, paths, snapshot, env):
    # Read the pushed tree into an independent index. The caller's working
    # files can differ from the pushed commit even when its checkout is clean.
    git("update-ref", "--no-deref", "HEAD", tip, cwd=snapshot, env=env)
    git("read-tree", "--reset", "-u", tip, cwd=snapshot, env=env)

    def check(name, *args):
        try:
            subprocess.run(args, cwd=snapshot, env=env, check=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise PushCheckError(f"{name} failed for {tip}") from exc

    check("scripts/lint.sh", "bash", "scripts/lint.sh")
    modules = select(paths, root=snapshot)
    if modules:
        runner = "scripts/prepush_unittest.py"
        try:
            python = subprocess.check_output(
                [sys.executable, runner, "pick-tomllib-python"],
                cwd=snapshot, env=env, text=True,
            ).strip()
        except subprocess.CalledProcessError as exc:
            raise PushCheckError("unit tests require Python 3.11+ with tomllib") from exc
        check("unit tests (" + ", ".join(modules) + ")", python, runner, "run", *modules)


def main(remote):
    try:
        changes = pushed_changes(sys.stdin, remote)
        if not changes:
            print("[pre-push] no changed files")
            return 0

        env = os.environ.copy()
        for name in git("rev-parse", "--local-env-vars").decode().splitlines():
            env.pop(name, None)
        env.pop("PREPUSH_PROCESS_INSPECTION_RESTRICTED", None)
        with tempfile.TemporaryDirectory(prefix="tartci-pre-push-") as tmp:
            env["PYTHONPYCACHEPREFIX"] = str(Path(tmp) / "pycache")
            for tip, paths in changes.items():
                snapshot = Path(tmp) / tip
                git("clone", "--shared", "--no-checkout", "--quiet", ".", str(snapshot), env=env)
                check_snapshot(tip, paths, snapshot, env)
    except (PushCheckError, OSError, subprocess.CalledProcessError) as exc:
        print(f"[pre-push] push refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
