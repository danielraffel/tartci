#!/usr/bin/env python3
"""Self-heal watchdog for tartci LaunchAgents (macOS).

Why this exists
---------------
A tartci serve LaunchAgent (e.g. the required macOS build gate,
`com.danielraffel.pulp.tart-runner`) can wedge into an INVISIBLE crash-loop:
launchd keeps a job's spec in memory, and `KeepAlive`/`launchctl kickstart -k`
respawn that CACHED spec — they never re-read the plist from disk. If a plist is
edited (a CI routing / label change) or the tartci tree is moved/re-installed
WITHOUT a full `bootout`+`bootstrap`, launchd goes on respawning the stale spec.
When that stale spec points at a now-unreadable path (the classic LaunchAgent
`/Volumes` no-Full-Disk-Access case), every respawn exits 126 BEFORE the script
runs — so nothing is logged, the log freezes, and `runs=` climbs into the
thousands. Only `bootout`+`bootstrap` (which re-reads the plist) heals it. This
silently took a required CI gate offline for ~2 weeks.

No amount of in-script logging can catch this class (the script never runs), so
the recovery has to live OUTSIDE the wedged agent: this watchdog, on its own
`StartInterval` LaunchAgent, detects two wedge signatures and runs the one thing
that heals them — bootout+bootstrap:
  1. Invisible crash-loop — exited non-zero AND its log has gone stale AND no VM
     is building. The VM condition matters as much here as in (2): a supervisor
     exits EX_TEMPFAIL by design for its App-auth refresh and launchd reports
     that code for the whole life of the respawn, so a quiet 30 minutes inside a
     long build looks identical to a crash-loop on exit code and log age alone.
  2. Alive-but-frozen — the process is UP (state=running) but its log has gone
     stale AND no VM is building (a hung `tart`/frozen run_one the in-supervisor
     self-heal can't catch). Gated on state=running + no running VM so a
     deliberately-stopped agent is never resurrected and a legit long build
     (which blocks the loop quietly) is never falsely healed.
  3. Missing-while-enabled — a runner plist exists and durable pool
     participation is ON, but the service is absent from launchd. Participation
     OFF remains authoritative and the watchdog never reloads those runners.
It is rate-limited so a genuinely-broken plist logs loudly instead of thrashing.

The same pass audits persistent GitHub Actions runner LaunchAgents
(`actions.runner.*`). If one still has a plist but its declared executable has
disappeared, reload cannot recreate the runner installation. That condition is
reported as non-healable `broken` drift with a versioned recovery pointer.

Modes
-----
  (default)         scan managed TartCI + Actions LaunchAgents; heal reloadable wedges
  --status          report health only; never act (exit 0)
  --reload LABEL    full bootout+bootstrap+kickstart of one label. Refuses
                    (exit 3) while that lane is mid-job - its supervisor owns a
                    `tart run` VM or `Runner.Worker` - or its busy state is
                    unknown, unless --allow-mid-job. Exit 1 = a step failed.
  --dry-run         run every precondition and print the plan; never act.
                    With --reload: exit 0 would proceed, 3 would refuse
  --json            machine-readable output

The pure decision helpers (`parse_launchctl_print`, `classify`) take plain
strings so they can be unit-tested with no launchd present
(see scripts/test_tartci_launchd_watchdog.py).
"""

from __future__ import annotations

import re
import argparse
import datetime as dt
import glob
import json
import math
import os
import plistlib
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
from typing import Any, NamedTuple

import macos_runner_identity
import store_health
import tcc_prompt
import tcc_wedge

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - exercised only by macOS system Python < 3.11
    tomllib = None  # type: ignore[assignment]

# A LaunchAgent is considered tartci-owned if its Label starts with any of these.
TARTCI_LABEL_PREFIXES = (
    "com.danielraffel.pulp.tart-runner",
    "com.danielraffel.pulp.qemu-runner",
    "com.danielraffel.forge.tart-runner",
    "com.danielraffel.tartci.",
)
ACTIONS_RUNNER_LABEL_PREFIX = "actions.runner."
# The watchdog never heals itself (avoid a watchdog reload storm).
SELF_LABEL = "com.danielraffel.tartci.launchd-watchdog"

# A stale log older than this (seconds) is the shared staleness input to both wedge
# signatures (non-zero-exit crash-loop, and alive-but-frozen): a healthy serve loop
# writes a "waiting"/"SCAN BLIND" line every poll (~10-20s), so its log is never this
# old. During a legit build the log DOES go this stale (run_one is quiet until the job
# ends), which is why the alive-but-frozen signature also requires no running VM.
DEFAULT_STALE_LOG_S = 1800  # 30 min
# Bound the Tart inventory subprocess; tests and operators may lower this
# value when exercising the fail-closed timeout path.
TART_INVENTORY_TIMEOUT_S = 30



def default_stale_log_seconds() -> int:
    """TARTCI_WATCHDOG_STALE_LOG_SECONDS (rendered from the fleet profile's
    [launchd_watchdog] stale_log_seconds), else DEFAULT_STALE_LOG_S. A
    malformed value keeps the default rather than failing the pass."""
    raw = os.environ.get("TARTCI_WATCHDOG_STALE_LOG_SECONDS", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else DEFAULT_STALE_LOG_S
# `serve ... --loop` deliberately exits EX_TEMPFAIL after sustained GitHub
# observation blindness so launchd can give it a fresh App-auth environment.
# If launchd does not respawn it, that explicit restart contract has failed; do
# not make a known-idle lane wait for the generic 30-minute crash-loop bound.
DEFAULT_RESTART_GRACE_S = 60
DEFAULT_STALE_BOOT_S = 900  # 15 minutes: a boot/admission phase should make progress
STALE_BOOT_PHASES = frozenset({
    "booting", "admission-precheck", "cloning", "registering",
    "ensuring-runner", "aqua-preflight", "chrome-preflight", "minting-jit",
    # guest-proxy.lib.sh: the pre-runner proxy probe, bounded by curl's --max-time.
    "guest-proxy-probe",
    # vm-lease.lib.sh: the lease-denial reclaim, bounded at 300 s.
    "disk-denial-reclaim",
})
# Exit codes with which a tartci agent reports APPLICATION state: the program
# ran to completion and is reporting a condition a reload cannot fix. Treating
# those as the crash-loop signature boots out a working agent every hour and
# buries the condition it was reporting. Everything NOT listed here stays on
# the wedge path on purpose - 126/127 (not executable, not found) and
# signal-derived exits are exactly the no-Full-Disk-Access wedge class.
# Labels whose single run cannot be interrupted at an arbitrary point. A
# bootout mid-run leaves state no later pass can classify: the reclaimer is
# mid-rmtree, so the tree it was removing is left half-deleted. Membership is
# declared rather than inferred from the plist carrying a StartInterval,
# because every supervisor tick on this host is also an interval agent and
# those ARE safe to cut - inferring it would silently retire the
# alive-but-frozen heal for all of them, which is the watchdog's main job.
UNINTERRUPTIBLE_AGENTS: frozenset[str] = frozenset({
    "com.danielraffel.tartci.reclaim",
    # Quiet for up to 90 minutes while it waits for lanes to go idle, and
    # mid-install after that: a bootout there strands the host drained.
    "com.danielraffel.tartci.self-update",
    # Up to three hours inside `shipyard run`: a run cut mid-way leaves a
    # half-run no later pass can classify.
    "com.danielraffel.tartci.reuse-canary",
})
APPLICATION_EXIT_CODES: dict[str, dict[int, str]] = {
    "com.danielraffel.tartci.reclaim": {
        2: "unusable scan root or bad arguments",
        3: "free space still below the floor after reclaiming",
        4: "process table unreadable, so no build directory could be proven idle",
        5: "boot data volume still below its own floor after reclaiming",
    },
    "com.danielraffel.tartci.self-update": {
        3: ("a precondition refused (capacity floor, rate limit, halt), or the host has been "
            "deferred in the update queue past the starvation bound; host untouched"),
        4: "an update failed and the host was restored to the previous generation",
        5: "tartci skew could not be measured",
    },
    "com.danielraffel.tartci.reuse-canary": {
        3: "a gate refused (pool off or draining, Shipyard not in shadow_compare); host untouched",
        4: "shipyard run failed or exceeded its bound",
        5: "shipyard reuse records unreadable, or the [reuse_canary] profile table is invalid",
        6: "origin/main's head or the canary worktree could not be prepared",
    },
}
# Rate limit: at most this many heals per label inside the window.
DEFAULT_MAX_HEALS = 3
DEFAULT_HEAL_WINDOW_S = 3600  # 1 hour


def utcnow() -> float:
    return time.time()


class AgentHealth(NamedTuple):
    label: str
    plist: str
    log_path: str | None
    state: str | None          # "running" | "spawn scheduled" | None (not loaded)
    last_exit_code: int | None
    log_age_s: float | None    # None when the log is missing
    # "attention" is neither: the agent ran and reported a condition of its
    # own. It is never healed (a reload would just repeat it) but it IS
    # reported, and --status exits non-zero on it.
    verdict: str               # "healthy" | "attention" | "wedged" | "broken" | "unknown"
    reason: str
    # Which wedge signature fired. "stale-boot" proves the lane has no run or
    # job identity yet, so the heal gate does not ask lane_busy (whose lease
    # and boot-phase evidence would defer that recovery forever).
    signature: str = ""


class TartVMProbe(NamedTuple):
    running: bool | None       # None means inventory unavailable, not busy or idle
    reason: str
    executable: str | None
    tart_home: str | None
    # The inventory read cleanly and listed nothing. A real Tart store always
    # lists its base images, so this reads as unknown, never as idle.
    empty: bool = False


class StaleBootProbe(NamedTuple):
    stale: bool | None       # None means the lane evidence was unreadable
    reason: str


def parse_launchctl_print(text: str) -> tuple[str | None, int | None]:
    """Extract (state, last_exit_code) from `launchctl print` output.

    Pure: takes the raw text so it is unit-testable. Returns (None, None) when a
    field is absent (e.g. the service is not bootstrapped)."""
    state: str | None = None
    last_exit: int | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("state = "):
            # Only the JOB's state, which launchd prints first. Nested blocks
            # (coalition, endpoints) print their own `state = active` deeper in
            # the tree, and stripping indentation makes them indistinguishable —
            # last-wins reported a dead job as "active".
            if state is None:
                state = line[len("state = "):].strip() or None
        elif line.startswith("last exit code = "):
            val = line[len("last exit code = "):].strip()
            # launchd prints "(never exited)" for a never-failed service, and a
            # NAMED sysexits code for others: "75: EX_TEMPFAIL". A bare int()
            # raises on the named form and yielded None, which downstream read
            # as "no non-zero exit recorded" — so the one restart code our
            # runners actually use was the one this could not see.
            match = re.match(r"-?\d+", val)
            last_exit = int(match.group()) if match else None
    return state, last_exit


def parse_launchctl_pid(text: str) -> int | None:
    """Extract the loaded job's top-level pid from ``launchctl print``."""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("pid = "):
            value = line[len("pid = "):].strip()
            match = re.match(r"\d+", value)
            return int(match.group()) if match else None
    return None


def parse_launchctl_exit_timeout(text: str) -> float | None:
    """Extract the loaded job's effective launchd teardown allowance."""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("exit timeout = "):
            try:
                value = float(line[len("exit timeout = "):].strip())
            except ValueError:
                return None
            return value if value >= 0 else None
    return None


def owes_exit75_respawn(
    state: str | None,
    last_exit_code: int | None,
    age_s: float | None,
    expected_loaded: bool,
    restart_grace_s: int,
) -> bool:
    """Whether launchd owes this agent the respawn its exit 75 asked for. Pure.

    A lane supervisor exits 75 (EX_TEMPFAIL) only after its fail-closed
    restart contract has run, expecting KeepAlive to start it again. Past the
    grace, an agent still not running has been owed that respawn, whatever
    launchd's reason. The watchdog's wedged verdict and the interval guard's
    lane kick (`launchd_interval_guard.py`) share this one definition.
    """
    return (
        expected_loaded
        and last_exit_code == 75
        and state in {"not running", "spawn scheduled"}
        and age_s is not None
        and age_s > restart_grace_s
    )


def classify(
    state: str | None,
    last_exit_code: int | None,
    log_age_s: float | None,
    stale_log_s: int,
    vm_running: bool | None = True,
    expected_loaded: bool = False,
    restart_grace_s: int = DEFAULT_RESTART_GRACE_S,
    vm_probe_reason: str = "Tart VM inventory unavailable",
) -> tuple[str, str]:
    """Decide healthy / wedged / unknown from parsed signals. Pure.

    Two independent wedge signatures:

    1. **Invisible crash-loop** := exited non-zero AND its log has gone stale (or
       is missing) AND no VM is building. The first two distinguish the
       crash-loop from a healthy between-jobs idle (running, fresh "waiting"
       log) and a momentary restart (non-zero exit, log still being written).
       The third carries the same weight it does in (2), because a sticky
       non-zero exit is not evidence of a crash: `serve --loop` exits
       EX_TEMPFAIL deliberately and launchd reports that code for the life of
       the respawned job, so a supervisor that logs nothing for the stale
       threshold while a required gate job builds matches this signature
       exactly. Healing is a bootout, which SIGTERMs that supervisor and takes
       its guest with it.
    2. **Alive-but-frozen** := the process is up (no non-zero exit) BUT its log has
       gone stale AND no VM is building. A healthy serve loop writes a "waiting"/
       "SCAN BLIND" line every poll (~10-20s), so a stale log while alive means the
       loop stopped iterating — a hung `tart`/boot or a frozen loop the in-supervisor
       self-heal can't catch (it never gets back to the top to increment `blind`).
       The `vm_running` guard is load-bearing: a legit long build blocks the loop
       quietly for up to hours, so we only call it frozen when NO VM is running.

    Both signatures fail safe on the probe: `vm_running is None` means the Tart
    inventory could not be read (an unset `TART_HOME` under launchd is enough to
    make `tart list` blind), and an unreadable inventory returns "unknown" — a
    verdict `main` never heals — rather than the "no VM running" it superficially
    resembles."""
    if state is None and expected_loaded:
        return "wedged", "not loaded while pool participation is enabled"
    if owes_exit75_respawn(state, last_exit_code, log_age_s, expected_loaded, restart_grace_s):
        return (
            "wedged",
            f"EX_TEMPFAIL self-restart did not respawn within {restart_grace_s}s "
            f"(state={state}, log age {int(log_age_s)}s)",
        )
    if last_exit_code is None or last_exit_code == 0:
        # Alive / cleanly-restarting. The alive-but-frozen signature applies ONLY when the process is
        # genuinely UP: state == "running". A frozen run_one still reports "running" (the process is
        # up, just stuck), so that's the case we want. A None/absent state means the agent is NOT
        # loaded — deliberately stopped (pool-off) or a staged-but-unloaded plist — and must never be
        # resurrected; `launchctl print` returns rc!=0 for those, which gather_health maps to
        # state=None. So `state == "running"` is the load-bearing guard against reviving a stopped host.
        if (state == "running" and log_age_s is not None and log_age_s > stale_log_s):
            if vm_running is None:
                return (
                    "unknown",
                    f"{vm_probe_reason}; refusing alive-but-frozen recovery",
                )
            if not vm_running:
                return ("wedged",
                        f"alive but frozen: log stale {int(log_age_s)}s (> {stale_log_s}s) "
                        "and no VM building")
        if last_exit_code is None:
            return "healthy", "no non-zero exit recorded"
        return "healthy", "clean last exit"
    # last_exit_code != 0 from here.
    # Non-zero exit but the log is fresh → a live restart, give it time.
    if log_age_s is not None and log_age_s <= stale_log_s:
        return "healthy", f"exited {last_exit_code} but log fresh ({int(log_age_s)}s)"
    # The `vm_running` guard is load-bearing HERE TOO, for the same reason it is
    # in the alive-but-frozen branch above. `serve --loop` exits EX_TEMPFAIL by
    # design so launchd hands the respawn a fresh App-auth environment, and
    # launchd then reports that non-zero code for the whole life of the
    # respawned supervisor. A long build blocks the loop quietly, so the log
    # goes stale while everything is healthy — making "sticky non-zero exit +
    # stale log" indistinguishable from a crash-loop on those two signals alone.
    # Healing is a bootout, which SIGTERMs the supervisor under a live job and
    # takes its guest with it, so only call it a crash-loop when NO VM is
    # running, and refuse rather than guess when the inventory is unavailable.
    if vm_running is None:
        return (
            "unknown",
            f"{vm_probe_reason}; refusing crash-loop recovery for exit "
            f"{last_exit_code}",
        )
    if vm_running:
        age = "missing" if log_age_s is None else f"stale {int(log_age_s)}s"
        return (
            "healthy",
            f"exited {last_exit_code} and log {age}, but a VM is building — "
            "not a crash-loop",
        )
    if log_age_s is None:
        return "wedged", f"exited {last_exit_code}, log missing"
    return (
        "wedged",
        f"exited {last_exit_code}, log stale {int(log_age_s)}s "
        f"(> {stale_log_s}s)",
    )


def _run(cmd: list[str]) -> tuple[int, str, str]:
    p = subprocess.run(cmd, capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr


def _domain() -> str:
    return f"gui/{os.getuid()}"


def parse_disabled_services(text: str) -> set[str]:
    """Return exact labels launchd reports as durably disabled."""
    disabled: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line.endswith("=> disabled") or not line.startswith('"'):
            continue
        end = line.find('"', 1)
        if end > 1:
            disabled.add(line[1:end])
    return disabled


def disabled_services() -> set[str] | None:
    """Read launchd's enablement authority once; unknown fails closed to no heal."""
    rc, out, _ = _run(["launchctl", "print-disabled", _domain()])
    return parse_disabled_services(out) if rc == 0 else None


def discover_agents(launch_agents_dir: str) -> list[tuple[str, str]]:
    """Return every tartci or persistent Actions runner LaunchAgent plist."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for path in sorted(glob.glob(os.path.join(launch_agents_dir, "*.plist"))):
        try:
            with open(path, "rb") as fh:
                data = plistlib.load(fh)
        except Exception:
            continue
        label = data.get("Label", "")
        if label == SELF_LABEL or label in seen:
            continue
        if label.startswith(TARTCI_LABEL_PREFIXES) or label.startswith(
            ACTIONS_RUNNER_LABEL_PREFIX
        ):
            seen.add(label)
            out.append((label, path))
    return out


def _log_path_from_plist(plist_path: str) -> str | None:
    try:
        with open(plist_path, "rb") as fh:
            data = plistlib.load(fh)
    except Exception:
        return None
    return data.get("StandardOutPath") or data.get("StandardErrorPath")


def _start_interval_from_plist(plist_path: str) -> int | None:
    """The agent's own StartInterval in seconds, or None when it has no usable one.

    An interval agent is SUPPOSED to be quiet between runs, so the shared
    30-minute staleness bound calls an hourly agent frozen on every other pass.
    The bound has to come from the plist rather than a second flag, because the
    plist is what actually decides how often the log can be written.

    None (not zero) for an absent, non-integer, or non-positive value: a zero
    would collapse the staleness bound and make every agent read as wedged.
    """
    try:
        with open(plist_path, "rb") as fh:
            data = plistlib.load(fh)
    except Exception:
        return None
    interval = data.get("StartInterval")
    if isinstance(interval, bool) or not isinstance(interval, int):
        return None
    return interval if interval > 0 else None


def _program_path_from_plist(plist_path: str) -> str | None:
    """Return the executable declared by a LaunchAgent, if one is explicit."""
    try:
        with open(plist_path, "rb") as fh:
            data = plistlib.load(fh)
    except Exception:
        return None
    program = data.get("Program")
    if isinstance(program, str) and program:
        return program
    arguments = data.get("ProgramArguments")
    if isinstance(arguments, list) and arguments and isinstance(arguments[0], str):
        return arguments[0]
    return None


def _runner_state_from_plist(plist_path: str) -> tuple[str, str] | None:
    """Return (state directory, runner name) declared by a runner plist."""
    try:
        with open(plist_path, "rb") as fh:
            data = plistlib.load(fh)
    except Exception:
        return None
    try:
        identity = macos_runner_identity.resolve_plist_identity(
            data, hostname=socket.gethostname()
        )
    except (ValueError, TypeError, AttributeError):
        return None
    return identity.state_dir, identity.runner_name


def _launchd_owns_pid(launchd_pid: int | None, supervisor_pid: int) -> bool:
    """Accept the direct child used by the sealed launch-helper wrapper."""
    if launchd_pid is None:
        return False
    if launchd_pid == supervisor_pid:
        return True
    rc, out, _ = _run(["ps", "-o", "ppid=", "-p", str(supervisor_pid)])
    if rc != 0:
        return False
    try:
        parents = [int(line.strip()) for line in out.splitlines() if line.strip()]
    except ValueError:
        return False
    return launchd_pid in parents


def _pid_start_matches(supervisor_pid: int, recorded: str) -> bool:
    """Compare the runner's recorded ``ps lstart`` value with the live pid."""
    rc, out, _ = _run(["ps", "-o", "lstart=", "-p", str(supervisor_pid)])
    if rc != 0:
        return False
    live = " ".join(out.split())
    return bool(live) and live == " ".join(recorded.split())


def probe_stale_boot(
    plist_path: str,
    launchd_pid: int | None,
    now: float | None = None,
    stale_after_s: int = DEFAULT_STALE_BOOT_S,
) -> StaleBootProbe:
    """Detect a supervisor stuck before a VM or job exists.

    This is deliberately narrower than the log watchdog. It needs a state file
    written by this exact lane, the state heartbeat must be old, its supervisor
    pid must match launchd's current pid, and the phase must name a boot or
    admission operation with no run/job identity. Missing or malformed evidence
    is unknown and callers must not heal on it.
    """
    declared = _runner_state_from_plist(plist_path)
    if declared is None:
        return StaleBootProbe(False, "lane does not declare a TartCI state file")
    state_dir, runner = declared
    path = os.path.join(state_dir, f"{runner}.state.json")
    try:
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        if not isinstance(state, dict):
            raise ValueError("state is not an object")
        phase = state.get("phase")
        ts = state.get("ts")
        supervisor_pid = state.get("supervisor_pid")
        if not isinstance(phase, str) or isinstance(ts, bool) or not isinstance(ts, (int, float, str)):
            raise ValueError("missing phase or timestamp")
        if phase not in STALE_BOOT_PHASES:
            return StaleBootProbe(False, f"phase={phase}")
        if state.get("run_id") or state.get("job_id"):
            return StaleBootProbe(False, "boot phase has an active run/job identity")
        if not isinstance(supervisor_pid, str) or not supervisor_pid.isdigit():
            raise ValueError("missing supervisor pid")
        supervisor_pid_int = int(supervisor_pid)
        if not _launchd_owns_pid(launchd_pid, supervisor_pid_int):
            return StaleBootProbe(False, "state supervisor pid does not match launchd")
        started_at = state.get("supervisor_pid_started_at")
        if not isinstance(started_at, str) or not started_at.strip():
            return StaleBootProbe(None, "lane state has no supervisor start identity")
        if not _pid_start_matches(supervisor_pid_int, started_at):
            return StaleBootProbe(False, "supervisor pid start time does not match state")
        if isinstance(ts, str):
            parsed_dt = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if parsed_dt.tzinfo is None:
                raise ValueError("timestamp has no timezone")
            parsed_ts = parsed_dt.timestamp()
        else:
            parsed_ts = float(ts)
        if not math.isfinite(parsed_ts):
            raise ValueError("timestamp is not finite")
        age = max(0.0, (time.time() if now is None else now) - parsed_ts)
        if age <= stale_after_s:
            return StaleBootProbe(False, f"phase={phase}, heartbeat age {int(age)}s")
        return StaleBootProbe(True, f"phase={phase}, heartbeat stale {int(age)}s")
    except FileNotFoundError:
        return StaleBootProbe(False, f"lane state file not present at {path}")
    except (OSError, OverflowError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return StaleBootProbe(None, f"lane state unavailable at {path}: {exc}")


def resolve_tart_cli() -> tuple[str | None, str]:
    """Resolve Tart without assuming an interactive shell has Homebrew on PATH."""
    configured = os.environ.get("TARTCI_TART_CLI", "").strip()
    if configured:
        resolved = configured if os.path.isabs(configured) else shutil.which(configured)
        if resolved and os.path.isfile(resolved) and os.access(resolved, os.X_OK):
            return resolved, f"resolved from TARTCI_TART_CLI={configured}"
        return None, f"TARTCI_TART_CLI is not an executable: {configured}"

    resolved = shutil.which("tart")
    if resolved and os.path.isfile(resolved) and os.access(resolved, os.X_OK):
        return resolved, f"resolved from PATH: {resolved}"
    for candidate in ("/opt/homebrew/bin/tart", "/usr/local/bin/tart"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate, f"resolved from canonical install path: {candidate}"
    return None, (
        "Tart executable unavailable from PATH or canonical install paths; "
        "set TARTCI_TART_CLI to its absolute path"
    )


def _profile_tart_home(profile_path: str) -> str | None:
    """Read the installed fleet profile behind a killable deadline."""
    # Do not implement a partial TOML parser on Apple's older system Python. A
    # launchd service already carries explicit TART_HOME; an interactive caller
    # without tomllib must supply it too. Partial parsing could accept a torn or
    # otherwise malformed profile and turn corruption into a false idle result.
    if tomllib is None:
        return None
    return store_health.profile_tart_home(profile_path)


def resolve_tart_home() -> tuple[str | None, str]:
    """Resolve the declared Tart store without touching the store path.

    Existence and mount health belong to :func:`store_health.probe`, which is
    run in a bounded child.  Calling ``isdir`` here would perform an unbounded
    APFS lookup before that deadline and can strand this watchdog on the exact
    failure mode it is meant to report.
    """
    configured = os.environ.get("TART_HOME", "").strip()
    if configured:
        expanded = os.path.abspath(os.path.expanduser(configured))
        if os.path.isabs(configured):
            return expanded, f"resolved from TART_HOME={configured}"
        return None, f"TART_HOME is not an absolute directory: {configured}"

    profile_path = os.environ.get(
        "TARTCI_MACOS_FLEET_PROFILE",
        os.path.expanduser("~/.config/tartci/macos-fleet-profile.toml"),
    )
    profile_home = _profile_tart_home(profile_path)
    if profile_home:
        expanded = os.path.abspath(os.path.expanduser(profile_home))
        if os.path.isabs(profile_home):
            return expanded, f"resolved from installed fleet profile: {profile_path}"
        return None, (
            f"installed fleet profile declares a non-absolute Tart store: {profile_home} "
            f"({profile_path})"
        )
    return None, (
        "Tart store unavailable: set TART_HOME or install a fleet profile with "
        "[host].tart_home"
    )


def _run_tart_inventory(tart_cli: str, tart_home: str) -> tuple[int, str, str]:
    env = dict(os.environ)
    env["TART_HOME"] = tart_home
    try:
        process = store_health.run_bounded(
            [tart_cli, "list", "--format", "json"],
            timeout=TART_INVENTORY_TIMEOUT_S,
            operation="tart_inventory", env=env)
        return process.returncode, process.stdout, process.stderr
    except store_health.ObservationError as exc:
        return 124 if exc.kind == "timeout" else 127, "", str(exc)


def probe_tart_vm_running_after_storage(
    storage_health: dict[str, Any],
) -> TartVMProbe:
    """Skip Tart inventory whenever storage health is not proven healthy."""
    if storage_health.get("state") != "healthy":
        path = storage_health.get("path")
        reason = storage_health.get("reason") or storage_health.get(
            "last_result", {}).get("reason", "storage health is not healthy")
        return TartVMProbe(None, f"Tart store health unavailable: {reason}", None, path)
    return probe_tart_vm_running()


def probe_tart_vm_running() -> TartVMProbe:
    """Return running/idle/unavailable without conflating probe failure with load."""
    tart_cli, resolution = resolve_tart_cli()
    if tart_cli is None:
        return TartVMProbe(None, resolution, None, None)
    tart_home, home_resolution = resolve_tart_home()
    if tart_home is None:
        return TartVMProbe(None, home_resolution, tart_cli, None)
    try:
        rc, out, err = _run_tart_inventory(tart_cli, tart_home)
        if rc != 0:
            detail = err.strip() or f"exit {rc}"
            return TartVMProbe(
                None,
                f"Tart VM inventory failed via {tart_cli} in {tart_home}: {detail}",
                tart_cli,
                tart_home,
            )
        inventory = json.loads(out)
        if not isinstance(inventory, list):
            return TartVMProbe(
                None,
                f"Tart VM inventory was not a JSON list via {tart_cli} in {tart_home}",
                tart_cli,
                tart_home,
            )
        if not all(isinstance(vm, dict) for vm in inventory):
            return TartVMProbe(
                None,
                f"Tart VM inventory contained a non-object entry via {tart_cli} in {tart_home}",
                tart_cli,
                tart_home,
            )
        if not inventory:
            # A Tart store holds the base images every lane clones from, so a
            # clean but empty list means this process is looking at the wrong
            # store (a stale TART_HOME in the watchdog plist did exactly this on
            # m5s), not that the host is idle. Idle would authorize a heal.
            return TartVMProbe(
                None,
                f"Tart VM inventory is empty in {tart_home}; a Tart store always "
                "lists its base images, so this is the wrong store (check "
                "TART_HOME), not an idle host",
                tart_cli,
                tart_home,
                True,
            )
        running = any(
            str(vm.get("State", vm.get("state", ""))).lower().startswith("run")
            for vm in inventory
        )
        return TartVMProbe(
            running,
            f"Tart VM inventory {'has a running VM' if running else 'is idle'}; "
            f"{resolution}; {home_resolution}",
            tart_cli,
            tart_home,
        )
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        return TartVMProbe(
            None,
            f"Tart VM inventory unavailable via {tart_cli} in {tart_home}: {exc}",
            tart_cli,
            tart_home,
        )


def any_tart_vm_running() -> bool | None:
    """Compatibility projection: True=busy, False=idle, None=probe unavailable."""
    return probe_tart_vm_running().running


def gather_health(label: str, plist_path: str, stale_log_s: int,
                  vm_running: bool | None = True,
                  pool_participating: bool = False,
                  restart_grace_s: int = DEFAULT_RESTART_GRACE_S,
                  service_enabled: bool | None = True,
                  vm_probe_reason: str = "Tart VM inventory unavailable") -> AgentHealth:
    rc, out, _ = _run(["launchctl", "print", f"{_domain()}/{label}"])
    state, last_exit = parse_launchctl_print(out) if rc == 0 else (None, None)
    launchd_pid = parse_launchctl_pid(out) if rc == 0 else None
    log_path = _log_path_from_plist(plist_path)
    log_age: float | None = None
    if log_path and os.path.exists(log_path):
        log_age = max(0.0, utcnow() - os.path.getmtime(log_path))
    program_path = _program_path_from_plist(plist_path)
    if (
        label.startswith(ACTIONS_RUNNER_LABEL_PREFIX)
        and program_path
        and os.path.isabs(program_path)
        and not os.path.isfile(program_path)
    ):
        return AgentHealth(
            label, plist_path, log_path, state, last_exit, log_age, "broken",
            f"declared runner executable is missing: {program_path}; reload cannot repair "
            "a deleted installation — follow launchd/README.md#persistent-actions-runner-install-missing",
        )
    if label.startswith(ACTIONS_RUNNER_LABEL_PREFIX):
        # Persistent Actions runners do not emit TartCI's poll heartbeat. Their
        # logs may be quiet while idle or throughout a long job, so applying
        # the stale-log classifier below could bootout a healthy runner. This
        # watchdog owns only the fail-closed installation-presence audit for
        # these services; Actions runtime/job health stays with Shipyard.
        #
        # That delegation used to end here, as a bare sentence, and it was
        # wrong for three months: this branch printed a checkmark over a
        # service in a `spawn scheduled` crash loop with 3,684 launches and no
        # `.runner` registration file, while Shipyard knew nothing about this
        # host at all. Both halves passed their own check by pointing at the
        # other.
        #
        # The rule now: a delegation may only pass when it names the ARTIFACT
        # carrying the other side's verdict, and absence of that artifact is a
        # fault. tartci_host_attestation.py writes it; Shipyard's landability
        # preflight reads it and reports Unknown - never Served - when it is
        # missing or stale. The verdict is still not computed here, because
        # that is genuinely Shipyard's half; what changed is that the reader is
        # told where to look and can tell absence from health.
        return AgentHealth(
            label, plist_path, log_path, state, last_exit, log_age, "healthy",
            "declared runner executable exists; runtime health is owned by Shipyard "
            f"via {attestation_reference()}",
        )
    pool_runner = is_pool_runner(label)
    if pool_runner and service_enabled is False:
        return AgentHealth(
            label, plist_path, log_path, state, last_exit, log_age, "healthy",
            "explicitly disabled in launchd; durable lane authority preserved",
        )
    if pool_runner and service_enabled is None:
        return AgentHealth(
            label, plist_path, log_path, state, last_exit, log_age, "unknown",
            "launchd enablement state unavailable; refusing automatic recovery",
        )
    documented = APPLICATION_EXIT_CODES.get(label, {})
    if last_exit is not None and last_exit in documented:
        return AgentHealth(
            label, plist_path, log_path, state, last_exit, log_age, "attention",
            f"exited {last_exit}: {documented[last_exit]}. The agent ran and "
            "reported this itself, so a reload would only repeat it",
        )
    # An interval agent is quiet by design between runs, so the shared bound
    # would call an hourly agent frozen on every other pass. Two intervals is
    # the smallest bound that survives one skipped run; never SHORTER than the
    # shared bound, so a fast agent keeps the 30-minute floor.
    interval_s = _start_interval_from_plist(plist_path)
    effective_stale_s = stale_log_s
    if interval_s is not None:
        effective_stale_s = max(stale_log_s, 2 * interval_s)
    # An uninterruptible interval agent stuck in one run is never healed (a
    # bootout mid-run is unsafe), and launchd starts no later run while it is
    # alive, so "the next interval starts it cleanly" never happens. On
    # 2026-10-02 m1's reclaim sat 14 h in one run while this pass logged it as
    # heal-failed and then rate-limited. Say what it is instead.
    if (label in UNINTERRUPTIBLE_AGENTS and interval_s is not None and state == "running"
            and log_age is not None and log_age > effective_stale_s):
        return AgentHealth(
            label, plist_path, log_path, state, last_exit, log_age, "attention",
            f"one run has gone {int(log_age)}s without a log line (> {effective_stale_s}s, "
            f"at least twice its {interval_s}s interval); launchd starts no later run while it lives and "
            "this agent is never interrupted automatically — read its log, then stop "
            "the run by hand",
        )
    # classify() reads "non-zero exit, fresh log" as a KeepAlive job mid-restart.
    # An interval agent does not restart: it ran, wrote its log, and exited
    # non-zero, so the fresh log is the failing run itself. That used to print
    # a checkmark over it ("reap exited 1 but log fresh"). It is reported, and
    # never healed, because a reload would only repeat the run.
    if (interval_s is not None and last_exit not in (None, 0)
            and state != "running" and log_age is not None
            and log_age <= effective_stale_s):
        return AgentHealth(
            label, plist_path, log_path, state, last_exit, log_age, "attention",
            f"exited {last_exit} on its last run (an interval agent, so the fresh "
            f"log is that run, {int(log_age)}s ago, not a restart); a reload would "
            "only repeat it — read its log",
        )
    expected_loaded = pool_participating and pool_runner
    # A Tart child can wedge before it ever appears in `tart list`, leaving a
    # fresh supervisor and a misleadingly healthy launchd job. The lane-local
    # heartbeat catches that case, but only an idle, readable Tart inventory may
    # authorize recovery.
    if expected_loaded and ".tart-runner-macos" in label and vm_running is False:
        boot_probe = probe_stale_boot(plist_path, launchd_pid)
        if boot_probe.stale:
            return AgentHealth(
                label, plist_path, log_path, state, last_exit, log_age, "wedged",
                f"{boot_probe.reason}; no Tart VM is running", "stale-boot",
            )
        if boot_probe.stale is None:
            return AgentHealth(
                label, plist_path, log_path, state, last_exit, log_age, "unknown",
                f"{boot_probe.reason}; refusing stale boot recovery",
            )
    # The inventory probe is Tart-specific. Never let an idle Tart store
    # authorize recovery of a QEMU lane, whose guest state is independent.
    classify_vm_running = (
        None if ".qemu-runner" in label or ".tart-runner-linux" in label else vm_running
    )
    verdict, reason = classify(
        state, last_exit, log_age, effective_stale_s, classify_vm_running, expected_loaded,
        restart_grace_s, vm_probe_reason
    )
    return AgentHealth(label, plist_path, log_path, state, last_exit,
                       log_age, verdict, reason)


def attestation_reference() -> str:
    """Name the artifact this watchdog delegates runtime health to.

    Reports the path and, when the file is present, its age - so a reader of
    this line can tell "delegated and the other side is looking" apart from
    "delegated into the void", which is what the bare sentence could not say.
    """
    root = os.environ.get("TARTCI_HOME") or os.path.join(os.path.expanduser("~"), ".tartci")
    path = os.path.join(root, "state", "host-attestation.json")
    if not os.path.exists(path):
        return f"{path} (MISSING - delegation is unverified)"
    age = int(max(0.0, utcnow() - os.path.getmtime(path)))
    return f"{path} ({age}s old)"


def is_pool_runner(label: str) -> bool:
    """Whether LABEL is controlled by the host participation toggle."""
    return ".tart-runner" in label or ".qemu-runner" in label


def pool_participating(path: str) -> bool:
    """Read durable pool intent. Missing/unrecognised values preserve legacy ON.

    tartci pool and Shipyard use the numeric 1/0 contract; accepting the old
    true/false spelling keeps deployed hosts compatible.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip().lower() not in {"0", "false", "off", "draining"}
    except OSError:
        return True


def launchctl_reports_absent(rc: int, stderr: str) -> bool:
    """Whether launchctl specifically proved that a service is not loaded."""
    return rc == 113 and "Could not find service" in stderr


def wait_until_unloaded(label: str, timeout_s: float = 10.0,
                        poll_s: float = 0.1) -> bool:
    """Wait for launchd to finish an asynchronous service teardown."""
    deadline = time.monotonic() + timeout_s
    while True:
        rc, _, err = _run(["launchctl", "print", f"{_domain()}/{label}"])
        if launchctl_reports_absent(rc, err):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_s)


class ReloadPlan(NamedTuple):
    """What a full reload would do, decided without changing anything."""
    proceed: bool
    reason: str
    steps: tuple[str, ...]
    exit_timeout: float | None = None


def plan_reload(label: str, plist_path: str) -> ReloadPlan:
    """Run every reload precondition read-only and return the plan.

    Shared by the real reload and `--dry-run`, so a dry run can never report
    success for a reload the real one would refuse.
    """
    dom = _domain()
    target = f"{dom}/{label}"
    bootstrap = f"bootstrap {dom} {plist_path}"
    kickstart = f"kickstart -k {target}"
    loaded_rc, loaded_out, loaded_err = _run(["launchctl", "print", target])
    if loaded_rc == 0:
        state, _ = parse_launchctl_print(loaded_out)
        if state == "running" and label in UNINTERRUPTIBLE_AGENTS:
            # This agent's run cannot be cut anywhere. Refuse loudly and let
            # the next interval start it cleanly.
            return ReloadPlan(False, f"{label} is running and its run cannot be "
                              "interrupted; the next interval starts it cleanly", ())
        exit_timeout = parse_launchctl_exit_timeout(loaded_out)
        if exit_timeout is None or exit_timeout == 0:
            # Zero is infinite; a missing value is likewise not a safe bound.
            # Refuse before bootout because no bounded reload can prove when it
            # is safe to bootstrap the replacement.
            return ReloadPlan(False, f"{label} has no finite ExitTimeOut, so no "
                              "bounded reload can prove its teardown finished", ())
        return ReloadPlan(True, "loaded", (f"bootout {target}", bootstrap, kickstart),
                          exit_timeout)
    if not launchctl_reports_absent(loaded_rc, loaded_err):
        # A permission/domain/IPC error is not proof that bootstrap is safe.
        return ReloadPlan(False, f"launchctl print {target} failed (exit "
                          f"{loaded_rc}): {loaded_err.strip()[:200]}", ())
    return ReloadPlan(True, "not loaded", (bootstrap, kickstart))


def reload_agent(label: str, plist_path: str, dry_run: bool = False) -> bool:
    """Full bootout+bootstrap+kickstart — the ONLY thing that clears a stale
    cached job spec. `kickstart -k` alone re-runs the stale spec, so we never
    use it in isolation."""
    dom = _domain()
    plan = plan_reload(label, plist_path)
    if dry_run or not plan.proceed:
        return plan.proceed
    if plan.exit_timeout is not None:
        _run(["launchctl", "bootout", f"{dom}/{label}"])
        # launchctl bootout can return before the cached job's ExitTimeOut
        # teardown completes. Prove it is gone before loading the new plist.
        if not wait_until_unloaded(label, timeout_s=plan.exit_timeout + 5.0):
            return False
    rc, _, _ = _run(["launchctl", "bootstrap", dom, plist_path])
    if rc != 0:
        return False
    rc2, _, _ = _run(["launchctl", "kickstart", "-k", f"{dom}/{label}"])
    if rc2 != 0:
        return False
    # Prove launchd now owns the service. It may still be starting, so loaded
    # (rather than state=running) is the correct immediate postcondition.
    rc3, _, _ = _run(["launchctl", "print", f"{dom}/{label}"])
    return rc3 == 0


# Exit codes of the explicit `--reload` entry.
RELOAD_OK = 0          # reloaded, or (--dry-run) every precondition passed
RELOAD_FAILED = 1      # a mutation ran and failed its postcondition
RELOAD_REFUSED = 3     # a precondition refused; nothing was changed


def mid_job_refusal(label: str, launch_agents_dir: str | None = None) -> str | None:
    """Why an operator reload of LABEL must not proceed now, or None.

    Per label, not host-wide: a sibling lane building must not block reloading
    an idle one. Unknown refuses like busy.
    """
    import lane_busy

    from pathlib import Path
    row = lane_busy.probe([label], run=_run, agents_dir=Path(launch_agents_dir)
                          if launch_agents_dir else None)[0]
    if row.state == lane_busy.BUSY:
        return (f"lane {label} is mid-job ({row.detail}: {row.worker_command}); "
                "a bootout would kill that work")
    if row.state == lane_busy.UNKNOWN:
        return (f"lane {label} busy state is unknown ({row.detail}); refusing "
                "rather than risk killing a running job")
    return None


# A job_assigned event this old with no closing event is not trusted as a job in
# flight: GitHub's default job timeout is 6 hours, and a lane that lost its
# closing event must still be recoverable eventually. lane_busy still sees a
# live `tart run` or VM lease past this age.
JOB_ASSIGNMENT_MAX_AGE_S = 6 * 3600
# Events that end the lane's current job: its teardown, the supervisor being
# signalled, a terminal receipt, or the next cycle starting.
JOB_CLOSING_EVENTS = frozenset({
    "teardown", "supervisor_signal", "job_terminal_receipt", "lease_acquired",
    "clone_start",
})
EVENTS_TAIL_BYTES = 512 * 1024


def _event_ts(value: Any) -> float | None:
    try:
        return dt.datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return None


def open_job_assignment(events_path: str, now: float | None = None) -> str | None:
    """Evidence that the lane's event log shows a job still assigned, or None.

    Reads only the tail of events.jsonl and skips lines that are not JSON (the
    log also carries plain diagnostic lines). Raises OSError when the log
    exists but cannot be read, so the caller defers rather than heals.
    """
    try:
        fh = open(events_path, "rb")
    except FileNotFoundError:
        return None  # only a genuinely absent log is "no evidence"
    with fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        start = max(0, size - EVENTS_TAIL_BYTES)
        # Drop the first line only when the window starts mid-record: the
        # byte before the window is not a newline.
        cut = False
        if start > 0:
            fh.seek(start - 1)
            cut = fh.read(1) != b"\n"
        fh.seek(start)
        tail = fh.read().decode("utf-8", errors="replace")
    lines = tail.splitlines()
    if cut and lines:
        lines = lines[1:]  # the first line is cut
    assigned: tuple[float, dict[str, Any]] | None = None
    for line in lines:
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        event = row.get("event")
        if event == "job_assigned":
            ts = _event_ts(row.get("ts"))
            if ts is not None:
                assigned = (ts, row)
        elif event in JOB_CLOSING_EVENTS:
            assigned = None
    if assigned is None:
        return None
    ts, row = assigned
    age = (utcnow() if now is None else now) - ts
    if age > JOB_ASSIGNMENT_MAX_AGE_S:
        return None
    return (f"job_assigned {int(max(0.0, age))}s ago with no teardown "
            f"(vm {row.get('vm') or '-'}: {str(row.get('detail') or '')[:120]})")


def heal_deferral(health: AgentHealth, launch_agents_dir: str | None = None) -> str | None:
    """Why an unattended heal of this wedged lane must wait, or None to heal.

    A heal is a bootout, which kills any job the lane is running. The verdict
    alone cannot prove the lane idle: a long job writes nothing to the lane log,
    and a wrong TART_HOME makes the VM inventory read idle. So ask the lane
    itself, and defer on busy, on unknown, and on any error.
    """
    try:
        declared = _runner_state_from_plist(health.plist)
        if declared is not None:
            evidence = open_job_assignment(os.path.join(declared[0], "events.jsonl"))
            if evidence is not None:
                return evidence
        if health.signature == "stale-boot":
            return None
        return mid_job_refusal(health.label, launch_agents_dir)
    except Exception as exc:  # noqa: BLE001 - an unreadable lane is not an idle lane
        return f"busy check failed: {exc}"


def inventory_mismatch(vm_probe: TartVMProbe,
                       leases: list[dict[str, Any]] | None = None) -> str | None:
    """One line naming the store when Tart lists nothing but live macOS VM
    leases exist, so a wrong TART_HOME is visible in the watchdog log."""
    if not vm_probe.empty:
        return None
    try:
        if leases is None:
            import lane_busy  # noqa: PLC0415 - sibling module
            leases = lane_busy.lease_records()
        live = []
        for row in leases or []:
            pid = row.get("pid")
            if row.get("command_kind") != "tart-macos-vm" or not isinstance(pid, int):
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                pass
            live.append(row)
    except Exception:  # noqa: BLE001 - a report line must never stop the pass
        return None
    if not live:
        return None
    names = ", ".join(str(r.get("vm_name") or r.get("id") or "-") for r in live[:4])
    return (f"inventory-mismatch: TART_HOME={vm_probe.tart_home} lists no VMs but "
            f"{len(live)} live tart-macos-vm lease(s) exist ({names})")


def reload_command(label: str, launch_agents_dir: str, *, dry_run: bool,
                   allow_mid_job: bool) -> int:
    """The explicit tartci launchd reload LABEL entry, with every guard."""
    plist = os.path.join(launch_agents_dir, f"{label}.plist")
    verb = "would" if dry_run else "will"
    if not os.path.exists(plist):
        print(f"launchd-watchdog: REFUSE: no plist for {label} at {plist}",
              file=sys.stderr)
        return RELOAD_REFUSED if dry_run else RELOAD_FAILED
    def log(outcome: str) -> None:
        # Who reloaded which lane (scripts/manual_change_log.py); never fails.
        if dry_run:
            return
        try:
            import manual_change_log  # noqa: PLC0415 - sibling module
            manual_change_log.record("launchd reload", outcome,
                                     [label] + (["--force"] if allow_mid_job else []))
        except Exception:  # noqa: BLE001 - the record never blocks the reload
            pass

    if allow_mid_job:
        log("forced: mid-job check skipped")
    else:
        refusal = mid_job_refusal(label, launch_agents_dir)
        if refusal is not None:
            log(f"refused: {refusal}")
            print(f"launchd-watchdog: REFUSE: {refusal}.\n"
                  "  Instead: wait for the lane to go idle and re-run, or run "
                  "tartci pool drain so it finishes its job and stops.\n"
                  "  Override (kills the job): tartci launchd reload "
                  f"{label} --force (or --allow-mid-job)", file=sys.stderr)
            return RELOAD_REFUSED
        log("proceeding: lane idle")
    plan = plan_reload(label, plist)
    if not plan.proceed:
        print(f"launchd-watchdog: REFUSE: {plan.reason}", file=sys.stderr)
        return RELOAD_REFUSED
    for step in plan.steps:
        print(f"launchd-watchdog: {verb} {step}")
    if dry_run:
        return RELOAD_OK
    ok = reload_agent(label, plist)
    print(f"launchd-watchdog: reloaded {label} — {'ok' if ok else 'FAILED'}")
    return RELOAD_OK if ok else RELOAD_FAILED


# ── configuration drift (report only) ───────────────────────────────────────
#
# The heal pass runs on its own StartInterval, so it is the one place that
# sees installed-vs-declared drift without anyone remembering to ask. It only
# ever logs: acting on drift (a reload, a refusal) would turn a configuration
# difference into an outage.

DEFAULT_CONFIG_WARN_INTERVAL_S = 21600  # re-warn an unchanged verdict every 6h
_TOML_PYTHONS = ("python3.12", "python3.11", "python3", "/opt/homebrew/bin/python3.12",
                 "/opt/homebrew/bin/python3.11", "/opt/homebrew/bin/python3",
                 "/usr/local/bin/python3")


def _toml_python() -> str | None:
    for candidate in _TOML_PYTHONS:
        resolved = shutil.which(candidate) or (candidate if os.path.isfile(candidate) else None)
        if resolved and subprocess.run([resolved, "-c", "import tomllib"],
                                        capture_output=True).returncode == 0:
            return resolved
    return None


def config_verdicts(config: str, receipt: str, support_root: str | None = None) -> dict:
    """Profile-drift + supply verdicts from this support root. Never raises."""
    if not os.path.isfile(config):
        return {"profile_drift": {"state": "not_applicable"},
                "supply": {"state": "not_applicable"}}
    root = support_root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    unknown = lambda why: {"profile_drift": {"state": "unknown", "reason": why},  # noqa: E731
                           "supply": {"state": "unknown", "reason": why}}
    python = _toml_python()
    if python is None:
        return unknown("no Python 3.11+ interpreter with tomllib")
    try:
        proc = subprocess.run(
            [python, os.path.join(root, "scripts", "macos_fleet_lanes.py"),
             "config-verdicts", "--config", config, "--support-root", root,
             "--receipt", receipt, "--json"],
            capture_output=True, text=True, timeout=60)
        value = json.loads(proc.stdout)
        if not isinstance(value, dict):
            raise ValueError("not an object")
        return value
    except Exception as exc:  # noqa: BLE001 - an unread verdict is unknown
        return unknown(f"config check failed: {exc}")


def refresh_skew(interval_s: int = 1800) -> None:
    """Re-measure tartci's skew against main at most every interval_s.

    Read-only (a git fetch into the tartci-owned update checkout). Keeps the
    skew line in pool status, doctor and this log current even on a host
    that never runs the self-update agent.
    """
    python = _toml_python()
    if python is None:
        return
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        subprocess.run([python, os.path.join(root, "scripts", "fleet_self_update.py"),
                        "--refresh-skew", "--if-older", str(interval_s)],
                       capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        pass


def refresh_tools(interval_s: int = 1800, timeout_s: int = 600) -> str | None:
    """Re-measure Shipyard and pulp CLI freshness at most every interval_s.

    Also where an automatic tool update runs (tool_freshness.py applies a
    behind tool whose settings allow it, then re-reads and verifies it), so a
    merged release reaches this host without anyone logging in.

    Returns why the refresh itself failed, or None. Exit 1 with no traceback
    is tool_freshness reporting a stale tool, which the config WARN already
    carries; a crash, a timeout or a missing interpreter is this pass failing,
    and used to be swallowed without a trace.
    """
    python = _toml_python()
    if python is None:
        return "no Python 3.11+ interpreter with tomllib"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        proc = subprocess.run([python, os.path.join(root, "scripts", "tool_freshness.py"),
                               "--refresh", "--if-older", str(interval_s)],
                              capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return f"timed out after {timeout_s}s"
    except OSError as exc:
        return f"could not run: {exc}"
    if proc.returncode not in (0, 1) or "Traceback" in (proc.stderr or ""):
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return f"exit {proc.returncode}: {tail[-1] if tail else 'no output'}"
    return None


def keychain_unlock_agent_pass(home: str | None = None,
                               run=subprocess.run) -> str | None:
    """Reinstall the keychain-unlock agent where keychain.env exists.

    The installer is idempotent (a current, loaded agent is left alone), so a
    host whose agent was removed, never installed, or rendered from an older
    template gets it back on the next heal pass. Returns the line to log.
    """
    home = home or os.path.expanduser("~")
    if not os.path.isfile(os.path.join(home, ".config", "pulp", "secrets", "keychain.env")):
        return None
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        proc = run(["/bin/bash", os.path.join(root, "scripts", "install_keychain_unlock_agent.sh"),
                    "--install"], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{_iso(utcnow())} launchd-watchdog: WARN keychain-unlock agent install FAILED ({exc})"
    text = (proc.stdout or "").strip()
    if proc.returncode != 0:
        detail = (proc.stderr or text).strip().splitlines()
        return (f"{_iso(utcnow())} launchd-watchdog: WARN keychain-unlock agent install FAILED "
                f"(exit {proc.returncode}: {detail[-1] if detail else 'no output'})")
    if "already installed and loaded" in text:
        return None
    return f"{_iso(utcnow())} launchd-watchdog: keychain-unlock agent (re)installed"


ATTESTATION_LABEL = "com.danielraffel.shipyard.host-attestation"


def _sha256(path: str) -> str | None:
    import hashlib  # noqa: PLC0415 - only this pass hashes
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return None


def attestation_python(timeout_s: float = 60.0) -> str | None:
    """The interpreter install_host_attestation.sh would pin now, or None.

    `--print-python` makes no change. None when the installer refuses or
    cannot be run: the pass then judges the writer alone, as before."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        import bounded_subprocess  # noqa: PLC0415 - sibling module
        proc = bounded_subprocess.run_bounded(
            ["/bin/bash", os.path.join(root, "scripts", "install_host_attestation.sh"),
             "--print-python"], timeout=timeout_s, operation="attestation-python")
    except Exception:  # noqa: BLE001 - the heal pass must go on
        return None
    lines = (proc.stdout or "").strip().splitlines()
    if proc.returncode != 0 or not lines or not lines[-1].startswith("/"):
        return None
    return lines[-1]


def _bounded_run(argv: list[str], *, timeout: float, env: dict | None = None,
                 **_ignored) -> subprocess.CompletedProcess:
    """`run_bounded` for this pass: a child stuck in an uninterruptible wait
    cannot hold the watchdog."""
    import bounded_subprocess  # noqa: PLC0415 - sibling module
    return bounded_subprocess.run_bounded(argv, timeout=timeout, env=env,
                                          operation="host-attestation")


def _attestation_loaded(label: str) -> bool:
    try:
        return _bounded_run(["/bin/launchctl", "print", f"{_domain()}/{label}"],
                            timeout=15).returncode == 0
    except Exception:  # noqa: BLE001 - unknown reads as not loaded: change nothing
        return False


def _unstable_interpreter(path: str) -> bool:
    """Whether scripts/tcc_risk_lint.py flags `path` as a privacy identity
    that changes (a Homebrew Cellar, ad-hoc or unsigned binary, or /Volumes)."""
    import tcc_risk_lint  # noqa: PLC0415 - sibling module
    verdict = tcc_risk_lint.judge_binary(path, tcc_risk_lint.CodesignCache(budget=1))
    return verdict.get("verdict") == "flag"


def _interpreter_available(path: str) -> bool:
    """Whether `path` is an executable file, without touching /Volumes.

    Lexical and symlink-resolving checks run first (readlink only, never a
    stat of the target), so a path on, or symlinked onto, a wedged external
    volume is reported unavailable instead of hanging this process."""
    try:
        import tcc_risk_lint  # noqa: PLC0415 - sibling module
        resolved, stopped = tcc_risk_lint.safe_realpath(path)
        if stopped or tcc_risk_lint.on_volumes(path) or tcc_risk_lint.on_volumes(resolved):
            return False
        return os.access(path, os.X_OK)
    except Exception:  # noqa: BLE001 - unknown reads as unavailable
        return False


def _framework_python(path: str | None) -> bool:
    root = os.environ.get("TARTCI_PYTHON_FRAMEWORK_ROOT") or "/Library/Frameworks/Python.framework"
    return bool(path) and str(path).startswith(root.rstrip("/") + "/Versions/")


def host_attestation_pass(home: str | None = None, run=_bounded_run,
                          loaded=None, pinned_python=None,
                          unstable=None) -> str | None:
    """Redeploy a loaded host-attestation writer that is not this tartci's,
    or that runs a different interpreter than the installer now pins.

    install_host_attestation.sh copies the writer out of the generation into
    ~/.local/share/pulp-landing, so a self-update never reached it: on
    2026-10-02 m3 and m5 still ran a 2026-09-12 writer that reported its own
    previous exit as a finding, a bug main had fixed two days earlier. The
    installer is re-run with the arguments the installed plist already carries
    (every --advertise, the generation and the interval), so a host keeps
    attesting exactly what it attested. A host without the agent, or with it
    unloaded, is left alone: installing or re-enabling it is an operator's call.
    The interpreter is the agent's macOS privacy identity: a plist rendered
    before the installer pinned the python.org framework binary still runs
    /opt/homebrew/bin/python3, an ad-hoc Cellar binary that becomes a new
    identity on every `brew upgrade` (scripts/tcc_risk_lint.py). It is
    re-rendered once; a plist that already runs the pinned interpreter is left
    alone, so this never loops. The re-pin runs only when the current
    interpreter is one the tcc-risk lint flags AND the installer would pin the
    python.org framework binary: an operator's TARTCI_ATTESTATION_PYTHON choice
    that the lint accepts is never touched, nothing is ever re-pinned toward
    Homebrew, and a framework python whose probe fails once does not flap.
    A writer redeploy keeps an accepted interpreter the same way.
    Returns the line to log, or None when there is nothing to say. Never raises.
    """
    home = home or os.path.expanduser("~")
    plist_path = os.path.join(home, "Library", "LaunchAgents", f"{ATTESTATION_LABEL}.plist")
    if not os.path.isfile(plist_path):
        return None
    is_loaded = loaded if loaded is not None else _attestation_loaded
    if not is_loaded(ATTESTATION_LABEL):
        return None
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    source = _sha256(os.path.join(root, "scripts", "tartci_host_attestation.py"))
    installed = _sha256(os.path.join(home, ".local", "share", "pulp-landing", "current",
                                     "tartci_host_attestation.py"))
    if source is None:
        return None
    try:
        with open(plist_path, "rb") as fh:
            plist = plistlib.load(fh)
        argv = [str(a) for a in plist.get("ProgramArguments") or []]
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        if source == installed:
            return None
        return (f"{_iso(utcnow())} launchd-watchdog: WARN host-attestation writer is stale "
                f"but its plist is unreadable ({exc}); not redeployed")
    current = argv[0] if argv else ""
    try:
        flagged = bool(current) and (unstable or _unstable_interpreter)(current)
    except Exception:  # noqa: BLE001 - an unreadable verdict changes nothing
        flagged = False
    wanted = (pinned_python or attestation_python)() if flagged else None
    move = flagged and _framework_python(wanted) and wanted != current
    repin = None
    if source == installed:
        if not move:
            return None
        repin = (current, wanted)
    env = dict(os.environ)
    env.pop("TARTCI_ATTESTATION_PYTHON", None)
    if current and not move and _interpreter_available(current):
        # Keep the interpreter the plist runs: an operator's choice, or the
        # unstable one when no framework python is available to move to. A
        # vanished one is left to the installer to choose, so it never refuses
        # every pass.
        env["TARTCI_ATTESTATION_PYTHON"] = current
    try:
        args: list[str] = []
        generation = (plist.get("EnvironmentVariables") or {}).get("PULP_ATTESTATION_GENERATION")
        if generation:
            args += ["--generation", str(generation)]
        if isinstance(plist.get("StartInterval"), int):
            args += ["--interval", str(plist["StartInterval"])]
        for i, value in enumerate(argv[:-1]):
            if value == "--advertise":
                args += ["--advertise", argv[i + 1]]
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN host-attestation writer is stale "
                f"but its plist is unreadable ({exc}); not redeployed")
    try:
        proc = run(["/bin/bash", os.path.join(root, "scripts", "install_host_attestation.sh"),
                    *args], timeout=120, env=env)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return f"{_iso(utcnow())} launchd-watchdog: WARN host-attestation redeploy FAILED ({exc})"
    was = (installed or "absent")[:12]
    if repin is not None:
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            return (f"{_iso(utcnow())} launchd-watchdog: WARN host-attestation repin "
                    f"{repin[0]} -> {repin[1]} FAILED (exit {proc.returncode}: "
                    f"{detail[-1] if detail else 'no output'})")
        return (f"{_iso(utcnow())} launchd-watchdog: host-attestation interpreter repinned "
                f"{repin[0]} -> {repin[1]}")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return (f"{_iso(utcnow())} launchd-watchdog: WARN host-attestation redeploy {was} -> "
                f"{source[:12]} FAILED (exit {proc.returncode}: "
                f"{detail[-1] if detail else 'no output'})")
    return (f"{_iso(utcnow())} launchd-watchdog: host-attestation writer redeployed "
            f"{was} -> {source[:12]}")


QUEUE_SATURATION_LABEL = "com.danielraffel.pulp.queue-saturation"


SCHEDULE_BACKSTOP_LABEL = "com.danielraffel.pulp.schedule-backstop"


def desired_agent_plist(label: str, home: str, installed: dict, keep_prefix: str) -> dict:
    """`label`'s template rendered for `home`, keeping the host's own `keep_prefix` values."""
    import re  # noqa: PLC0415
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "launchd", f"{label}.plist.template")
    with open(path, "rb") as fh:
        source = re.sub(rb"<!--.*?-->", b"", fh.read(), flags=re.DOTALL)
    desired = plistlib.loads(source.replace(b"$HOME", home.encode()))
    env = desired.setdefault("EnvironmentVariables", {})
    for key, value in (installed.get("EnvironmentVariables") or {}).items():
        if key.startswith(keep_prefix) and value:
            env[key] = value
    return desired


def desired_queue_saturation_plist(home: str, installed: dict) -> dict:
    """The template rendered for `home`, keeping the host's own PULP_SAT_* values."""
    return desired_agent_plist(QUEUE_SATURATION_LABEL, home, installed, "PULP_SAT_")


def template_agent_pass(label: str, keep_prefix: str, name: str, home: str | None = None,
                        run=subprocess.run, loaded=None) -> str | None:
    """Re-render a loaded hand-installed agent that no longer matches its template.

    Nothing re-rendered these after install: m5's queue-saturation copy from
    2026-07-19 predated the required PULP_SAT_GH_CLI and failed on every run
    for two months, and agents kept running scripts from a stale checkout
    after their templates moved onto the installed generation (m3's schedule
    backstop, on 2026-10-03). The host's `keep_prefix` tuning (a live apply or
    authority switch, for one) is kept; an absent or unloaded agent is left
    alone. Returns the line to log, or None.
    """
    home = home or os.path.expanduser("~")
    plist_path = os.path.join(home, "Library", "LaunchAgents", f"{label}.plist")
    if not os.path.isfile(plist_path):
        return None
    is_loaded = loaded if loaded is not None else (
        lambda target: _run(["launchctl", "print", f"{_domain()}/{target}"])[0] == 0)
    if not is_loaded(label):
        return None
    try:
        with open(plist_path, "rb") as fh:
            installed = plistlib.load(fh)
        desired = desired_agent_plist(label, home, installed, keep_prefix)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN {name} agent unreadable "
                f"({exc}); not re-rendered")
    if installed == desired:
        return None
    try:
        tmp = f"{plist_path}.tmp"
        with open(tmp, "wb") as fh:
            plistlib.dump(desired, fh)
        os.replace(tmp, plist_path)
        domain = f"gui/{os.getuid()}"
        run(["launchctl", "bootout", f"{domain}/{label}"],
            capture_output=True, text=True, timeout=30)
        boot = run(["launchctl", "bootstrap", domain, plist_path],
                   capture_output=True, text=True, timeout=30)
        if boot.returncode == 0:
            # A RunAtLoad launch is speculative and launchd can defer it
            # indefinitely on a busy host; kickstart makes it on-demand.
            run(["launchctl", "kickstart", f"{domain}/{label}"],
                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{_iso(utcnow())} launchd-watchdog: WARN {name} re-render FAILED ({exc})"
    if boot.returncode != 0:
        return (f"{_iso(utcnow())} launchd-watchdog: WARN {name} re-rendered but "
                f"bootstrap failed (exit {boot.returncode}: {(boot.stderr or '').strip()[:200]})")
    return f"{_iso(utcnow())} launchd-watchdog: {name} agent re-rendered from its template"


def queue_saturation_pass(home: str | None = None, run=subprocess.run,
                          loaded=None) -> str | None:
    return template_agent_pass(QUEUE_SATURATION_LABEL, "PULP_SAT_", "queue-saturation",
                               home, run, loaded)


def schedule_backstop_pass(home: str | None = None, run=subprocess.run,
                           loaded=None) -> str | None:
    return template_agent_pass(SCHEDULE_BACKSTOP_LABEL, "TARTCI_BACKSTOP_", "schedule-backstop",
                               home, run, loaded)


def queue_tick_pass() -> str | None:
    """Reinstall a loaded Shipyard queue tick whose copy is not this tartci's.

    The installer copies the tick out of the generation, so a self-update never
    reached it (scripts/queue_tick_refresh.py). Returns the line to log, or None
    when there is nothing to say. Never raises.
    """
    try:
        import queue_tick_refresh  # noqa: PLC0415 - sibling module
        result = queue_tick_refresh.refresh(fix=True)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return f"{_iso(utcnow())} launchd-watchdog: WARN queue-tick refresh FAILED ({exc})"
    state = result.get("state")
    # An unloaded stale copy was switched off by someone: pool status names it,
    # and repeating it every five minutes here would only bury the log.
    if state in ("current", "not_installed", "drift_unloaded"):
        return None
    if state == "refreshed":
        return (f"{_iso(utcnow())} launchd-watchdog: queue tick reinstalled from this tartci "
                f"({', '.join(result.get('files', []))}; {' '.join(result.get('args', []))})")
    return (f"{_iso(utcnow())} launchd-watchdog: WARN queue tick {state}: "
            f"{result.get('detail')}")


def config_problem(value: dict) -> str | None:
    """One-line summary when anything is not ok, else None."""
    parts = []
    for key, good in (("profile_drift", "in_sync"), ("supply", "match")):
        row = value.get(key) if isinstance(value.get(key), dict) else {}
        state = row.get("state") or "unknown"
        if state in (good, "not_applicable"):
            continue
        detail = row.get("keys") or row.get("mismatched") or ([row["reason"]] if row.get("reason") else [])
        parts.append(f"{key}={state.upper()}" + (f" ({', '.join(detail)})" if detail else ""))
    # tartci's own skew goes last: it must never push the profile/supply
    # verdicts out of the WARN line. The WARN itself is rate-limited per
    # distinct summary, so an unchanged skew is not repeated every pass.
    self_update = value.get("self_update") if isinstance(value.get("self_update"), dict) else {}
    if self_update.get("problem"):
        parts.append(f"self_update={self_update['problem']}")
    for key in ("gate_reserve", "tool_freshness", "host_vitals"):
        row = value.get(key) if isinstance(value.get(key), dict) else {}
        if row.get("problem"):
            parts.append(f"{key}={row['problem']}")
    return "; ".join(parts) or None


def build_disagreement_pass(fleet_config: str, timeout_s: float = 300) -> dict:
    """One report-only cross-host build disagreement cycle. Never raises.

    `scripts/build_disagreement_watch.py` owns enablement (the fleet profile's
    `[build_disagreement] enabled = true`), the 15-minute floor, the detector's
    budgets and the per-(host, fingerprint) alarm dedup. This pass only runs it
    under a tomllib-capable interpreter and hands back its report; nothing it
    returns can heal, reset or reschedule anything.
    """
    if not os.path.isfile(fleet_config):
        return {"state": "disabled", "ran": False, "reason": "no installed fleet profile"}
    python = _toml_python()
    if python is None:
        return {"state": "unknown", "ran": False, "code": "no_tomllib",
                "detail": "no Python 3.11+ interpreter with tomllib"}
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        proc = subprocess.run(
            [python, os.path.join(root, "scripts", "build_disagreement_watch.py"),
             "cycle", "--profile-file", fleet_config, "--json"],
            capture_output=True, text=True, timeout=timeout_s)
        value = json.loads(proc.stdout)
        if not isinstance(value, dict):
            raise ValueError("not an object")
        return value
    except Exception as exc:  # noqa: BLE001 - an unread cycle is unknown
        return {"state": "unknown", "ran": False, "code": "watch_unreadable",
                "detail": f"{type(exc).__name__}: {exc}"}


def should_warn_config(summary: str | None, state: dict, now: float,
                       interval_s: int) -> bool:
    if summary is None:
        return False
    return state.get("summary") != summary or now - float(state.get("warned_at", 0)) >= interval_s


def _config_state_file() -> str:
    return os.path.join(os.path.dirname(_state_file()), "launchd-watchdog-config.json")


# ── host left OFF by a failed self-update ───────────────────────────────────

def _installed_tartci() -> str:
    shim = os.path.expanduser("~/.local/bin/tartci")
    if os.path.isfile(shim):
        return shim
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tartci")


def _pool_on() -> tuple[int, str]:
    try:
        proc = subprocess.run(["/bin/bash", _installed_tartci(), "pool", "on"],
                              cwd=os.path.expanduser("~"), capture_output=True, text=True,
                              timeout=900)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return proc.returncode, (proc.stderr or proc.stdout).strip()


def vm_boot_pass(status_only: bool = False, now: float | None = None) -> str | None:
    """Tell someone, once per outage, that this host cannot boot VMs.

    The VM-DHCP breaker stops the lanes cloning; this raises a GitHub issue
    naming the host, the doctor command and the remedy, and closes it when a
    VM gets an address (scripts/vm_boot_alert.py). Prints a WARN
    every pass while the outage is due. Never raises.
    """
    try:
        import vm_boot_alert  # noqa: PLC0415 - sibling module
        import vm_dhcp_breaker  # noqa: PLC0415 - sibling module
        now = utcnow() if now is None else now
        if status_only:
            due, why = vm_dhcp_breaker.alert_due(vm_dhcp_breaker.status(), now)
        else:
            out = vm_boot_alert.alert_pass(now=now)
            due, why = out["due"], out["why"]
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN vm-boot check FAILED "
                f"({type(exc).__name__}: {exc}); no alert was raised for a host that "
                "cannot boot VMs")
    if due:
        return f"{_iso(now)} launchd-watchdog: WARN vm-boot: this host cannot boot VMs ({why})"
    return None


def lane_handoff_pass(status_only: bool = False, now: float | None = None) -> str | None:
    """Raise one GitHub issue per episode in which a lane's replacement
    supervisor has waited past its limit for the old one to exit
    (scripts/lane_handoff_alert.py). Prints a WARN every pass while one is
    stuck. Never raises.
    """
    try:
        import lane_handoff_alert  # noqa: PLC0415 - sibling module
        now = utcnow() if now is None else now
        if status_only:
            stuck = lane_handoff_alert.stuck_handoffs(
                Path.home() / ".tartci" / "state", now,
                float(os.environ.get("TARTCI_LANE_HANDOFF_MAX_WAIT",
                                     lane_handoff_alert.MAX_WAIT_SECONDS)))
        else:
            stuck = lane_handoff_alert.alert_pass(now=now)["stuck"]
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN lane-handoff check FAILED "
                f"({type(exc).__name__}: {exc}); a stuck supervisor handoff would not be "
                "reported")
    if stuck:
        lanes = ", ".join(f"{i['lane']} (waiting {i['waited_s'] // 3600} h on pid "
                          f"{i['incumbent']})" for i in stuck)
        return f"{_iso(now)} launchd-watchdog: WARN lane handoff stuck: {lanes}"
    return None


def lane_crash_loop_pass(launch_agents_dir: str, status_only: bool = False,
                         now: float | None = None) -> str | None:
    """Report a lane whose launchd `runs` count jumped while it served no job
    (scripts/lane_crash_loop.py). Report only: it never stops a lane. The
    attestation's launch rate covers persistent Actions runners; this covers
    tartci lanes, which it does not. Never raises.
    """
    try:
        import lane_crash_loop  # noqa: PLC0415 - sibling module
        now = utcnow() if now is None else now
        out = lane_crash_loop.alert_pass(now, launch_agents_dir=launch_agents_dir,
                                         save=not status_only)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN lane-crash-loop check FAILED "
                f"({type(exc).__name__}: {exc}); a crash-looping lane would not be reported")
    if out["found"]:
        lanes = ", ".join(f"{i['lane']} ({i['runs_delta']} launches in {i['window_s'] // 60} "
                          f"min, last exit {i['last_exit_code']})" for i in out["found"])
        return (f"{_iso(now)} launchd-watchdog: WARN lane crash loop, no job served: "
                f"{lanes} (report only)")
    return None


def debug_hold_pass() -> str | None:
    """Expire failed gate VMs kept for debugging (scripts/debug_hold.py): stop
    an inspection left running, delete at TTL or once their PR is merged or
    closed. A no-op with nothing held. Never raises."""
    try:
        import debug_hold  # noqa: PLC0415 - sibling module
        directory = debug_hold.state_dir()
        if not debug_hold.records(directory):
            return None
        out = debug_hold.expire(debug_hold.System(), directory)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN debug-hold expiry FAILED "
                f"({type(exc).__name__}: {exc}); held VMs were not expired")
    if out.get("deleted") or out.get("stopped"):
        return (f"{_iso(utcnow())} launchd-watchdog: debug-hold: deleted "
                f"{[d['name'] + ' (' + d['reason'] + ')' for d in out['deleted']]}, "
                f"stopped {out['stopped']}")
def linux_lane_queue_pass(now: float | None = None) -> str | None:
    """Report jobs queued too long for a Linux fleet lane
    (scripts/linux_lane_queue_alarm.py), on every host, so a lane whose own
    host is down is still reported. A failed read is a WARN, never silence.
    Never raises.
    """
    try:
        import linux_lane_queue_alarm  # noqa: PLC0415 - sibling module
        out = linux_lane_queue_alarm.alert_pass(now=now)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN linux-lane queue check FAILED "
                f"({type(exc).__name__}: {exc}); a stuck Linux lane would not be reported")
    if out.get("skipped"):
        return None
    if out.get("warn"):
        return f"{_iso(utcnow())} launchd-watchdog: WARN linux-lane queue: {out['warn']}"
    lines = [f"{lane}: {len(jobs)} job(s) queued past the alarm"
             for lane, jobs in sorted(out.get("overdue", {}).items())]
    lines += [f"{lane}: check FAILED ({why}; {out.get('consecutive_failures', 0)} pass(es) in a row)"
              for lane, why in sorted(out.get("failed", {}).items())]
    lines += [f"{label}: owner message NOT sent ({why})"
              for label, why in sorted(out.get("notify_failed", {}).items())]
    if lines:
        return (f"{_iso(utcnow())} launchd-watchdog: WARN linux-lane queue: "
                + "; ".join(lines))
    return None


def blocked_lane_pass(now: float | None = None) -> str | None:
    """ERROR for every lane on this host blocked past 30 min, and one page to
    the lead per lane per 30 min (scripts/blocked_lane_alarm.py). A status that
    cannot be read is a WARN, never silence. Never raises.
    """
    try:
        import blocked_lane_alarm  # noqa: PLC0415 - sibling module
        out = blocked_lane_alarm.alert_pass(now=now)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN blocked-lane check FAILED "
                f"({type(exc).__name__}: {exc}); a blocked lane would not be reported")
    if out.get("skipped"):
        return None
    if out.get("error"):
        return (f"{_iso(utcnow())} launchd-watchdog: WARN blocked-lane check FAILED "
                f"({out['error']}); a blocked lane would not be reported")
    lines = [f"{label} blocked {seconds // 60} min"
             for label, seconds in sorted(out.get("overdue", {}).items())]
    lines += [f"{label}: lead message NOT sent ({why})"
              for label, why in sorted(out.get("failed", {}).items())]
    if lines:
        return f"{_iso(utcnow())} launchd-watchdog: ERROR blocked lane: " + "; ".join(lines)
    return None


def job_limit_pass(launch_agents_dir: str, now: float | None = None) -> str | None:
    """Tell the lead about a job near this host's own job limit, or ended by it
    (scripts/job_limit_alarm.py). Never raises.
    """
    try:
        import job_limit_alarm  # noqa: PLC0415 - sibling module
        out = job_limit_alarm.alert_pass(launch_agents_dir, now=now)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN job-limit check FAILED "
                f"({type(exc).__name__}: {exc}); a job near its limit would not be reported")
    lines = out["told"] + [f"{text} Lead message NOT sent ({why})." for text, why in out["failed"]]
    if lines:
        return f"{_iso(utcnow())} launchd-watchdog: WARN job limit: " + " ".join(lines)
    return None


def peer_stall_pass(now: float | None = None) -> str | None:
    """Tell someone when a PEER's launchd has stalled (scripts/peer_stall_alert.py).

    A stalled host cannot be relied on to alert about itself, so each host
    reads its peers' guard receipts over SSH, at most every 30 min, and opens
    (or adopts) one issue per stalled peer. Runs after the heal work so a slow
    peer never delays it. Prints a WARN for each peer past the threshold.
    Never raises.
    """
    try:
        import peer_stall_alert  # noqa: PLC0415 - sibling module
        out = peer_stall_alert.alert_pass(now=utcnow() if now is None else now)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN peer-stall check FAILED "
                f"({type(exc).__name__}: {exc}); a stalled peer would not be reported")
    if out.get("skipped"):
        return None
    stalled = [f"{peer} since {v.get('since')} ({v.get('hours')} h)"
               for peer, v in sorted((out.get("peers") or {}).items()) if v.get("active")]
    if stalled:
        return (f"{_iso(utcnow() if now is None else now)} launchd-watchdog: WARN peer-stall: "
                f"launchd stalled on {'; '.join(stalled)}")
    return None


def consent_alert_reading(save: bool = True, observe=None,
                          timeout_s: float = 10.0) -> dict[str, Any] | None:
    """This pass's privacy-consent-alert reading (scripts/tcc_prompt.py), or
    None when it could not be taken. Never raises.

    With an alert on screen it runs the fresh launchd probe of the store
    itself, so the reading does not depend on this watchdog's own store probe
    (whose context may hold a grant and answer while ungranted jobs hang).
    """
    try:
        tart_home, _ = resolve_tart_home()
        state_dir = os.path.join(os.environ.get(
            "TARTCI_HOME", os.path.expanduser("~/.tartci")), "state")
        launchd = (tcc_wedge.launchd_probe_from_env(tart_home, state_dir, timeout_s)
                   if tart_home else None)
        return (observe or tcc_prompt.observe)(
            save=save, launchd=launchd,
            context=tcc_wedge.context_probe_from_env(timeout_s=timeout_s))
    except Exception:  # noqa: BLE001 - the store pass must go on without it
        return None


def tcc_prompt_pass(reading: dict[str, Any] | None, store_state: dict[str, Any] | None,
                    now: float | None = None, issue=None, close=None,
                    heal=None) -> str | None:
    """Page once per episode while a consent alert holds the store
    (scripts/tcc_prompt.py). Never raises."""
    if not reading:
        return None
    try:
        return tcc_prompt.alert_pass(reading, store_state,
                                     now=utcnow() if now is None else now,
                                     fresh_s=tcc_wedge.FRESH_S,
                                     heal_after_s=tcc_wedge.PROMPT_HEAL_AFTER_S,
                                     issue=issue, close=close, heal=heal,
                                     heal_enabled=os.environ.get("TARTCI_TCC_HEAL", "1") != "0")
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN tcc-prompt check FAILED "
                f"({type(exc).__name__}: {exc}); a waiting consent alert would not be paged")


def tcc_stuck_jobs_pass(store_state: dict[str, Any], *, dry_run: bool,
                        **kwargs) -> str | None:
    """During a TCC wedge, page once per episode the launchd jobs held in
    open() on /Volumes, with the command that clears them
    (scripts/tcc_stuck_jobs.py). Report only. Never raises."""
    try:
        import tcc_stuck_jobs  # noqa: PLC0415 - sibling module
        lines = tcc_stuck_jobs.report_pass(store_state, dry_run=dry_run, **kwargs)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN tcc-wedge stuck-job check FAILED "
                f"({type(exc).__name__}: {exc}); jobs stuck on the store would not be paged")
    return "\n".join(lines) or None


def tcc_risk_pass(now: float | None = None, **kwargs) -> str | None:
    """At most every 15 min, report loaded LaunchAgents that can raise a
    privacy prompt (scripts/tcc_risk_lint.py). Report only. Never raises."""
    try:
        import tcc_risk_lint  # noqa: PLC0415 - sibling module
        lines = tcc_risk_lint.watchdog_pass(utcnow() if now is None else now, **kwargs)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN tcc-risk check FAILED "
                f"({type(exc).__name__}: {exc}); prompt-prone agents would not be reported")
    return "\n".join(lines) or None


def interpreter_refusal_pass(now: float | None = None, issue=None, close=None) -> str | None:
    """Raise one issue while a tartci LaunchAgent on this host refuses to run
    an unpinned interpreter (scripts/interpreter_alert.py). Never raises."""
    try:
        import interpreter_alert  # noqa: PLC0415 - sibling module
        return interpreter_alert.alert_pass(utcnow() if now is None else now,
                                            issue=issue, close=close)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN interpreter check FAILED "
                f"({type(exc).__name__}: {exc})")


def interpreter_grant_pass(now: float | None = None, probe=None, issue=None,
                           close=None) -> str | None:
    """About hourly, prove this host's current lane interpreters can still use
    the VM store from launchd, and raise one issue when one cannot
    (scripts/interpreter_grant_check.py). Never takes the host off; never raises."""
    try:
        import interpreter_grant_check as grant  # noqa: PLC0415 - sibling module
        kwargs = {"issue": issue, "close": close}
        if probe is not None:
            kwargs["probe"] = probe
        return grant.alert_pass(utcnow() if now is None else now, **kwargs)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN interpreter-grant check FAILED "
                f"({type(exc).__name__}: {exc}); a revoked grant would not be reported")


def scratch_vm_pass(now: float | None = None, tart=None) -> str | None:
    """Warn 30 min before a scratch VM's TTL, then stop and delete it
    (scripts/scratch_vm_ttl.py). Acts only on VMs that command recorded. Never raises."""
    try:
        import scratch_vm_ttl  # noqa: PLC0415 - sibling module; standard library only
        kwargs = {} if tart is None else {"tart": tart}
        lines = scratch_vm_ttl.enforce(utcnow() if now is None else now, **kwargs)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN scratch-vm check FAILED "
                f"({type(exc).__name__}: {exc}); no scratch VM was stopped")
    return "\n".join(lines) or None


def host_hygiene_pass(now: float | None = None, **kwargs) -> str | None:
    """Disk floor and foreign VMs on this host, report-only
    (scripts/host_hygiene.py). Off unless the host opts in. Never raises."""
    try:
        import host_hygiene  # noqa: PLC0415 - sibling module
        lines = host_hygiene.alert_pass(utcnow() if now is None else now, **kwargs)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN host-hygiene check FAILED "
                f"({type(exc).__name__}: {exc}); a full disk or a stray VM would not be reported")
    return "\n".join(lines) or None


def store_stall_pass(now: float | None = None, **kwargs) -> str | None:
    """At most every 15 min, probe the store volumes the profile names and cache
    the result for pool status (scripts/store_stall.py). A volume whose earlier
    probe is still hanging gets no new one. Never raises."""
    try:
        import store_stall  # noqa: PLC0415 - sibling module
        line = store_stall.watchdog_pass(now=now, **kwargs)
        try:
            import lead_relay
            home = Path(os.environ.get("TARTCI_HOME", os.path.expanduser("~/.tartci")))
            value = store_stall.cached(home)
            host = os.environ.get("TARTCI_HOST_ID") or os.uname().nodename.split(".")[0]
            relay_state = home / "state" / "store-stall-lead-relay.json"
            if value.get("state") == "stalled":
                lead_relay.page(relay_state, host, "store_write_stall", value.get("detail", ""), now=now)
            elif value.get("state") == "ok":
                lead_relay.clear(relay_state, host, "store_write_stall",
                                  f"Store/write stall cleared on {host}.")
        except Exception:
            pass
        return line
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN store-stall check FAILED "
                f"({type(exc).__name__}: {exc}); a stalled store would not be reported")


def agent_cargo_pass(now: float | None = None, **kwargs) -> str | None:
    """About hourly, name agents' stale Cargo target dirs, and delete them on a
    host that opted in (scripts/agent_cargo_reap.py). Never raises."""
    try:
        import agent_cargo_reap  # noqa: PLC0415 - sibling module
        lines = agent_cargo_reap.watchdog_pass(utcnow() if now is None else now, **kwargs)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN agent-cargo check FAILED "
                f"({type(exc).__name__}: {exc}); stale build caches would not be reported")
    return "\n".join(lines) or None


def git_maintenance_pass(now: float | None = None, **kwargs) -> str | None:
    """WARN on a git maintenance stampede; run the opted-in nightly pass
    (scripts/git_maintenance_guard.py). Never raises."""
    try:
        import git_maintenance_guard  # noqa: PLC0415 - sibling module
        lines = git_maintenance_guard.watchdog_pass(utcnow() if now is None else now, **kwargs)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN git-maintenance check FAILED "
                f"({type(exc).__name__}: {exc}); a maintenance stampede would not be reported")
    return "\n".join(lines) or None


def tailnet_pass(now: float | None = None) -> str | None:
    """Tell someone when a fleet host is off the tailnet or a fallback route
    to it is broken (scripts/tailnet_peer_alert.py).

    Read-only: one local `tailscale status --json` and one ssh-keyscan per
    route per tick. A host offline, or online in control with its tailnet
    route down, for 10 min; this host's own tailscaled down; or a `-lan` /
    `-wifi` route the fleet-ssh table lists that is dead or reaches another
    machine, raises an issue through the peer-alert path. Prints a WARN for
    each. Never raises.
    """
    try:
        import tailnet_peer_alert  # noqa: PLC0415 - sibling module
        out = tailnet_peer_alert.alert_pass(now=utcnow() if now is None else now)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN tailnet check FAILED "
                f"({type(exc).__name__}: {exc}); a host off the tailnet would not be reported")
    if out.get("skipped"):
        return None
    parts = []
    for host, v in sorted((out.get("hosts") or {}).items()):
        if v.get("state") in ("local", "local_route_down") and v.get("active"):
            parts.append(f"this host ({host}) is off the tailnet: {v.get('detail')} "
                         f"since {v.get('since')}")
        elif v.get("state") == "offline" and v.get("active"):
            parts.append(f"{host} offline since {v.get('since')} ({v.get('minutes')} min)")
        elif v.get("state") == "route_down" and v.get("active"):
            parts.append(f"{host} online in control but its tailnet route is down since "
                         f"{v.get('since')} ({v.get('minutes')} min)")
        elif v.get("state") == "unmapped":
            parts.append(f"{host} has no tailnet node ({v.get('detail')})")
        if (v.get("lan_blind") or {}).get("active"):
            parts.append(f"this host ({host}) cannot reach the LAN since "
                         f"{v['lan_blind'].get('since')}; fallback routes unchecked "
                         "(several hosts at once: suspect the router or switch)")
        for kind, route in sorted((v.get("routes") or {}).items()):
            if route.get("active"):
                parts.append(f"{route.get('alias') or host + '-' + kind} ({route.get('addr')}) "
                             f"{route.get('status')} since {route.get('since')}")
    if out.get("table"):
        parts.append(str(out["table"]))
    if not parts:
        return None
    return (f"{_iso(utcnow() if now is None else now)} launchd-watchdog: WARN tailnet: "
            + "; ".join(parts))


def resolver_health_pass(now: float | None = None) -> str | None:
    """Publish one resolver/TCP probe for peers to read.

    The probe is deliberately best effort. A local probe failure must not stop
    the watchdog's heal and peer paths, and only resolver_health's three-tick
    hysteresis can publish ``resolver_dead``.
    """
    try:
        import resolver_health  # noqa: PLC0415 - sibling module
        state = resolver_health.tick(now=utcnow() if now is None else now)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN resolver check FAILED ({type(exc).__name__}: "
                f"{exc}); no resolver alert state was published")
    if state.get("condition") == "resolver_dead":
        return (f"{_iso(utcnow() if now is None else now)} launchd-watchdog: WARN resolver dead "
                "while TCP alive (peer alert path will report it)")
    return None


def host_off_pass(status_only: bool = False, now: float | None = None) -> str | None:
    """Recover and alert for a host a failed self-update left OFF.

    Returns the line to log, or None when there is nothing to say. Every pass
    while the host is unexpectedly OFF prints a WARN (not rate-limited: this
    is an outage, not drift). Never raises.
    """
    try:
        import host_off  # noqa: PLC0415 - sibling module
        sdir, pool_file = host_off.state_dir(), host_off.pool_state_file()
        now = utcnow() if now is None else now
        outcome = None
        if not status_only:
            outcome = host_off.recover(sdir, pool_file, _pool_on, now=now,
                                       who="launchd-watchdog")
            host_off.alert(sdir, pool_file, host=os.uname().nodename.split(".")[0], now=now)
        current = host_off.status(sdir, pool_file, now)
        failed_on = None if status_only else host_off.failed_on_alert(
            sdir, pool_file, host=os.uname().nodename.split(".")[0], now=now)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{_iso(utcnow())} launchd-watchdog: WARN host-off check FAILED "
                f"({type(exc).__name__}: {exc}); recovery of a host left OFF did not run")
    if outcome and outcome.get("attempted") and outcome.get("ok"):
        return f"{_iso(now)} launchd-watchdog: host was left OFF by a failed self-update; pool on succeeded"
    if current.get("unexpected"):
        tried = ""
        if outcome and outcome.get("attempted"):
            tried = f"; pool on failed: {outcome.get('reason')}"
        elif outcome:
            tried = f"; {outcome.get('reason')}"
        return f"{_iso(now)} launchd-watchdog: WARN host-off: {current['detail']}{tried}"
    if failed_on:
        return f"{_iso(now)} launchd-watchdog: WARN host-off: {failed_on}"
    return None


def _serving_truth_host_id() -> str | None:
    """This host's advertised host_id: TARTCI_HOST_ID, else the installed
    fleet profile's host.id. None when neither says (never a guess)."""
    explicit = os.environ.get("TARTCI_HOST_ID", "").strip()
    if explicit:
        return explicit
    if tomllib is None:
        return None
    profile = os.environ.get("TARTCI_MACOS_FLEET_PROFILE",
                             os.path.expanduser("~/.config/tartci/macos-fleet-profile.toml"))
    try:
        with open(profile, "rb") as fh:
            host = tomllib.load(fh).get("host")
    except (OSError, ValueError):
        return None
    value = host.get("id") if isinstance(host, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def serving_truth_pass(now: float | None = None) -> str | None:
    """Run the rules-only serving monitor for THIS host once per watchdog tick.

    The host judges only itself: its own lane event logs (read back
    LOOKBACK_SECONDS, not whole) and the queued gate jobs its own published
    registrations serve. It is shadow unless TARTCI_SERVING_TRUTH_ALARM=on
    (then it opens one issue per episode); =0 disables the pass. Fail-open
    for the watchdog: a failure is reported, never turned into a host action.
    """
    mode = os.environ.get("TARTCI_SERVING_TRUTH_ALARM", "shadow").lower()
    if mode == "0":
        return None
    stamp = _iso(utcnow() if now is None else now)
    try:
        import gate_job_demand  # noqa: PLC0415 - sibling module
        import host_off  # noqa: PLC0415
        import serving_truth_alarm  # noqa: PLC0415
        state = Path(os.environ.get("TARTCI_HOME", os.path.join(os.path.expanduser("~"), ".tartci"))) / "state"
        events_env = os.environ.get("TARTCI_EVENT_LOG")
        events = [Path(events_env)] if events_env else sorted((state / "macos-fleet").glob("*/events.jsonl"))
        events = [p for p in events if p.exists()]
        if not events:
            return None
        me = _serving_truth_host_id()
        me = gate_job_demand.canonical_host(me) if me else me
        if not me:
            return (f"{stamp} launchd-watchdog: WARN serving-truth skipped: this host's host_id is "
                    "unknown (set TARTCI_HOST_ID or install a fleet profile with host.id)")
        import fleet_source  # noqa: PLC0415 - sibling module; validates a private source
        selected = fleet_source.selected_published_supply()
        advertised_path = str(selected) if selected is not None else ""
        if not advertised_path:
            checkout = os.environ.get("TARTCI_CHECKOUT") or host_off._update_checkout()
            advertised_path = str(Path(checkout) / "fleet/advertised-labels.json") if checkout else ""
        if not advertised_path:
            return (f"{stamp} launchd-watchdog: WARN serving-truth skipped: no advertised-labels.json "
                    "(set TARTCI_ADVERTISED_LABELS or TARTCI_CHECKOUT)")
        advertised = json.loads(Path(advertised_path).read_text())
        current = utcnow() if now is None else now
        jobs, errors = serving_truth_alarm.fetch_demand(
            os.environ.get("TARTCI_GH_CLI", "ghapp"), advertised, me, current)
        rows = serving_truth_alarm.read_event_paths(
            events, current - serving_truth_alarm.LOOKBACK_SECONDS)
        out = serving_truth_alarm.alert_pass(
            state / "serving-truth", rows, jobs, me=me,
            regs=gate_job_demand.registrations(advertised), now=current,
            shadow=mode != "on", demand_errors=errors)
    except Exception as exc:  # noqa: BLE001 - the heal pass must go on
        return (f"{stamp} launchd-watchdog: WARN serving-truth check FAILED "
                f"({type(exc).__name__}: {exc}); no serving alarm was raised")
    parts = []
    # Once per episode: a trip whose episode is already open was reported when
    # it opened, and its evidence stays in the lookback for hours.
    new = [t for t in out.get("trips") or []
           if t.get("episode_key") in out.get("opened_keys", ())]
    if new:
        parts.append(f"{len(new)} rule trip(s) on {me} "
                     f"({', '.join(t['rule'] for t in new)}), evidence recorded")
    if out.get("demand_errors"):
        parts.append(f"gate demand partly unread: {out['demand_errors'][0]}")
    if not parts:
        return None
    return f"{stamp} launchd-watchdog: WARN serving-truth: " + "; ".join(parts)


# ── rate limiting ────────────────────────────────────────────────────────────

def _state_file() -> str:
    home = os.environ.get("HOME", os.path.expanduser("~"))
    d = os.environ.get("TARTCI_HOME", os.path.join(home, ".tartci"))
    return os.path.join(d, "state", "launchd-watchdog.json")


def load_heal_log(path: str) -> dict[str, list[float]]:
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return {}


def heals_in_window(stamps: list[float], now: float, window_s: int) -> list[float]:
    return [t for t in stamps if now - t < window_s]


def should_heal(
    stamps: list[float], now: float, window_s: int, max_heals: int
) -> bool:
    return len(heals_in_window(stamps, now, window_s)) < max_heals


def save_heal_log(path: str, data: dict[str, list[float]]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def store_health_pass(
    *,
    participation_file: str,
    status_only: bool,
    dry_run: bool,
    timeout_s: float = 10.0,
    failure_threshold: int = 2,
    consent_alert: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Probe the Tart store and fail closed after repeated I/O failures.

    `consent_alert` is this pass's tcc_prompt.observe reading; with an alert on
    screen a hang can classify as tcc_prompt_pending.

    State is kept under TARTCI_HOME (normally the internal boot volume).  A
    store timeout must not strand the watchdog, so the probe itself is always
    bounded.  Draining is cooperative and leaves running jobs alone; rebooting
    and process killing are deliberately outside this path.
    """
    try:
        if timeout_s < 1 or timeout_s > 300:
            return {"state": "unknown", "reason": "invalid store health timeout",
                    "drain_required": False}
        if failure_threshold < 1 or failure_threshold > 10:
            return {"state": "unknown", "reason": "invalid store health threshold",
                    "drain_required": False}
        # resolve_tart_home is lexical for TART_HOME; it deliberately does not
        # call isdir/stat on the potentially wedged store.  The bounded child
        # below is the only operation that touches that path.
        tart_home, resolution = resolve_tart_home()
        if tart_home is None:
            return {"state": "unknown", "reason": resolution, "drain_required": False}
        state_path = os.path.join(os.environ.get(
            "TARTCI_HOME", os.path.expanduser("~/.tartci")),
            "state", "store-health.json")
        previous = store_health.load(state_path)
        result = store_health.probe(tart_home, timeout_s=timeout_s)
        state = store_health.next_state(previous, result, failure_threshold)
        state["path"] = tart_home
        state["resolution"] = resolution
        state["failure_threshold"] = failure_threshold
        state["updated_at"] = int(time.time())
        # Which context this reading came from: `tartci doctor fleet` runs its
        # own probe from wherever it is started (often an interactive shell
        # with a cached authorization) and shows both, naming each.
        state["probe_context"] = "launchd watchdog (launchd job)"
        # Past the threshold, name the cause of a hang and, when the readings
        # agree it is a wedged tccd, run the one scoped root heal. The control
        # path is the state directory: internal volume, never the store. A
        # status pass classifies and records, but never heals.
        recovered = None
        try:
            launchd_probe = tcc_wedge.launchd_probe_from_env(
                tart_home, os.path.dirname(state_path), timeout_s)
            recovered = tcc_wedge.watchdog_step(
                state, previous, control_path=os.path.dirname(state_path),
                store_timeout_s=timeout_s, dry_run=dry_run or status_only,
                heal_enabled=os.environ.get("TARTCI_TCC_HEAL", "1") != "0",
                context_probe=tcc_wedge.context_probe_from_env(timeout_s=timeout_s),
                launchd_probe=launchd_probe,
                launchd_probe_disabled=(launchd_probe is None and
                                        os.environ.get("TARTCI_TCC_LAUNCHD_PROBE", "1") == "0"),
                consent_alert=(None if consent_alert is None
                               else (lambda: dict(consent_alert))))
        except Exception as exc:  # noqa: BLE001 - the drain path and the save must survive
            state["classification"] = {"kind": "classifier_error", "reason": str(exc)[:300],
                                       "evidence": {}, "classified_at": _iso(time.time())}
        heal_record = state.get("heal") if isinstance(state.get("heal"), dict) else {}
        if heal_record.get("outcome") == "ineffective" and not (dry_run or status_only):
            import host_off  # noqa: PLC0415 - sibling module
            host_off.event(Path(os.path.dirname(state_path)), "tcc_heal_ineffective",
                           str(heal_record.get("detail"))[:300],
                           {"pids_before": heal_record.get("pids_before"),
                            "pids_after": heal_record.get("pids_after")})
            print(f"{_iso(utcnow())} launchd-watchdog: WARN tcc-heal ineffective: "
                  f"{heal_record.get('detail')} (still paging; a stronger heal is the owner's call)")
        if recovered is not None:
            healed = store_health.next_state(state, recovered, failure_threshold)
            for key in ("state", "consecutive_failures", "last_result", "drain_required"):
                state[key] = healed[key]
            state["action"] = "tcc-healed"
            state.pop("failing_since", None)
        if not status_only and not dry_run:
            store_health.save(state_path, state)
        # Production pool mutation is an explicit rollout decision.  Keep the
        # default report-only for this read-only recovery change; a future
        # drained canary may set TARTCI_STORE_HEALTH_DRAIN=1 after observing
        # the typed health receipts.
        drain_enabled = os.environ.get("TARTCI_STORE_HEALTH_DRAIN") == "1"
        if state.get("drain_required") and not status_only:
            state["action"] = "would-drain" if dry_run else "drain-required"
            if not drain_enabled:
                state["action"] = "report-only"
            elif not dry_run and pool_participating(participation_file):
                tartci = os.path.join(os.path.dirname(os.path.dirname(__file__)), "tartci")
                try:
                    drained = subprocess.run(
                        [tartci, "pool", "drain"], text=True,
                        capture_output=True, timeout=30, check=False,
                    )
                    state["drain_result"] = drained.returncode
                    if drained.returncode == 0:
                        state["action"] = "drained"
                    else:
                        state["action"] = "drain-failed"
                        state["drain_error"] = (drained.stderr or drained.stdout)[-500:]
                except (OSError, subprocess.TimeoutExpired) as exc:
                    state["action"] = "drain-failed"
                    state["drain_error"] = str(exc)
                store_health.save(state_path, state)
        return state
    except Exception as exc:  # noqa: BLE001 - health must not stop the watchdog
        return {"state": "unknown", "reason": f"store health unavailable: {exc}",
                "drain_required": False}


# ── CLI ──────────────────────────────────────────────────────────────────────

def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--status", action="store_true",
                    help="report health only; take no action")
    ap.add_argument("--reload", metavar="LABEL",
                    help="force a full bootout+bootstrap+kickstart of one label")
    ap.add_argument("--dry-run", action="store_true",
                    help="report what heal/reload would do; take no action. "
                    "With --reload: exit 0 if it would proceed, 3 if refused")
    ap.add_argument("--allow-mid-job", "--force", dest="allow_mid_job", action="store_true",
                    help="--reload only: proceed even though the lane is "
                    "mid-job (kills the running VM/job)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--stale-log-seconds", type=int, default=default_stale_log_seconds())
    ap.add_argument("--restart-grace-seconds", type=int,
                    default=DEFAULT_RESTART_GRACE_S)
    ap.add_argument("--max-heals", type=int, default=DEFAULT_MAX_HEALS)
    ap.add_argument("--heal-window-seconds", type=int,
                    default=DEFAULT_HEAL_WINDOW_S)
    ap.add_argument("--launch-agents-dir",
                    default=os.path.join(
                        os.environ.get("HOME", os.path.expanduser("~")),
                        "Library", "LaunchAgents"))
    ap.add_argument("--fleet-config",
                    default=os.path.join(
                        os.environ.get("HOME", os.path.expanduser("~")),
                        ".config", "tartci", "macos-fleet-profile.toml"),
                    help="installed fleet profile checked for drift (report only)")
    ap.add_argument("--fleet-receipt",
                    default=os.path.join(
                        os.environ.get("HOME", os.path.expanduser("~")),
                        ".config", "tartci", "macos-fleet-install.json"))
    ap.add_argument("--config-warn-interval-seconds", type=int,
                    default=DEFAULT_CONFIG_WARN_INTERVAL_S)
    ap.add_argument("--participation-file",
                    default=os.path.join(
                        os.environ.get("HOME", os.path.expanduser("~")),
                        ".config", "tartci", "native-build-participation"))
    ap.add_argument("--store-health-timeout-seconds", type=float, default=10.0)
    ap.add_argument("--store-health-failure-threshold", type=int, default=2)
    args = ap.parse_args(argv)

    if args.reload:
        return reload_command(args.reload, args.launch_agents_dir,
                              dry_run=args.dry_run,
                              allow_mid_job=args.allow_mid_job)

    # First, before anything that can block on a slow volume: a host that a
    # failed self-update left OFF is put back in service and, past 15 min,
    # reported loudly (scripts/host_off.py).
    host_off_line = host_off_pass(status_only=args.status or args.dry_run)
    if host_off_line:
        print(host_off_line)
    vm_boot_line = vm_boot_pass(status_only=args.status or args.dry_run)
    if vm_boot_line:
        print(vm_boot_line)
    handoff_line = lane_handoff_pass(status_only=args.status or args.dry_run)
    if handoff_line:
        print(handoff_line)
    crash_loop_line = lane_crash_loop_pass(args.launch_agents_dir,
                                           status_only=args.status or args.dry_run)
    if crash_loop_line:
        print(crash_loop_line)

    agents = discover_agents(args.launch_agents_dir)
    participating = pool_participating(args.participation_file)
    consent_alert = consent_alert_reading(save=not (args.status or args.dry_run),
                                          timeout_s=args.store_health_timeout_seconds)
    store_health_result = store_health_pass(
        participation_file=args.participation_file,
        status_only=args.status,
        dry_run=args.dry_run,
        timeout_s=args.store_health_timeout_seconds,
        failure_threshold=args.store_health_failure_threshold,
        consent_alert=consent_alert,
    )
    # Page right away, not in the late alert block: an unanswered consent alert
    # holds every launchd open of the store until someone clicks it.
    if not (args.status or args.dry_run):
        prompt_line = tcc_prompt_pass(consent_alert, store_health_result)
        if prompt_line:
            print(prompt_line)
    # Then name the jobs the wedge left blocked in open(): they stay blocked
    # after the alert goes away, and a run that never ends never starts again.
    stuck_line = tcc_stuck_jobs_pass(store_health_result,
                                     dry_run=args.status or args.dry_run)
    if stuck_line and not args.json:
        print(stuck_line)
    # Compute the VM-running guard ONCE per pass, but only after storage health
    # is proven. A Tart inventory call can itself block on a wedged external
    # volume; never let it outrun the bounded storage gate.
    vm_probe = probe_tart_vm_running_after_storage(store_health_result)
    mismatch_line = inventory_mismatch(vm_probe)
    if mismatch_line and not args.json:
        print(f"{_iso(utcnow())} launchd-watchdog: {mismatch_line}")
    disabled = disabled_services()
    health = [
        gather_health(lbl, p, args.stale_log_seconds, vm_probe.running, participating,
                      args.restart_grace_seconds,
                      None if disabled is None else lbl not in disabled,
                      vm_probe.reason)
        for lbl, p in agents
    ]

    now = utcnow()
    heal_log = load_heal_log(_state_file())
    results: list[dict[str, Any]] = []
    acted = False
    heal_failed = False
    for h in health:
        entry: dict[str, Any] = {
            "label": h.label, "plist": h.plist,
            "verdict": h.verdict, "reason": h.reason,
            "state": h.state, "last_exit_code": h.last_exit_code,
            "log_age_s": None if h.log_age_s is None else int(h.log_age_s),
        }
        if h.verdict == "wedged" and not args.status:
            stamps = heal_log.get(h.label, [])
            deferral = heal_deferral(h, args.launch_agents_dir)
            if deferral is not None:
                # Not a heal: no stamp, so it never counts toward the rate limit.
                entry["action"] = "heal-deferred"
                entry["reason"] += f"; heal-deferred: mid-job ({deferral})"
            elif should_heal(stamps, now, args.heal_window_seconds, args.max_heals):
                ok = reload_agent(h.label, h.plist, dry_run=args.dry_run)
                entry["action"] = "would-heal" if args.dry_run else (
                    "healed" if ok else "heal-failed")
                if not args.dry_run:
                    stamps = heals_in_window(stamps, now, args.heal_window_seconds)
                    stamps.append(now)
                    heal_log[h.label] = stamps
                    acted = True
                    heal_failed = heal_failed or not ok
            else:
                entry["action"] = "rate-limited"
                entry["reason"] += (
                    f"; {args.max_heals} heals already in "
                    f"{args.heal_window_seconds}s — logging loudly instead of "
                    "thrashing (likely a genuinely broken plist)")
        results.append(entry)

    if acted:
        save_heal_log(_state_file(), heal_log)

    unhealthy = [r for r in results
                 if r["verdict"] in {"wedged", "broken", "attention"}]
    if not args.status and not args.dry_run and os.path.isfile(args.fleet_config):
        refresh_skew()
        tools_error = refresh_tools()
        if tools_error:
            print(f"{_iso(utcnow())} launchd-watchdog: WARN tool-freshness refresh failed: "
                  f"{tools_error}")
        tick_line = queue_tick_pass()
        if tick_line:
            print(tick_line)
        unlock_line = keychain_unlock_agent_pass()
        if unlock_line:
            print(unlock_line)
        saturation_line = queue_saturation_pass()
        if saturation_line:
            print(saturation_line)
        backstop_line = schedule_backstop_pass()
        if backstop_line:
            print(backstop_line)
        attestation_line = host_attestation_pass()
        if attestation_line:
            print(attestation_line)
        resolver_line = resolver_health_pass()
        if resolver_line:
            print(resolver_line)
        serving_line = serving_truth_pass()
        if serving_line:
            print(serving_line)
        hold_line = debug_hold_pass()
        if hold_line:
            print(hold_line)
        peer_stall_line = peer_stall_pass()
        if peer_stall_line:
            print(peer_stall_line)
        linux_queue_line = linux_lane_queue_pass()
        if linux_queue_line:
            print(linux_queue_line)
        blocked_lane_line = blocked_lane_pass()
        if blocked_lane_line:
            print(blocked_lane_line)
        job_limit_line = job_limit_pass(args.launch_agents_dir)
        if job_limit_line:
            print(job_limit_line)
        tailnet_line = tailnet_pass()
        if tailnet_line:
            print(tailnet_line)
        interpreter_line = interpreter_refusal_pass()
        if interpreter_line:
            print(interpreter_line)
        grant_line = interpreter_grant_pass()
        if grant_line:
            print(grant_line)
        tcc_risk_line = tcc_risk_pass()
        if tcc_risk_line:
            print(tcc_risk_line)
        scratch_line = scratch_vm_pass()
        if scratch_line:
            print(scratch_line)
        hygiene_line = host_hygiene_pass()
        if hygiene_line:
            print(hygiene_line)
        cargo_line = agent_cargo_pass()
        if cargo_line:
            print(cargo_line)
        store_line = store_stall_pass()
        if store_line:
            print(store_line)
        git_line = git_maintenance_pass()
        if git_line:
            print(git_line)
        try:
            import power_status  # noqa: PLC0415 - sibling module
            power_status.refresh_sleep_events()
        except Exception as exc:  # noqa: BLE001 - the heal pass must go on
            print(f"{_iso(utcnow())} launchd-watchdog: WARN sleep count refresh failed: {exc}")
    config = config_verdicts(args.fleet_config, args.fleet_receipt)
    config_summary = config_problem(config)
    config["warned"] = False
    if not args.status and not args.dry_run:
        path = _config_state_file()
        try:
            with open(path) as fh:
                warn_state = json.load(fh)
        except Exception:
            warn_state = {}
        if should_warn_config(config_summary, warn_state if isinstance(warn_state, dict) else {},
                              now, args.config_warn_interval_seconds):
            config["warned"] = True
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path + ".tmp", "w") as fh:
                    json.dump({"summary": config_summary, "warned_at": now}, fh)
                os.replace(path + ".tmp", path)
            except OSError:
                pass
    # Cross-host build disagreement: report only, after every heal so a slow
    # GitHub read can never delay one. Status and dry-run never run it.
    if not args.status and not args.dry_run:
        disagreement = build_disagreement_pass(args.fleet_config)
    else:
        import build_disagreement_watch as bdw
        last = bdw.load_state(bdw.default_state_path())
        disagreement = {"state": "not_run", "ran": False,
                        "last_state": last.get("last_state"),
                        "open_alarms": len(last.get("alarms") or {})}
    if args.json:
        print(json.dumps({
            "ts": _iso(now),
            "tart_vm_probe": {
                "state": (
                    "unavailable" if vm_probe.running is None
                    else "running" if vm_probe.running else "idle"
                ),
                "reason": vm_probe.reason,
                "executable": vm_probe.executable,
                "tart_home": vm_probe.tart_home,
                "inventory_mismatch": mismatch_line,
            },
            "store_health": store_health_result,
            "agents": results,
            "config": config,
            "build_disagreement": disagreement,
        }, indent=2))
    else:
        if not results:
            print(f"{_iso(now)} launchd-watchdog: no managed runner "
                  f"LaunchAgents found")
        if store_health_result.get("state") != "healthy" \
                or store_health_result.get("action") == "tcc-healed":
            last_result = store_health_result.get("last_result", {})
            cause = tcc_wedge.describe(store_health_result)
            print(f"{_iso(now)} launchd-watchdog: store-health: "
                  f"{store_health_result.get('state')}: "
                  f"{last_result.get('reason', store_health_result.get('reason', ''))} "
                  f"[{store_health_result.get('action', 'report-only')}]"
                  + (f" [{cause}]" if cause else ""))
        for r in results:
            mark = {"healthy": "✓", "attention": "!", "wedged": "✗",
                    "broken": "✗", "unknown": "?"}.get(
                r["verdict"], "?")
            act = f" [{r['action']}]" if "action" in r else ""
            print(f"{_iso(now)}   {mark} {r['label']}: {r['reason']}{act}")
        if config["warned"] or (args.status and config_summary):
            # Report only: the watchdog never acts on configuration drift.
            print(f"{_iso(now)} launchd-watchdog: WARN config: {config_summary} "
                  "(report only; see tartci fleet-macos verify-supply / profile-drift)")
        # no_tomllib is already covered by the config WARN; printing it here
        # would repeat every pass rather than every due cycle.
        if disagreement.get("ran") or (disagreement.get("state") == "unknown"
                                       and disagreement.get("code") != "no_tomllib"):
            import build_disagreement_watch as bdw
            for line in bdw.render(disagreement, now):
                print(line)
        elif args.status and disagreement.get("open_alarms"):
            print(f"{_iso(now)} build-disagreement: last={disagreement.get('last_state')} "
                  f"open_alarms={disagreement['open_alarms']} (report only)")
    # Status reports unresolved wedges. Healing reports failure only when a
    # reload failed its postcondition; successful recovery exits zero.
    if args.status and unhealthy:
        return 1
    return 1 if heal_failed else 0


if __name__ == "__main__":
    sys.exit(main())
