from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "providers/tart-macos/slot-mac.lib.sh"
RUNNER = ROOT / "providers/tart-macos/runner.sh"


def call(function: str, *args: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["bash", "-c", f'source "{LIB}"; {function} "$@"', "_", *args],
        text=True, capture_output=True, check=True, env=env,
    )
    return result.stdout.strip()


class SlotMacTests(unittest.TestCase):
    def test_stable_unique_and_locally_administered(self) -> None:
        values = [call("tartci_slot_mac", "m5", slot) for slot in ("pulp-gate-1", "pulp-gate-2")]
        self.assertEqual(values, [call("tartci_slot_mac", "m5", "pulp-gate-1"), values[1]])
        self.assertNotEqual(values[0], values[1])
        for value in values:
            octets = [int(part, 16) for part in value.split(":")]
            self.assertEqual(len(octets), 6)
            self.assertEqual(octets[0] & 2, 2)
            self.assertEqual(octets[0] & 1, 0)

    def test_config_is_updated_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            vm = Path(directory) / "vms" / "job"
            vm.mkdir(parents=True)
            config = vm / "config.json"
            config.write_text(json.dumps({"cpuCount": 2}), encoding="utf-8")
            env = os.environ | {"TART_HOME": directory}
            mac = call("tartci_slot_mac", "m5", "pulp-gate-1")
            subprocess.run(
                ["bash", "-c", f'source "{LIB}"; tartci_set_tart_vm_mac job "$1"', "_", mac],
                env=env, check=True, capture_output=True, text=True,
            )
            self.assertEqual(json.loads(config.read_text())["macAddress"], mac)

    def test_clone_path_sets_mac_after_clone(self) -> None:
        body = RUNNER.read_text(encoding="utf-8")
        clone = body.index("tartci_vm_lease_guard_run tart clone")
        apply = body.index("tartci_set_tart_vm_mac", clone)
        self.assertLess(clone, apply)


if __name__ == "__main__":
    unittest.main()
