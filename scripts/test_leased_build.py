import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "leased-build"

FAKE_TARTCI = r"""#!/bin/bash
if [ "$2" = acquire ]; then
  printf '%s\n' "$*" >> "$FAKE_TARTCI_LOG"
  [ -z "${FAKE_ACQUIRE_STDERR:-}" ] || printf '%s\n' "$FAKE_ACQUIRE_STDERR" >&2
  if [ -n "${FAKE_QUIET:-}" ]; then
    printf '%s' '{"ok": false, "reason": "quiet_window", "message": "host is in a quiet window until 2099-01-01T00:00:00Z (measurement); retry after 2099-01-01T00:00:00Z"}'
    exit 75
  fi
  printf '{"ok": true, "lease": {"lease_size_cores": %s}}' "${FAKE_GRANT:-1}"
fi
if [ "$2" = heartbeat ] && [ -n "${FAKE_REVOKED:-}" ]; then
  printf '%s' '{"ok": true, "revoked": true, "reason": "lease_revoked"}'
fi
exit 0
"""


class LeasedBuildTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.log = root / "acquire.log"
        fake = root / "bin" / "tartci"
        fake.parent.mkdir()
        fake.write_text(FAKE_TARTCI)
        fake.chmod(0o755)
        self.env = {**os.environ, "PATH": f"{fake.parent}:{os.environ['PATH']}",
                    "FAKE_TARTCI_LOG": str(self.log)}
        self.env.pop("LEASED_BUILD_ID", None)
        self.env.pop("LEASED_BUILD_CLASS", None)

    def run_wrapper(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(SCRIPT), *args], text=True, capture_output=True,
                              env={**self.env, **env}, timeout=60)

    def test_check_class_asks_for_one_core_with_a_one_core_floor(self) -> None:
        result = self.run_wrapper("--class", "check", "--cores", "8", "--", "sh", "-c",
                                  'echo "$CMAKE_BUILD_PARALLEL_LEVEL"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "1")
        line = self.log.read_text()
        self.assertIn("--cores 1 --min-cores 1", line)
        self.assertIn("--class check", line)
        self.assertNotIn("--allow-floor", line)

    def test_acquire_warnings_reach_the_agent_on_stderr(self) -> None:
        # Report-mode policy warnings are printed by `leases acquire` on stderr.
        warning = "tartci (external_only_mode=report, would refuse): path on the internal volume"
        result = self.run_wrapper("--", "true", FAKE_ACQUIRE_STDERR=warning)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(warning, result.stderr)
        self.assertNotIn(warning, result.stdout)

    def test_background_class_keeps_its_two_core_floor(self) -> None:
        result = self.run_wrapper("--", "true", FAKE_GRANT="4")
        self.assertEqual(result.returncode, 0, result.stderr)
        line = self.log.read_text()
        self.assertIn("--cores 8 --min-cores 2", line)
        self.assertIn("--class background", line)
        self.assertIn("--allow-floor", line)

    def test_unknown_class_is_refused(self) -> None:
        result = self.run_wrapper("--class", "bogus", "--", "true")
        self.assertEqual(result.returncode, 2)
        self.assertIn("background, interactive or check", result.stderr)

    def test_class_from_environment(self) -> None:
        result = self.run_wrapper("--", "true", LEASED_BUILD_CLASS="check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--cores 1 --min-cores 1", self.log.read_text())

    def test_quiet_refusal_prints_deadline_and_exits_75(self) -> None:
        result = self.run_wrapper("--wait-secs", "0", "--", "true", FAKE_QUIET="1")
        self.assertEqual(result.returncode, 75)
        self.assertIn("quiet window until 2099-01-01T00:00:00Z (measurement)", result.stderr)
        self.assertIn("retry after 2099-01-01T00:00:00Z", result.stderr)

    def test_revoked_lease_exits_with_infra_code(self) -> None:
        result = self.run_wrapper(
            "--", "sh", "-c", "sleep 0.2", FAKE_REVOKED="1", LEASED_BUILD_HEARTBEAT_SECS="0.01"
        )
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("revoked for gate demand", result.stderr)


if __name__ == "__main__":
    unittest.main()
