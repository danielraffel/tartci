#!/usr/bin/env python3
"""The Linux lane's signed JIT runner attestation (providers/tart-linux/jit-attest.lib.sh).

The supervisor signs the GitHub runner id of each minted JIT runner so a job
can tell its runner from a persistent one registered with the same labels and
a lookalike name. These tests sign with a throwaway key and verify with
`ssh-keygen -Y verify`, the same check the workflow runs in the guest.
"""
from __future__ import annotations

import copy
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
LIB = ROOT / "providers/tart-linux/jit-attest.lib.sh"
RUNNER = ROOT / "providers/tart-linux/runner.sh"
PROFILE = ROOT / "profiles/m5studio-macos-fleet.toml"
NAMESPACE = "tartci-jit-attest-v1"
REPO = "danielraffel/fleet-handbook"


def lib(script: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", f"set -u; source {LIB}; {script}"],
                          env={**os.environ, **(env or {})}, capture_output=True,
                          text=True, timeout=30, check=False)


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class SignAndVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.key = self.tmp / "key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.key)],
                       check=True)
        self.key.chmod(0o600)
        self.out = self.tmp / "out"
        self.out.mkdir()

    def sign(self, runner_id: str = "635", key: Path | None = None) -> subprocess.CompletedProcess:
        return lib(f'tartci_jit_attest_sign "{self.out}" {REPO} m5studio-fleet-handbook-ci '
                   f'{runner_id} linux-ephr-4242-1 self-hosted,Linux,ARM64,fleet-handbook-ci '
                   f'fleet-handbook-linux-build 300',
                   {"TARTCI_JIT_ATTEST_KEY": str(key or self.key)})

    def verify(self, pub: Path) -> subprocess.CompletedProcess:
        signers = self.tmp / "allowed_signers"
        signers.write_text(f"tartci {pub.read_text().split()[0]} {pub.read_text().split()[1]}\n")
        with open(self.out / "jit-attestation", "rb") as payload:
            return subprocess.run(
                ["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", "tartci",
                 "-n", NAMESPACE, "-s", str(self.out / "jit-attestation.sig")],
                stdin=payload, capture_output=True, timeout=30, check=False)

    def test_signed_statement_binds_the_runner_id_and_verifies(self) -> None:
        proc = self.sign()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = (self.out / "jit-attestation").read_text()
        self.assertTrue(text.startswith("tartci-jit-attestation v1\n"))
        fields = dict(line.split("=", 1) for line in text.splitlines()[1:])
        self.assertEqual(fields["runner_id"], "635")
        self.assertEqual(fields["runner_name"], "linux-ephr-4242-1")
        self.assertEqual(fields["repo"], REPO)
        self.assertEqual(int(fields["expires"]) - int(fields["issued"]), 300 + 900)
        self.assertEqual(self.verify(Path(f"{self.key}.pub")).returncode, 0)

    def test_another_key_does_not_verify(self) -> None:
        other = self.tmp / "other"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(other)], check=True)
        self.assertEqual(self.sign(key=other).returncode, 0)
        self.assertNotEqual(self.verify(Path(f"{self.key}.pub")).returncode, 0)

    def test_an_edited_statement_does_not_verify(self) -> None:
        self.assertEqual(self.sign().returncode, 0)
        path = self.out / "jit-attestation"
        path.write_text(path.read_text().replace("runner_id=635", "runner_id=636"))
        self.assertNotEqual(self.verify(Path(f"{self.key}.pub")).returncode, 0)

    def test_a_missing_or_malformed_runner_id_is_not_signed(self) -> None:
        for bad in ("", "null", "0", "63a5", "1;id"):
            with self.subTest(runner_id=bad):
                shutil.rmtree(self.out)
                self.out.mkdir()
                self.assertNotEqual(self.sign(runner_id=f"'{bad}'").returncode, 0)
                self.assertFalse((self.out / "jit-attestation.sig").exists())

    def test_payload_refuses_values_that_could_forge_a_line(self) -> None:
        proc = lib("tartci_jit_attest_payload 'o/r\nrunner_id=1' lane 5 n l g 1 2")
        self.assertNotEqual(proc.returncode, 0)
        proc = lib("tartci_jit_attest_payload o/r lane 5 n l g 2 1")
        self.assertNotEqual(proc.returncode, 0, "expires must follow issued")


class KeyCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.key = self.tmp / "key"
        self.key.write_text("k")

    def problem(self, path: str) -> subprocess.CompletedProcess:
        return lib("tartci_jit_attest_key_problem", {"TARTCI_JIT_ATTEST_KEY": path})

    def test_private_key_passes(self) -> None:
        self.key.chmod(0o600)
        self.assertEqual(self.problem(str(self.key)).returncode, 0)

    def gnu_stat_path(self) -> str:
        # GNU stat: `-f` is filesystem status (exits 0, prints unrelated text), `-c` is the format flag.
        shim = self.tmp / "bin"
        shim.mkdir()
        real = shutil.which("stat")
        (shim / "stat").write_text(
            '#!/bin/sh\n'
            'if [ "$1" = "-f" ]; then echo "  File: \\"$3\\"  ID: 0 Namelen: 255"; exit 0; fi\n'
            'if [ "$1" = "-c" ]; then\n'
            f'  {real} -c "$2" "$3" 2>/dev/null && exit 0\n'  # the real stat is GNU on Linux hosts
            f'  case "$2" in %a) exec {real} -f %Lp "$3";; %u) exec {real} -f %u "$3";; esac\n'  # BSD on macOS
            'fi\nexit 1\n')
        (shim / "stat").chmod(0o755)
        return f"{shim}:{os.environ['PATH']}"

    def test_gnu_stat_semantics_are_handled(self) -> None:
        env = {"TARTCI_JIT_ATTEST_KEY": str(self.key), "PATH": self.gnu_stat_path()}
        self.key.chmod(0o600)
        self.assertEqual(lib("tartci_jit_attest_key_problem", env).returncode, 0)
        self.key.chmod(0o644)
        self.assertNotEqual(lib("tartci_jit_attest_key_problem", env).returncode, 0)

    def test_each_weak_key_is_refused(self) -> None:
        self.key.chmod(0o644)
        self.assertNotEqual(self.problem(str(self.key)).returncode, 0)
        self.key.chmod(0o600)
        link = self.tmp / "link"
        link.symlink_to(self.key)
        self.assertNotEqual(self.problem(str(link)).returncode, 0)
        self.assertNotEqual(self.problem(str(self.tmp / "absent")).returncode, 0)
        self.assertNotEqual(self.problem("relative/key").returncode, 0)

    def test_supervisor_refuses_to_start_with_a_weak_key(self) -> None:
        self.key.chmod(0o644)
        text = RUNNER.read_text()
        self.assertIn('die "invalid JIT attestation configuration', text)
        start = text.index("if tartci_jit_attest_enabled; then\n  attest_problem")
        self.assertLess(start, text.index('if [ "$LOOP" = 1 ]; then\n  # Only a loop'),
                        "the key is checked before the loop serves any job")


class RunnerWiringTests(unittest.TestCase):
    text = RUNNER.read_text()

    def test_mint_captures_the_runner_id_with_the_config(self) -> None:
        self.assertIn('--jq \'"\\(.runner.id) \\(.encoded_jit_config)"\'', self.text)
        self.assertIn('jit_runner_id="${jit%% *}"', self.text)

    def test_attestation_is_written_before_the_runner_starts_and_fails_closed(self) -> None:
        sign = self.text.index('tartci_jit_attest_sign "$logdir"')
        launch = self.text.index('./run.sh --jitconfig')
        mint = self.text.index("actions/runners/generate-jitconfig")
        self.assertLess(mint, sign)
        self.assertLess(sign, launch)
        block = self.text[sign:launch]
        failure = block[:block.index("note \"[$i] JIT attestation signed")]
        self.assertIn("discard_current_linux_vm", failure)
        self.assertIn("return 1", failure)
        self.assertRegex(block, r"jit-attestation\.sig")

    def test_lanes_without_a_key_are_unchanged(self) -> None:
        self.assertEqual(lib("tartci_jit_attest_enabled", {"TARTCI_JIT_ATTEST_KEY": ""}).returncode, 1)


class ProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        try:
            import tomllib  # noqa: F401
        except ModuleNotFoundError:
            raise unittest.SkipTest("profiles need tomllib")
        import macos_fleet_lanes
        cls.m = macos_fleet_lanes

    def test_a_lane_renders_its_attestation_key(self) -> None:
        # The profile does not enable the gate yet (rule first, data later), so
        # the key is injected here rather than read from the profile.
        key = "/Users/example/.config/tartci/jit-attest/fleet-handbook-ci"
        data = copy.deepcopy(self.m.load(PROFILE))
        for lane in data["linux_lane"]:
            lane["jit_attest_key"] = key
        self.m.validate_linux_lanes(data)
        envs = [plistlib.loads(v)["EnvironmentVariables"]
                for k, v in self.m.rendered_plists(data).items() if "linux-fleet" in k]
        # Every fleet-handbook lane signs with one key; each statement names its
        # own lane's labels, which the workflows require.
        self.assertEqual([e.get("TARTCI_JIT_ATTEST_KEY") for e in envs], [key] * len(envs))

    def test_a_key_outside_a_config_directory_is_refused(self) -> None:
        for bad in ("/tmp/key", "/Users/example/.config/../key", 5,
                    "/Users/example/.config/", "relative/.config/key"):
            with self.subTest(key=bad):
                data = copy.deepcopy(self.m.load(PROFILE))
                data["linux_lane"][0]["jit_attest_key"] = bad
                with self.assertRaises(ValueError):
                    self.m.validate_linux_lanes(data)

    def test_the_key_is_optional(self) -> None:
        data = copy.deepcopy(self.m.load(PROFILE))
        for lane in data["linux_lane"]:
            lane.pop("jit_attest_key", None)
        self.m.validate_linux_lanes(data)
        envs = [plistlib.loads(v)["EnvironmentVariables"]
                for k, v in self.m.rendered_plists(data).items() if "linux-fleet" in k]
        self.assertTrue(all("TARTCI_JIT_ATTEST_KEY" not in e for e in envs))


if __name__ == "__main__":
    unittest.main()
