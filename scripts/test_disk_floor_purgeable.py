#!/usr/bin/env python3
"""VM admission counts macOS-purgeable space on both host layouts.

m5studio, 2026-12-16: the boot Data volume read 14 GB free in `df` while
macOS reported 516 GB available for important usage (502 GB of it purgeable).
Every pulp-gate lease was refused `disk_capacity_insufficient` for hours: the
floor probe in vm-lease.lib.sh used raw `df`, and disk_available's 20 GiB raw
floor would have discarded the 516 GB reading anyway. Admission now uses
disk_available's admission raw floor (5 GiB) and records which number it used
(`free_source`).

Layouts covered:
  (a) the Tart store on an external volume, home and logs on the boot disk
      (m3, m5studio);
  (b) the Tart store on the boot disk beside home (m1, m5).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import testing_support  # noqa: E402,F401
import disk_available as da  # noqa: E402
import home_volume_floor as hvf  # noqa: E402
import lease_disk as ld  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LEASE_HELPER = ROOT / "providers" / "common" / "vm-lease.lib.sh"
STATE_HELPER = ROOT / "providers" / "common" / "vm-state.lib.sh"
GIB = 1024 ** 3
TOTAL = 1858 * GIB


def usage(raw_gib: float, total: int = TOTAL):
    free = int(raw_gib * GIB)
    return types.SimpleNamespace(total=total, free=free, used=total - free)


class Purgeable(unittest.TestCase):
    def setUp(self) -> None:
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        env = mock.patch.dict(os.environ, {
            "TARTCI_DISK_PURGEABLE": "1",
            "TARTCI_DISK_CACHE_FILE": str(Path(cache.name) / "cache.json")})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TARTCI_DISK_RAW_FLOOR_GB", None)

    def important(self, gib):
        patcher = mock.patch.object(da, "important_free_bytes",
                                    return_value=None if gib is None else int(gib * GIB))
        patcher.start()
        self.addCleanup(patcher.stop)


class MeasureTests(Purgeable):
    def test_admission_counts_purgeable_when_raw_is_14_gb(self) -> None:
        self.important(516)
        value = da.measure("/", 14 * GIB, TOTAL, raw_floor=da.admission_raw_floor_bytes())
        self.assertEqual(value["available_bytes"], 516 * GIB)
        self.assertEqual(value["free_source"], "important_usage")

    def test_negative_control_the_readiness_floor_discards_the_reading(self) -> None:
        # The 20 GiB raw floor, which admission used to inherit, takes 14 GB as is.
        self.important(516)
        value = da.measure("/", 14 * GIB, TOTAL)
        self.assertEqual(value["available_bytes"], 14 * GIB)
        self.assertEqual(value["free_source"], "raw_floor")

    def test_cf_failure_falls_back_to_df(self) -> None:
        self.important(None)
        value = da.measure("/", 14 * GIB, TOTAL, raw_floor=da.admission_raw_floor_bytes())
        self.assertEqual(value["available_bytes"], 14 * GIB)
        self.assertEqual(value["free_source"], "df")

    def test_raw_free_under_the_admission_floor_is_taken_as_is(self) -> None:
        self.important(516)
        value = da.measure("/", 3 * GIB, TOTAL, raw_floor=da.admission_raw_floor_bytes())
        self.assertEqual(value["available_bytes"], 3 * GIB)
        self.assertEqual(value["free_source"], "raw_floor")

    def test_the_admission_floor_is_configurable(self) -> None:
        self.important(516)
        with mock.patch.dict(os.environ, {"TARTCI_DISK_RAW_FLOOR_GB": "16"}):
            self.assertEqual(da.admission_raw_floor_bytes(), 16 * GIB)
            value = da.measure("/", 14 * GIB, TOTAL, raw_floor=da.admission_raw_floor_bytes())
        self.assertEqual(value["free_source"], "raw_floor")
        with mock.patch.dict(os.environ, {"TARTCI_DISK_RAW_FLOOR_GB": "junk"}):
            self.assertEqual(da.admission_raw_floor_bytes(), 5 * GIB)

    def test_admission_kb_cli_prints_kib_and_source(self) -> None:
        self.important(516)
        out = []
        with mock.patch.object(da.shutil, "disk_usage", return_value=usage(14)), \
                mock.patch("builtins.print", side_effect=lambda *a, **k: out.append((a, k))):
            self.assertEqual(da.main(["admission-kb", "/"]), 0)
        stdout = [a[0] for a, k in out if k.get("file") is None]
        self.assertEqual(stdout, [f"{516 * GIB // 1024}\timportant_usage"])


class LeaseDiskTests(Purgeable):
    def test_vm_store_lease_admits_on_purgeable_space(self) -> None:
        self.important(516)
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(ld.shutil, "disk_usage", return_value=usage(14)):
            probe = ld._disk_probe_impl(directory)
        self.assertEqual(probe["free_bytes"], 516 * GIB)
        self.assertEqual(probe["free_source"], "important_usage")
        capacity = ld.disk_capacity([], probe, 24 * GIB, 25 * GIB)
        self.assertGreaterEqual(capacity["free_bytes"], capacity["required_bytes"])
        self.assertEqual(capacity["free_source"], "important_usage")


class HomeVolumeTests(Purgeable):
    def judge(self, raw_gib, important_gib):
        self.important(important_gib)
        with tempfile.TemporaryDirectory() as store, \
                mock.patch.object(hvf.shutil, "disk_usage", return_value=usage(raw_gib)):
            return hvf.judge("/", Path(store), 1_000_000.0, store_device="external",
                             device=lambda _path: "boot")

    def test_home_volume_counts_purgeable_space(self) -> None:
        result = self.judge(14, 516)
        self.assertEqual(result["state"], "ok", result)
        self.assertEqual(result["free_source"], "important_usage")

    def test_home_volume_falls_back_to_df(self) -> None:
        result = self.judge(14, None)
        self.assertEqual(result["state"], "below", result)
        self.assertEqual(result["free_source"], "df")


# The shell stub runs the real disk_available.main with statfs and the
# important-usage reading faked per directory from FAKE_DISK (JSON
# {dir: [raw_gib, important_gib or null]}); df is faked from the same table.
DRIVER = textwrap.dedent("""
    import json, os, sys, types
    sys.path.insert(0, sys.argv[1])
    import disk_available as da
    table = json.loads(os.environ["FAKE_DISK"])
    def lookup(path):
        path = os.path.realpath(str(path))
        for root, value in table.items():
            if path == os.path.realpath(root) or path.startswith(os.path.realpath(root) + "/"):
                return value
        raise OSError("no fake disk for " + path)
    G = 1024 ** 3
    def disk_usage(path):
        raw = int(lookup(path)[0] * G)
        return types.SimpleNamespace(total=4096 * G, free=raw, used=4096 * G - raw)
    da.shutil.disk_usage = disk_usage
    def important(path, timeout=0):
        value = lookup(path)[1]
        return None if value is None else int(value * G)
    da.important_free_bytes = important
    raise SystemExit(da.main(sys.argv[2:]))
""")


class LayoutMatrixTests(unittest.TestCase):
    """The runner's floor sequence on each layout: the log dir on the boot disk
    (checked against the VM floor on main), then the Tart store."""

    def admit(self, layout: str, boot: list, store: list, *, purgeable: bool = True) -> dict:
        real = subprocess.run(["/bin/sh", "-c", "command -v python3"], capture_output=True,
                              text=True, check=True).stdout.strip()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            logdir = home / "Library/Logs/tartci/vm"
            logdir.mkdir(parents=True)
            if layout == "a":
                tart_home = tmp / "external/VMs"
                table = {str(tart_home): store, str(home): boot}
            else:
                tart_home = home / ".tart"
                table = {str(home): boot}
            tart_home.mkdir(parents=True)
            receipts = tmp / "receipts"
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            (tmp / "driver.py").write_text(DRIVER)
            (bin_dir / "python3").write_text(
                "#!/bin/sh\ncase \"$1\" in */disk_available.py) shift; exec " + real
                + f" {tmp / 'driver.py'} {ROOT / 'scripts'} \"$@\";; *) exec " + real
                + " \"$@\";; esac\n")
            (bin_dir / "df").write_text(
                "#!/bin/sh\nexec " + real + " - \"$2\" <<'PY'\n"
                "import json, os, sys\n"
                "table = json.loads(os.environ['FAKE_DISK'])\n"
                "p = os.path.realpath(sys.argv[1])\n"
                "for root, v in table.items():\n"
                "    r = os.path.realpath(root)\n"
                "    if p == r or p.startswith(r + '/'):\n"
                "        print('Filesystem 1024-blocks Used Available Capacity Mounted')\n"
                "        print('/dev/x 1 1 %d 1%% /' % int(v[0] * 1024 * 1024))\n"
                "PY\n")
            for name in ("python3", "df"):
                (bin_dir / name).chmod(0o755)
            script = textwrap.dedent(f"""
                set -u
                export PATH={bin_dir}:$PATH
                export TARTCI_ROOT={ROOT}
                export TARTCI_VM_DISK_FREE_FLOOR_GB=25
                export TARTCI_DISK_DENIAL_RECEIPT_DIR={receipts}
                export TARTCI_RECEIPT_HOST_ID=host
                note() {{ :; }}
                source {LEASE_HELPER}
                source {STATE_HELPER}
                log_rc=0; store_rc=0
                tartci_check_disk_floor_observed {logdir} tart-macos lane log || log_rc=$?
                tartci_check_disk_floor_observed {tart_home} tart-macos lane store || store_rc=$?
                echo "$log_rc $store_rc"
                for r in log store; do
                  [ -f {receipts}/$r.disk-admission.json ] && cat {receipts}/$r.disk-admission.json || echo '{{}}'
                done
            """)
            env = {**os.environ, "FAKE_DISK": json.dumps(table),
                   "TARTCI_DISK_CACHE_FILE": str(tmp / "nocache" / "x" / "cache.json"),
                   "TARTCI_DISK_PURGEABLE": "1" if purgeable else "0"}
            env.pop("TARTCI_DISK_RAW_FLOOR_GB", None)
            (tmp / "nocache").write_text("")  # a file, so the cache never writes
            proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                  check=False, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.strip().splitlines()
        log_rc, store_rc = (int(x) for x in lines[0].split())
        return {"log": log_rc, "store": store_rc,
                "log_receipt": json.loads(lines[1]), "store_receipt": json.loads(lines[2])}

    BOOT = [14, 516]   # 14 GB raw, 516 GB for important usage

    def test_layout_a_store_1tb_admits(self) -> None:
        r = self.admit("a", self.BOOT, [1024, 1024])
        self.assertEqual((r["log"], r["store"]), (0, 0), r)

    def test_layout_a_store_10gb_refuses_on_the_store(self) -> None:
        r = self.admit("a", self.BOOT, [10, 10])
        self.assertEqual((r["log"], r["store"]), (0, 75), r)
        self.assertEqual(r["store_receipt"]["reason"], "disk_capacity_insufficient")
        self.assertEqual(r["store_receipt"]["free_source"], "important_usage")

    def test_layout_b_boot_holds_the_store_and_admits_on_purgeable(self) -> None:
        r = self.admit("b", self.BOOT, self.BOOT)
        self.assertEqual((r["log"], r["store"]), (0, 0), r)

    def test_layout_b_store_10gb_refuses(self) -> None:
        r = self.admit("b", [10, 10], [10, 10])
        self.assertEqual((r["log"], r["store"]), (75, 75), r)

    def test_layout_a_cf_failure_falls_back_to_df(self) -> None:
        r = self.admit("a", [14, None], [1024, None])
        self.assertEqual((r["log"], r["store"]), (75, 0), r)
        self.assertEqual(r["log_receipt"]["free_source"], "df")

    def test_negative_control_raw_df_refuses_layout_a_with_a_1tb_store(self) -> None:
        # The old measurement: raw df on the boot disk, 14 GB < 25 GiB floor,
        # refuses the log-dir check although the store has 1 TB.
        r = self.admit("a", self.BOOT, [1024, 1024], purgeable=False)
        self.assertEqual((r["log"], r["store"]), (75, 0), r)
        self.assertEqual(r["log_receipt"]["free_bytes"], 14 * GIB)


if __name__ == "__main__":
    unittest.main(verbosity=2)
