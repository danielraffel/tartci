import json
import subprocess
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

    def test_refusal_falls_through_and_exit_code_propagates(self):
        statuses = {host: {"capacity": {"available_cores": 8}} for host in ("m1", "m3")}
        refused = subprocess.CompletedProcess([], 75, "", "refused")
        success = subprocess.CompletedProcess([], 17, "output", "error")
        calls = []

        def execute(host, command):
            calls.append(host)
            return refused if host == "m3" else success

        with mock.patch.object(anywhere, "candidates", return_value=["m3", "m1"]):
            with mock.patch.object(anywhere, "headroom", side_effect=lambda status: status["capacity"]["available_cores"]):
                result = anywhere.place(
                    "/repo", "deadbeef", ["false"], ["m3", "m1"],
                    probe=lambda host: subprocess.CompletedProcess([], 0, json.dumps(statuses[host]), ""),
                    execute=execute,
                    sleep=lambda _: None,
                )
        self.assertEqual(result, 17)
        self.assertEqual(calls, ["m3", "m1"])

    def test_remote_command_uses_exact_commit_worktree(self):
        command = anywhere.remote_build("/repo", "0123456789abcdef", ["sh", "-c", "exit 7"])
        self.assertIn("git -C \"$repo\" fetch --quiet origin 0123456789abcdef", command)
        self.assertIn("worktree add --detach", command)
        self.assertIn("exec leased-build -- sh -c 'exit 7'", command)


if __name__ == "__main__":
    unittest.main()
