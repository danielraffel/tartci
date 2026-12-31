"""Exercise both direct macOS build transports without starting a VM."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
RUN = ROOT / "providers/tart-macos/run.sh"

CLIENT = r'''
import json
import os
from pathlib import Path
import sys

state = Path(os.environ["STATE"])
program = Path(sys.argv[0]).name
args = sys.argv[1:]
with (state / "events").open("a") as log:
    print(json.dumps([program, *args]), file=log)
if program == "tart":
    if args == ["run", "--help"]:
        print("  --no-graphics\n  --no-audio")
    elif args[0] == "run":
        if os.environ.get("BOOT_FAILS"):
            sys.exit(17)
        os.execv("/bin/sleep", ["sleep", "45"])
    elif args[0] == "ip":
        print("test-guest")
    elif args[0] == "exec" and args[1] != "-i":
        assert args == ["exec", "test-clone", "/usr/bin/id", "-un"]
        if os.environ.get("BOOT_FAILS"):
            sys.exit(1)
        if os.environ.get("RETRY") and not (state / "retried").exists():
            (state / "retried").touch()
            sys.exit(1)
        print(os.environ.get("USER_REPLY", "admin"))
    elif args[0] == "exec":
        assert args[1:4] == ["-i", "test-clone", "/usr/bin/env"]
        (state / "guest").write_bytes(sys.stdin.buffer.read())
        sys.exit(int(os.environ.get("BUILD_RC", "0")))
    else:
        assert args[0] in ("clone", "stop", "delete")
elif program == "ssh":
    if args[-1] != "true":
        (state / "guest").write_bytes(sys.stdin.buffer.read())
        sys.exit(int(os.environ.get("BUILD_RC", "0")))
else:
    assert program in ("sleep", "ccache")
'''


class DirectTransport(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for name in ("tart", "ssh", "sleep", "ccache"):
            p = self.root / name
            p.write_text("#!/usr/bin/env python3\n" + CLIENT)
            p.chmod(0o700)
        self.env = {
            "HOME": str(self.root),
            "STATE": str(self.root),
            "TARTCI_VM_SSH_KEY": str(self.root / "test-identity"),
            "PATH": f"{self.root}:{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin",
        }

    def build(self, *args, **env):
        result = subprocess.run(
            ["/bin/bash", str(RUN), "--vm", "test-clone", "--src", str(self.root), *args],
            env={**self.env, **env}, capture_output=True, text=True, timeout=30)
        self.events = [json.loads(s) for s in (self.root / "events").read_text().splitlines()]
        self.assertIn(["tart", "delete", "test-clone"], self.events)
        self.agent = [e for e in self.events if e[:2] == ["tart", "exec"]]
        self.ssh = [e for e in self.events if e[0] == "ssh"]
        self.ips = [e for e in self.events if e[:2] == ["tart", "ip"]]
        return result

    def test_boot_log_uses_a_portable_template_and_is_cleaned_up(self):
        # Exercise GNU mktemp on Macs with coreutils as well as on Linux CI.
        gnu = shutil.which("gmktemp")
        if gnu:
            (self.root / "mktemp").symlink_to(gnu)
        temp = self.root / "temporary logs"
        temp.mkdir()
        result = self.build("--guest-agent", TMPDIR=str(temp))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(temp.glob("tart-macos-run*")), [])

    def test_ssh_stays_the_default(self):
        result = self.build(BUILD_RC="17")
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(self.agent, [])
        self.assertEqual(len(self.ips), 1)
        self.assertEqual(len(self.ssh), 2)
        for invocation in self.ssh:
            self.assertIn(self.env["TARTCI_VM_SSH_KEY"], invocation)
            self.assertIn("admin@test-guest", invocation)
        self.assertIn("ctest --test-dir", (self.root / "guest").read_text())

    def test_retry_and_build_failure_never_use_ssh(self):
        setting = "-DNOTE=builder's -DOTHER=two"
        result = self.build("--guest-agent", "--cmake-args", setting, RETRY="1",
                            BUILD_RC="37", USER_REPLY="builder", TARTCI_VM_USER="builder")
        self.assertEqual(result.returncode, 37, result.stderr)
        self.assertEqual(self.ssh + self.ips, [])
        self.assertNotIn(self.env["TARTCI_VM_SSH_KEY"], json.dumps(self.events))
        self.assertEqual(len(self.agent), 3)
        self.assertIn("CMAKE_ARGS=" + setting, self.agent[-1])
        self.assertEqual(self.agent[-1][-1], "builder")
        self.assertIn("ctest --test-dir", (self.root / "guest").read_text())

    def test_wrong_account_stops_before_streaming_the_build(self):
        result = self.build("--guest-agent", USER_REPLY="somebody-else")
        self.assertIn("configured VM user", result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.ssh + self.ips, [])
        self.assertEqual(len(self.agent), 1)
        self.assertFalse((self.root / "guest").exists())

    def test_boot_failure_stops_without_network_fallback(self):
        result = self.build("--guest-agent", BOOT_FAILS="1")
        self.assertIn("did not become ready", result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.ssh + self.ips, [])
        self.assertFalse((self.root / "guest").exists())

    def test_build_rechecks_the_account_before_reading_stdin(self):
        result = self.build("--guest-agent")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ssh + self.ips, [])
        self.assertEqual(len(self.agent), 2)
        # Run only the account check with a harmless replacement for the build.
        command = self.agent[-1][4:]
        self.assertEqual(command[0], "/usr/bin/env")
        actual = subprocess.check_output(["/usr/bin/id", "-un"], text=True).strip()
        for user, expected in ((actual, 0), (actual + "-changed", 1)):
            proc = subprocess.run([*command[:-1], user], input="echo marker\n",
                                  capture_output=True, text=True, timeout=5)
            self.assertEqual(proc.returncode, expected, proc.stderr)
            self.assertEqual(proc.stdout, "" if expected else "marker\n")


if __name__ == "__main__":
    unittest.main()
