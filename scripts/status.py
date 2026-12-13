#!/usr/bin/env python3
"""Emit host-local tartci status for fleet planners."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import pathlib
import platform
import plistlib
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import disk_reclaim
import leases
import reclaim_status


ROOT = Path(__file__).resolve().parents[1]
RECLAIM_LABEL = "com.danielraffel.tartci.reclaim"
REAP_LABEL = "com.danielraffel.tartci.reap"
# Two janitors, two different failures. The disk reclaimer removes idle build
# directories; the VM janitor removes stale VMs and overlays. A host can carry
# either, both, or neither, and until now nothing said which: m1 and m5 have no
# VM janitor at all. Reporting one of the two would leave the other silent.
JANITORS = (
    ("reclaim", RECLAIM_LABEL, "TARTCI_RECLAIM_", "disk reclaimer"),
    ("reap", REAP_LABEL, "TARTCI_REAP_", "VM janitor"),
)
GIB = 1024 ** 3
VM_STORE_PROBLEM_PERCENT = 92  # macos_fleet_lanes.DISK_PROBLEM_PERCENT


def run(argv: list[str], timeout: int = 10) -> dict[str, Any]:
    try:
        proc = subprocess.run(argv, text=True, capture_output=True, timeout=timeout, check=False)
        return {"ok": proc.returncode == 0, "returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
    except FileNotFoundError:
        return {"ok": False, "returncode": 127, "stdout": "", "stderr": f"{argv[0]} not found"}
    except subprocess.TimeoutExpired as exc:
        return {"ok": False, "returncode": 124, "stdout": exc.stdout or "", "stderr": f"timeout after {timeout}s"}


def run_json(argv: list[str], timeout: int = 10) -> Any:
    result = run(argv, timeout=timeout)
    if not result["ok"]:
        return {"error": result["stderr"].strip(), "returncode": result["returncode"]}
    try:
        return json.loads(result["stdout"] or "null")
    except json.JSONDecodeError as exc:
        return {"error": str(exc), "raw": result["stdout"]}


ATTRIBUTION_CACHE_SECONDS = 30 * 60


def default_attribution_cache() -> Path:
    return Path.home() / ".tartci" / "state" / "vm-store-attribution.json"


def pool_disk_attribution(disk: dict[str, Any], home: Path,
                          runner=run, cache: Path | None = None,
                          now: float | None = None) -> str | None:
    """One bounded store breakdown, only at the VM store's percent problem floor.

    pool status runs often, and the store is already near its I/O-stall
    threshold when this fires, so one `du` answer is reused for 30 minutes.
    """
    if disk.get("role") != "vm_store" or disk.get("state") != "problem" \
            or (disk.get("used_percent") or 0) < VM_STORE_PROBLEM_PERCENT:
        return None
    cache = cache or default_attribution_cache()
    now = time.time() if now is None else now
    try:
        cached = json.loads(cache.read_text(encoding="utf-8"))
        age = now - float(cached["at"])
        if cached.get("home") == str(home) and 0 <= age < ATTRIBUTION_CACHE_SECONDS:
            return str(cached["line"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    line = _measure_attribution(home, runner)
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_name(f".{cache.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"home": str(home), "at": now, "line": line}), encoding="utf-8")
        os.replace(tmp, cache)
    except OSError:
        pass
    return line


def _measure_attribution(home: Path, runner) -> str:
    # macOS du rejects -s with -d; -k -d 1 produces the requested KiB rows.
    result = runner(["du", "-k", "-d", "1", str(home)], timeout=30)
    # du exits 1 after printing every row it could read when one entry is unreadable
    # (a Permission denied under bench on m5s); the top-level sizes are still the answer.
    partial = (not result["ok"] and result.get("returncode") == 1
               and bool((result.get("stdout") or "").strip()))
    if not result["ok"] and not partial:
        return "disk: vm_store attribution: unavailable"
    groups: dict[str, list[tuple[str, int]]] = {"CI": [], "other": []}
    try:
        for line in result["stdout"].splitlines():
            size, raw_path = line.split("\t", 1)
            path = Path(raw_path)
            if path.parent != home or path.is_symlink() or not path.is_dir():
                continue
            kib = int(size)
            if kib < 0:
                raise ValueError("negative du size")
            group = "CI" if path.name in {"vms", "goldens", "cache"} else "other"
            groups[group].append((path.name, kib))
    except (ValueError, OSError):
        return "disk: vm_store attribution: unavailable"
    for rows in groups.values():
        rows.sort(key=lambda row: (-row[1], row[0]))
    def describe(rows: list[tuple[str, int]]) -> str:
        return " ".join(f"{name} {size / (1024 * 1024):.0f}G" for name, size in rows) or "-"
    line = f"disk: vm_store attribution: CI {describe(groups['CI'])} | other {describe(groups['other'])}"
    return line + " (partial: du could not read some entries)" if partial else line


def command_presence(names: list[str]) -> dict[str, str | None]:
    return {name: shutil.which(name) for name in names}


def tart_vms() -> Any:
    if not shutil.which("tart"):
        return {"error": "tart not found"}
    return run_json(["tart", "list", "--format", "json"], timeout=20)


def qemu_processes() -> list[dict[str, str]]:
    result = run(["pgrep", "-af", "qemu-system-aarch64"], timeout=5)
    if not result["ok"]:
        return []
    rows = []
    for line in result["stdout"].splitlines():
        parts = line.split(maxsplit=1)
        if parts:
            rows.append({"pid": parts[0], "command": parts[1] if len(parts) > 1 else ""})
    return rows


def profile_names() -> list[str]:
    profile_dir = ROOT / "profiles"
    return sorted(path.stem for path in profile_dir.glob("*.toml"))


def janitor_agent(label: str = RECLAIM_LABEL,
                  settings_prefix: str = "TARTCI_RECLAIM_",
                  plist_path: Path | None = None) -> dict[str, Any]:
    """What one janitor is on THIS host, read from its installed plist.

    Read from the plist rather than this process's environment, because status
    is normally run from an interactive shell and launchd's job carries its
    own. The failure this exists to surface is a host that never got the agent,
    or got an older generation of it: m1 and m5 carry no VM janitor at all, and
    nothing in tartci status said so. The settings prefix is a parameter
    because each janitor carries its own (TARTCI_RECLAIM_*, TARTCI_REAP_*)
    and reporting one janitor's knobs under another's name would be worse than
    reporting none.

    loaded is deliberately three-valued. False means launchd was asked and
    does not hold the job; None means the question could not be put (no
    launchctl, as on the Linux CI host). Collapsing those would let an
    unanswerable question read as a definite "not running".
    """
    path = (Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
            if plist_path is None else plist_path)
    out: dict[str, Any] = {"label": label, "plist": str(path),
                           "installed": path.is_file(), "loaded": None}
    probe = run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], timeout=5)
    if probe["returncode"] != 127:
        out["loaded"] = probe["ok"]
    if probe["ok"]:
        # launchd's own record of which plist it loaded. A label loaded from
        # anywhere else is a leaked registration shadowing this one (a test
        # that ran an installer with a temporary HOME), so "loaded" alone
        # would report the wrong job as this janitor.
        match = re.search(r"^\tpath = (.+)$", probe["stdout"], re.M)
        out["loaded_plist"] = match.group(1).strip() if match else None
        out["shadowed"] = out["loaded_plist"] != str(path)
    if not out["installed"]:
        return out
    try:
        with path.open("rb") as handle:
            job = plistlib.load(handle)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"unreadable plist: {exc}"
        return out
    env = job.get("EnvironmentVariables") or {}
    out["start_interval_s"] = job.get("StartInterval")
    out["log_path"] = job.get("StandardOutPath")
    out["settings"] = {key: value for key, value in sorted(env.items())
                       if key.startswith(settings_prefix)}
    # The log is what the agent last wrote, so its mtime is when it last ran.
    # Absent is unknown rather than never: a log can be cleared by hand, and a
    # rotation moves the old generation aside without stopping the clock.
    out["last_pass_ts"] = None
    if out["log_path"]:
        try:
            out["last_pass_ts"] = int(Path(out["log_path"]).stat().st_mtime)
        except OSError:
            pass
    return out


def disk_space(settings: dict[str, Any] | None = None,
               timeout: float = 5.0) -> dict[str, Any]:
    """Free space on the volumes the reclaim janitor actually scans.

    Root discovery is disk_reclaim's own, not a second list, because a status
    that measures a volume the janitor never scans is the one fault nothing
    downstream can catch. That is not hypothetical: a $HOME/Code root
    reported a clean pass forever on a host that keeps its code on Workshop,
    while Workshop filled.

    For the same reason the installed plist's roots win over this shell's
    environment when the two disagree -- the janitor runs under the plist.

    Bounded, like every other outbound call here. Root discovery resolves the
    paths and then stats the volume each one sits on, and on this fleet one of
    those is external. A wedged or stale mount blocks those calls in the
    kernel with no timeout of their own, which would hang tartci status
    exactly during the incident someone runs it to understand. The worker is
    abandoned rather than joined on timeout, because a thread parked in an
    uninterruptible stat cannot be recalled -- only stopped waiting for.
    """
    declared = (settings or {}).get("TARTCI_RECLAIM_ROOTS") \
        or os.environ.get("TARTCI_RECLAIM_ROOTS")

    lease = disk_reclaim.resolve_lease_path(
        (settings or {}).get("TARTCI_RECLAIM_LEASE_PATH")
        or os.environ.get("TARTCI_RECLAIM_LEASE_PATH"))

    def measure() -> tuple[list[Any], list[dict[str, Any]], dict[str, Any] | None]:
        found = disk_reclaim.parse_roots(declared)
        # The volume the reclaim floor and lease admission judge, which need
        # not be one the janitor scans (m3: VMs on Workshop, ~/Code on boot).
        lease_volume = None
        if lease:
            lease_volume = dict(disk_reclaim.volumes_free_bytes(
                [pathlib.Path(lease["path"])])[0], source=lease["source"])
        return found, disk_reclaim.volumes_free_bytes(found), lease_volume

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        roots, volumes, lease_volume = executor.submit(measure).result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        return {"error": f"volume scan did not answer within {timeout}s; "
                         "a scan root may be on a wedged mount"}
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
    finally:
        executor.shutdown(wait=False)
    return {
        "roots": [str(root) for root in roots],
        "roots_declared": bool(declared),
        "volumes": volumes,
        "tightest_free_bytes": disk_reclaim.tightest_free_bytes(volumes),
        "tightest_root": disk_reclaim.tightest_volume_root(volumes),
        "lease_volume": lease_volume,
    }


def lease_status() -> dict[str, Any]:
    try:
        return leases.status_digest()
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


def stranded_work_status(home: Path) -> dict[str, Any]:
    path = home / "state" / "stranded-work.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"state": "unreadable"}
    if not isinstance(value, dict):
        return {"state": "unreadable"}
    def number(v: Any) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    counts = value.get("counts")
    if not number(value.get("checked_at")) or not isinstance(counts, dict) \
            or not all(number(v) for v in counts.values()):
        return {"state": "unreadable"}
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tartci status")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    args = parser.parse_args(argv)

    home = Path(os.environ.get("TARTCI_HOME", Path.home() / ".tartci"))
    janitors = {name: janitor_agent(label, prefix)
                for name, label, prefix, _ in JANITORS}
    data = {
        "schema": 1,
        "ts": int(time.time()),
        "host": {
            "hostname": platform.node(),
            "machine": platform.machine(),
            "system": platform.system(),
            "release": platform.release(),
        },
        "paths": {
            "root": str(ROOT),
            "tartci_home": str(home),
            "goldens": os.environ.get("TARTCI_GOLDENS", str(home / "goldens")),
            "windows": os.environ.get("TARTCI_WIN", str(home / "windows")),
        },
        "commands": command_presence(["tart", "qemu-system-aarch64", "qemu-img", "gh", "git", "jq", "ssh"]),
        "profiles": profile_names(),
        "providers": {
            "tart": {"vms": tart_vms()},
            "qemu_windows": {"processes": qemu_processes()},
        },
        "leases": lease_status(),
        "janitors": janitors,
        "disk": disk_space(janitors["reclaim"].get("settings")),
        "reclaim_last_pass": reclaim_status.status(),
        "stranded_work": stranded_work_status(home),
        "notes": [
            "status is host-local and does not acquire provider capacity",
            "lease status may take the host lease lock and reap dead-owner records",
            "fleet-aware placement should be resolved by Shipyard using all host statuses",
        ],
    }

    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
    else:
        lease_data = data.get("leases") or {}
        guests = lease_data.get("macos_guests")
        if guests:
            print(leases.format_macos_guest_status(guests))
        else:
            reason = lease_data.get("error") or "no lease data"
            print(f"macOS guests: unavailable ({reason})")
        print(f"host: {data['host']['hostname']} ({data['host']['machine']})")
        print(f"profiles: {', '.join(data['profiles']) or '-'}")
        qemu_count = len(data["providers"]["qemu_windows"]["processes"])
        print(f"qemu-windows processes: {qemu_count}")
        disk = data["disk"]
        if disk.get("error"):
            print(f"disk: unavailable ({disk['error']})")
        elif not disk["roots"]:
            print("disk: no scan roots on this host")
        else:
            for volume in disk["volumes"]:
                free = volume["free_bytes"]
                figure = "unknown" if free is None else f"{free / GIB:.1f} GiB free"
                print(f"disk: {volume['root']}  {figure}")
        lease_volume = disk.get("lease_volume")
        if not disk.get("error") and lease_volume:
            free = lease_volume["free_bytes"]
            figure = "unknown" if free is None else f"{free / GIB:.1f} GiB free"
            print(f"disk: {lease_volume['root']}  {figure} "
                  "(Tart store: lease admission and the reclaim floor)")
        for name, _label, _prefix, description in JANITORS:
            agent = data["janitors"][name]
            if not agent["installed"]:
                state = "NOT INSTALLED"
            elif agent["loaded"] is None:
                state = "installed, launchd not reachable from here"
            elif agent.get("shadowed"):
                state = (f"installed, but launchd holds a DIFFERENT plist "
                         f"({agent.get('loaded_plist')}): leaked registration")
            else:
                state = "installed and loaded" if agent["loaded"] else \
                    "installed but NOT loaded"
            last = agent.get("last_pass_ts")
            when = "never observed" if last is None else \
                f"last pass {(time.time() - last) / 3600:.1f}h ago"
            print(f"{description}: {state}; {when}")
        print(reclaim_status.describe(data["reclaim_last_pass"]))
        stranded = data["stranded_work"]
        if stranded.get("state") == "unreadable":
            print("stranded work: UNKNOWN (sensor has not written a result)")
        else:
            counts = stranded.get("counts") or {}
            total = sum(counts.get(name, 0) for name in
                        ("unpushed-commits", "pushed-no-PR", "finished-lane-no-PR",
                         "dirty-idle", "pr-unknown", "unknown"))
            try:
                age = time.time() - float(stranded.get("checked_at") or 0)
            except (TypeError, ValueError):
                age = float("inf")
            if not stranded.get("configured", True):
                print("stranded work: unconfigured (no roots in the profile)")
            elif age > 1800:
                print(f"stranded work: STALE (last scan {int(age // 60)}m ago)")
            print(f"stranded work: {total} ({counts.get('unpushed-commits', 0)} unpushed, "
                  f"{counts.get('pushed-no-PR', 0) + counts.get('finished-lane-no-PR', 0)} no PR)")
        lease_capacity = (data.get("leases") or {}).get("capacity") or {}
        if lease_capacity:
            print(
                "build leases: "
                f"{lease_capacity.get('used_cores', 0)}/"
                f"{lease_capacity.get('total_cores', '?')} cores used"
            )
        for wait in (data.get("leases") or {}).get("ci_runner_waits", []):
            print(wait["message"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
