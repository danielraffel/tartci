import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import anywhere


class AnywhereTests(unittest.TestCase):
    def test_candidates_rank_lease_headroom_and_exclude_reserved_hosts(self):
        statuses = {
            "m1": {"capacity": {"available_cores": 4}},
            "m3": {"capacity": {"available_cores": 12}},
            "m5": {"capacity": {"available_cores": 8}},
            "m5s": {"capacity": {"available_cores": 99}},
        }
        self.assertEqual(anywhere.candidates(statuses, ["m1", "m3", "m5", "m5s"]), ["m3", "m5", "m1"])

    def test_headroom_is_the_tighter_of_free_and_background_cores(self):
        self.assertEqual(anywhere.headroom({"capacity": {"available_cores": 12, "background_available_cores": 3}}), 3)
        self.assertEqual(anywhere.headroom({"capacity": {"available_cores": 5}}), 5)
        self.assertIsNone(anywhere.headroom({"capacity": {"available_cores": "many"}}))
        self.assertIsNone(anywhere.headroom({}))

    def test_refusal_falls_through_and_exit_code_propagates(self):
        statuses = {"m1": {"capacity": {"available_cores": 4}}, "m3": {"capacity": {"available_cores": 12}}}
        refused = subprocess.CompletedProcess([], 75, "", "refused")
        success = subprocess.CompletedProcess([], 17, "output", "error")
        calls = []

        def execute(host, command):
            calls.append(host)
            return refused if host == "m3" else success

        result = anywhere.place(
            "/repo", "deadbeef", ["false"], ["m1", "m3"],
            probe=lambda host: subprocess.CompletedProcess([], 0, json.dumps(statuses[host]), ""),
            execute=execute,
            sleep=lambda _: None,
        )
        self.assertEqual(result, 17)
        self.assertEqual(calls, ["m3", "m1"])

    def test_no_reachable_host_returns_75_without_running_anything(self):
        calls = []
        result = anywhere.place(
            "/repo", "deadbeef", ["true"], ["m1", "m5s"],
            probe=lambda host: subprocess.CompletedProcess([], 255, "", "unreachable"),
            execute=lambda host, command: calls.append(host),
        )
        self.assertEqual(result, 75)
        self.assertEqual(calls, [])

    def test_remote_command_uses_exact_commit_worktree(self):
        command = anywhere.remote_build("/repo", "0123456789abcdef", ["sh", "-c", "exit 7"])
        self.assertIn("git -C \"$repo\" fetch --quiet origin 0123456789abcdef", command)
        self.assertIn("worktree add --detach", command)
        self.assertIn("leased-build -- sh -c 'exit 7'", command)
        self.assertNotIn("exec ", command, "exec would discard the EXIT trap that removes the worktree")

    def test_remote_command_removes_the_worktree_and_keeps_the_exit_code(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            fake = root / "bin"
            fake.mkdir()
            (fake / "leased-build").write_text('#!/bin/sh\nshift\nexec "$@"\n')
            (fake / "leased-build").chmod(0o755)
            git = lambda *a, cwd=repo: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()
            repo.mkdir()
            git("init", "-q")
            git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "c")
            commit = git("rev-parse", "HEAD")
            git("remote", "add", "origin", str(repo))
            env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}", "TMPDIR": td}
            run = subprocess.run(["sh", "-c", anywhere.remote_build(str(repo), commit, ["sh", "-c", "exit 7"])],
                                 env=env, capture_output=True, text=True)
            self.assertEqual(run.returncode, 7, run.stderr)
            self.assertEqual(list(root.glob("tartci-anywhere-*")), [])
            self.assertNotIn("tartci-anywhere", git("worktree", "list"))


if __name__ == "__main__":
    unittest.main()
