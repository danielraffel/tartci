#!/usr/bin/env python3
"""Keep a fleet host on the tartci code that main has, verified.

tartci fleet-macos self-update [--target REF] [--plan] [--apply] codifies the
manual procedure that brought m1, m5 and m3 up to date on 2026-09-23. It adds
no new mechanics; every step is a command that already exists:

  1. Measure skew. The installed commit is the EXECUTED cohort: the sealed
     launcher bundle's source_commit on a host whose profile has
     [launch_helper], otherwise the installed generation's manifest commit.
     Main is read from a tartci-owned checkout (never a shared, possibly
     dirty working copy). The target is the newest FIRST-PARENT main commit
     older than the soak; a PR-internal commit is never a target.
  2. Prepare from that checkout, read-only for the host: support-manifest
     write, fleet-macos validate, install dry-run, and on a sealed host the
     launcher build (signing identity EXTRACTED from the live bundle's leaf
     certificate) plus its verification. Nothing on the host changes yet.
  3. One host at a time, in queue order: read every other published host's
     pool state, self-update marker and waiting ticket over SSH. A peer that
     is draining, unreadable, updating, or waiting longer than this host
     DEFERS this host. A peer that is OFF and not updating does not: the
     capacity floor (step 4) counts it as serving nothing. A deferred host
     keeps its place (waiting.json), exits 0, and becomes loud (exit 3, a
     self_update_starved event) only past STARVED_AFTER_SECONDS. Then
     announce, settle, and re-read: of two hosts updating at once the earlier
     announcement proceeds, and only a near-tie falls back to the lower id.
  4. Capacity floor: drain passes --allow-last-serving-host ONLY when every
     last-serving label is on the explicit idle-by-design list, and the rule
     is written to the receipt. Capacity unknown refuses.
     Queue-light: a host that would take its turn drains only while at most
     QUEUE_LIGHT_MAX_JOBS queued gate jobs it serves wait fleet-wide (an
     unread queue is not light). Otherwise it steps aside, keeping its place
     privately so a peer with a lighter queue can go, until the queue is
     light or it has waited, or been behind main, QUEUE_HEAVY_MAX_DEFER_SECONDS.
  5. drain, wait (bounded) for `pool off --plan` to show no mid-job lane,
     pool off, pin the new launcher approval (backed up), install --apply
     (retried while agents unload), relay reconcile, `pool on` through the
     INSTALLED shim, then verify.
  6. Any failure after the drain restores the approval pin and runs `pool
     on` through the installed shim, so the host is left serving on the
     previous generation, and records the failure loudly.
  7. The pool is put back as the update found it (prior_pool). A host an
     operator left off (manual-changes.log names no fleet_self_update.py
     parent) is updated with the pool off and stays off through the update,
     its rollback and its recovery: no drain, no pool on, an offline verify.
     An operator drain or opt-out is not updated. The receipt's
     pool_restored says which state came back.

Every external effect goes through `System`, so the whole procedure runs
against fakes in the tests. The plan mode performs steps 1-4 read-only.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import math
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import capacity_floor  # noqa: E402 - sibling module; owns the peer liveness judgement
import deploy_class  # noqa: E402 - sibling module; capacity-class commits and their bound
import gate_job_demand  # noqa: E402 - sibling module; queued self-hosted gate jobs
import tartci_incident  # noqa: E402 - sibling module; the alert issue marker line
import tart_pin  # noqa: E402 - sibling module; the pinned Tart and its drained upgrade
import urgent_deploy  # noqa: E402 - sibling module; reviewed entries that skip the heavy-queue wait
import secret_files  # noqa: E402 - reads keychain.env without leaking a value
from python_child import child_python  # noqa: E402 - the interpreter children start with
import fleet_source  # noqa: E402 - resolves the optional private fleet source
import fleet_source_sync  # noqa: E402 - exports the private fleet source per commit
import heartbeat_phases  # noqa: E402 - shared Linux heartbeat vocabulary
from git_object_id import is_full_object_id  # noqa: E402

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - the launchd python is 3.9
    tomllib = None  # type: ignore[assignment]

SCHEMA = "tartci.self-update/v1"
# How often the launchd watchdog re-measures skew (tartci_launchd_watchdog.py
# refresh_skew); a cached skew older than state_age.STALE_FACTOR of these reads STALE.
SKEW_REFRESH_S = 1800
DEFAULT_REPOSITORY = "Generous-Corp/tartci"
LEGACY_REPOSITORY = "danielraffel/tartci"
ACCEPTED_REPOSITORIES = frozenset({DEFAULT_REPOSITORY, LEGACY_REPOSITORY})
REPO_URL = f"https://github.com/{DEFAULT_REPOSITORY}.git"
DEFAULT_SOAK_SECONDS = 1800
DEFAULT_RATE_HOURS = 6
DEFAULT_STALE_HOURS = 24
DEFAULT_WAIT_SECONDS = 90 * 60
# While the drain waits on the same lanes, a receipt step at least this often.
WAIT_IDLE_NOTE_SECONDS = 5 * 60
# An unrecognised heartbeat must never hold an update indefinitely. This is a
# separate bound from the normal mid-job wait because the phase may be idle.
DEFAULT_WAIT_IDLE_UNKNOWN_PHASE_SECONDS = 20 * 60
DEFAULT_POLL_SECONDS = 45
# Queue-light: a host drains for an update only while at most this many queued
# self-hosted gate jobs it serves are waiting fleet-wide (gate-queue.json, the
# same read the starvation bound uses). A drain while the queue is heavy idles
# this host's gate slots exactly when they are wanted: m3 drained ten times
# for self-updates from 2026-11-10 and once sat idle 25 minutes with a backlog.
# One job is light: an ephemeral runner leaves the job it is booting for
# queued for a minute or two, and another host can take a single job.
QUEUE_LIGHT_MAX_JOBS = 1
# A host deferred for a heavy queue this long (its place in the update queue,
# `since`) takes its turn anyway, so a fleet that is never idle cannot keep a
# host on old code forever. It is below the starvation bounds, so a heavy queue
# alone never opens a starvation issue.
QUEUE_HEAVY_MAX_DEFER_SECONDS = 3 * 3600
INSTALL_ATTEMPTS = 4
# `shipyard writer-domain-exec` exits this, naming WRITER_DOMAIN_OVERLAP, when a
# Shipyard Sandbox E2E audit holds the writer domain past its acquire timeout.
WRITER_DOMAIN_OVERLAP_EXIT = 75
WRITER_DOMAIN_OVERLAP = "sandbox_writer_domain_overlap"
INSTALL_RETRY_SECONDS = 30
# Readiness problems that only mean a supervisor loaded by `pool on` has not yet
# written its first heartbeat; verification re-reads them for a bounded window.
SETTLING_PROBLEM_CODES = frozenset({"heartbeat_missing", "supervisor_not_running",
                                    "supervisor_pid_missing",
                                    # The previous generation's supervisor is
                                    # finishing its job before it hands the lane
                                    # over (runner.sh tartci_lane_claim).
                                    "orphaned_supervisor", "supervisor_handoff_pending"})
# Readiness problems about the host itself, not the generation: an install
# neither causes nor fixes them, so verifying a new generation must not fail
# on them. m5 (AC sleep 1) rolled back every update once its idle sleep
# became a readiness problem, twice on 2026-10-02.
HOST_CONDITION_CODES = frozenset({"host_idle_sleep_enabled", "power_unverified",
                                  "disk_pressure"})
VERIFY_SETTLE_SECONDS = 180
VERIFY_SETTLE_POLL_SECONDS = 10
# How long verify waits for every installed lane to write a start-up event.
LANE_START_WAIT_SECONDS = 120
LANE_START_POLL_SECONDS = 5
# During a launchd timer stall (stall_since) launchd starts nothing on its own,
# so after `pool on` the update itself demand-spawns every lane and waits this
# long for each to run, re-kicking one that is not running on every poll (a lane
# that exits 75 right after starting pends like any other non-demand spawn).
LANE_SPAWN_TIMEOUT_SECONDS = 120
LANE_SPAWN_POLL_SECONDS = 5
# ...and for the interval guard, which runs inside the lane supervisors, to
# write a pass again. A SIGKILLed supervisor's orphaned guard keeps the owner
# lock until it next wakes (one 60 s cadence), and a pass can take 40 s, so
# this is two cadences plus a pass, with margin.
GUARD_BACK_TIMEOUT_SECONDS = 180
GUARD_BACK_POLL_SECONDS = 10
# `pool off` and `pool on` name each lane they stop or start on a line of its
# own, indented (cmd_pool in ./tartci). Result.text is stripped, so the first
# line's indent is gone: the indent is optional.
_BOOTED_OUT = re.compile(r"^[ \t]*booted out (\S+)[ \t]*$", re.MULTILINE)
_ENABLED = re.compile(r"^[ \t]*enabled (\S+)[ \t]*$", re.MULTILINE)
ACTIVE_MARKER_TTL = 3 * 3600
# After writing its marker a host waits this long, then re-reads every peer.
# It must exceed ANNOUNCE_TIE_SECONDS plus an SSH read, so that of two hosts
# that announce close together each one sees the other's marker.
ANNOUNCE_SETTLE_SECONDS = 30
# Two markers written within this many seconds of each other are simultaneous
# and the lower host id proceeds; otherwise the EARLIER announcement proceeds.
ANNOUNCE_TIE_SECONDS = 10
# A waiting ticket not refreshed within this long belongs to a host that has
# stopped trying (halted, off the network, profile removed) and is ignored.
WAITING_TICKET_TTL = 2 * 3600
# Deferred without a turn this long is starvation: loud, and exit 3. Without
# queued gate demand for this host the bound is STARVED_FALLBACK_SECONDS; with
# it, STARVED_AFTER_SECONDS (set below), one hour past the dark-peer exclusion.
STARVED_FALLBACK_SECONDS = 6 * 3600
# The self-update agent's launchd StartInterval: one survey of every peer per
# attempt (launchd/com.danielraffel.tartci.self-update.plist.template).
SELF_UPDATE_INTERVAL_SECONDS = 1800
# A peer whose pool status has been unreadable this long stops holding the
# update turn (it still serves nothing for the capacity floor). A peer that is
# READ holding an update marker this old already counts as not updating, so a
# dark peer, even one still mid-install, gets no more trust than a seen one
# with a stale marker. The bound also outlasts the longest a peer can
# legitimately be mid-update. Unreadable means unreachable; a readable peer
# that is draining, off or updating never accrues dark time.
PEER_UNREACHABLE_EXCLUDE_SECONDS = ACTIVE_MARKER_TTL
# ...and at least this many consecutive unreadable reads inside that time, so
# two reads either side of a long sleep cannot meet it alone.
PEER_UNREACHABLE_MIN_READS = 4
# A peer corroborates "X is dark" only from its own read of X this recent,
# measured on its own clock.
PEER_UNREACHABLE_FRESH_SECONDS = 3600
PEER_UNREADABLE_NAME = "peer-unreadable.json"
# Peers an operator declared out of the fleet (a laptop that is travelling),
# kept on each host that surveys them: {"<host_id>": {"reason": "...",
# "since": "<ISO>"}}. A declared peer that cannot be read is left to the
# capacity floor like an off peer, instead of blocking every other host's
# turn: m5 travelling on 2026-11-28 held m3 and m5studio for hours, because
# the dark-peer exclusion needs every readable peer's fresh read of it and m1,
# already current, had stopped surveying. A declared peer that CAN be read is
# read normally, so a stale declaration never hides a peer that is back.
PEER_AWAY_NAME = "peers-away.json"
FLEET_REFUSALS_NAME = "fleet-refusals.json"
LANE_CLASS_CANARIES_NAME = "lane-class-canaries.json"
ANCHOR_HOSTS = frozenset({"studio", "m5studio"})
# With gate demand queued, starvation is one hour past the point a dark peer
# stops holding the turn: a single dark host must not make every other host
# raise an issue two hours before the queue heals itself.
STARVED_AFTER_SECONDS = PEER_UNREACHABLE_EXCLUDE_SECONDS + 3600
# A peer DRAINING with no live update marker, whose pool state has not changed
# for this long, stops holding the update turn and is left to the capacity
# floor, like an off peer. A self-update holds a live marker for its whole
# drain, and a drain waits only for running jobs, so a markerless drain this
# old is an operator drain or an update that died after draining. The bound is
# the marker's own TTL: a dead update's marker stops counting at the same age.
PEER_DRAIN_STALE_SECONDS = ACTIVE_MARKER_TTL
# A draining peer with NO update marker at all is an operator drain once its
# pool state has been unchanged this long (see read_peer).
PEER_DRAIN_GRACE_SECONDS = 15 * 60
MAX_CONSECUTIVE_FAILURES = 3
DEFAULT_PAUSE_SECONDS = 6 * 3600
MAX_PAUSE_SECONDS = 24 * 3600
REFUSAL_RECEIPT_TTL = 7 * 86400
CHECK_CANDIDATES = 5
SIGNING_PROBE_TIMEOUT = 60
TARTCI_REPO = DEFAULT_REPOSITORY
# A peer with no `ssh` in its profile is reached through this alias.
SSH_ALIAS_CONVENTION = "tartci-{host_id}"


def peer_ssh(target: object) -> list[str] | None:
    """The ssh argv up to and including `target`, or None when `target` is not
    a safe SSH destination. A published host row's `ssh` is not bound by
    profiles_sha256, so a value like "-oProxyCommand=..." would otherwise be
    read by ssh as an option; "--" ends option parsing as well. A refused
    destination is treated by every caller as an unreadable peer: fail closed.
    """
    destination = fleet_source.ssh_destination(target)
    if destination is None:
        return None
    return ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", destination]


def refused_destination(host_id: str, target: object) -> str:
    return f"peer {host_id} ssh destination {target!r} refused (not a safe SSH destination)"
TERMINAL_STATUSES = ("succeeded", "failed", "rolled_back")
KEEP_BUILDS = 3
KEEP_SNAPSHOTS = 5
INSTALL_TIMEOUT = 1800
INSTALL_TERM_GRACE = 120  # the installer's restore trap after a TIMEOUT TERM
# launchd SIGKILLs the agent ExitTimeOut (120 s) after SIGTERM. A deferred
# SIGTERM therefore waits for the installer at most this long, then TERMs the
# installer group and leaves TERM_WAIT for its trap, which keeps recovery (re-pin,
# pool on, receipt) inside the window. Anything still running then is recorded
# in installer.json and refused by the next run until it has exited.
SIGTERM_DEFER_CAP = 80
SIGTERM_TERM_WAIT = 10
EXIT_TIMED_OUT = 124
# Lanes whose only work is occasional by design: a host that is their last
# server may still be taken down for an update, because an idle release lane
# queues nothing while it is gone. Anything else that is last-serving refuses.
DEFAULT_IDLE_BY_DESIGN = ("pulp-release-tagged", "pulp-release-pr-gate")

# Exit codes.
EXIT_OK = 0            # updated, already current, or plan says it would proceed
EXIT_NOTHING = 0
EXIT_REFUSED = 3       # a precondition refused; the host was not touched
# A peer was busy or had waited longer, so this host deferred its turn. That is
# the protocol working, so it exits 0 and launchd's last exit stays clean;
# waiting.json and `pool status` carry it, and it becomes EXIT_REFUSED plus a
# self_update_starved event once it has lasted STARVED_AFTER_SECONDS (4 h) with
# queued gate demand, or STARVED_FALLBACK_SECONDS (6 h) without it.
EXIT_DEFERRED = 0
# tartci pool off exits these when a precondition refuses before it stops
# anything: 11 the capacity floor (including an unreadable census), 12 a lane
# that could not be proven idle, 13 lanes launchd still held after the unload
# wait (m5studio, 2026-10-01: "launchd still holds ... forge-gate after 40s").
# In every case nothing was installed and the recovery puts the pool back on.
POOL_OFF_REFUSALS = (11, 12, 13)
POOL_OFF_CAPACITY = 11
# `pool off` reads the capacity floor again when it runs. Runners of an
# ephemeral fleet exist only while they hold a job, so a floor that read "served
# elsewhere" when the drain began can read "last server" after a long wait
# (m3, 2026-12-12 and 12-13: three drains, 79 min, refused at exit 11 after the
# floor had passed). Re-read it this many times before refusing.
FLOOR_REREAD_LIMIT = 2
EXIT_FAILED = 4        # a mutation ran and failed; see the receipt for what was restored
EXIT_UNKNOWN = 5       # skew or installed state could not be determined


class ConfigError(ValueError):
    """self-update.toml cannot be used as written."""


class TartBroken(Exception):
    """A Tart upgrade failed and its rollback did not bring the previous Tart
    back: the host must stay OFF, not serve on a Tart that may not run."""


class LauncherConsent(Exception):
    """A new sealed launcher is installed but its volume probe fails."""


class Refused(Exception):
    """A precondition failed before anything on the host changed."""


class HostFault(Refused):
    """A local host/build fault that must release a stale queue ticket."""


class Deferred(Refused):
    """Refused only because another host holds, or has waited longer for, a turn.
    `aside` is set when this host could not read a peer: it cannot take a turn,
    so its place is kept privately (waiting-aside.json) instead of published,
    and the starvation bound still runs on it."""

    def __init__(self, message: str, *, aside: bool = False) -> None:
        super().__init__(message)
        self.aside = aside


class SteppedAside(Refused):
    """The capacity floor refused, or the gate queue this host serves is
    heavy, so this host could not take a turn if it had one. Its place is kept privately and no ticket is published: peers
    must not yield to a host that cannot go. `quiet` is set when a peer was
    also out of service, the usual cause of a floor refusal that clears by
    itself once that peer is back."""

    def __init__(self, message: str, *, quiet: bool = False) -> None:
        super().__init__(message)
        self.quiet = quiet


class WriterDomainBusy(Refused):
    """A Shipyard Sandbox E2E audit holds the writer domain this install writes."""


class Failed(Exception):
    """A step failed after the host was taken out of service."""


class NotManaged(Refused):
    """This host has no installed fleet generation, so it has no skew to measure."""


class Terminated(BaseException):
    """SIGTERM (launchd stopping the agent) while the host is out of service."""


def _raise_terminated(signum, frame):  # noqa: ARG001
    raise Terminated(f"signal {signum}")


@dataclasses.dataclass
class Result:
    rc: int
    out: str = ""
    err: str = ""
    state: str | None = None

    @property
    def text(self) -> str:
        return (self.err or self.out).strip()


# The pre-drain store check (store_volume_slow): one small create/write/remove
# in tart_home, run by a child (System.store_write) and abandoned after this.
STORE_WRITE_TIMEOUT_SECONDS = 10.0
STORE_WRITE_CHILD = """
import json, os, sys, tempfile, time
started = time.monotonic()
try:
    fd, name = tempfile.mkstemp(prefix=".tartci-probe-control.", dir=sys.argv[1])
    try:
        os.write(fd, b"tartci probe control\\n")
    finally:
        os.close(fd)
        os.unlink(name)
    print(json.dumps({"ms": (time.monotonic() - started) * 1000}))
except OSError as error:
    print(json.dumps({"error": f"{type(error).__name__}: {error}"}))
"""


class System:
    """Every side effect. Tests replace it."""

    def run(self, argv: list[str], *, cwd: str | None = None,
            env: dict[str, str] | None = None, timeout: float = 900) -> Result:
        merged = {**os.environ, **(env or {})}
        if argv and argv[0] == "python3":
            # Helpers need tomllib (3.11+). This process was started by
            # tartci_toml_python, so its interpreter qualifies; a bare python3
            # on PATH is /usr/bin/python3 (3.9) under ssh and launchd. Under
            # launcher v2 that interpreter is the lane's shim (python_child).
            argv = [child_python(), *argv[1:]]
        try:
            proc = subprocess.run(argv, cwd=cwd, env=merged, capture_output=True,
                                  text=True, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return Result(127, "", f"{type(exc).__name__}: {exc}")
        return Result(proc.returncode, proc.stdout, proc.stderr)

    def store_write(self, directory: str, timeout: float = STORE_WRITE_TIMEOUT_SECONDS) -> dict:
        """Time one small create/write/remove in the Tart store, made by a
        child in its own session: {"ms"}, {"timed_out"} or {"error"}.

        Never from this process: a write into a wedged volume blocks in an
        uninterruptible wait, and a process with such a thread cannot exit, so
        self-update would never end. On a timeout the child's group is killed
        and abandoned (storage_health.run_probe_bounded does the same).
        """
        import storage_health  # noqa: PLC0415 - sibling module; owns the bounded reaping
        try:
            # -I: the child imports nothing from the environment, the user
            # site or the current directory.
            child = subprocess.Popen([child_python(), "-I", "-c", STORE_WRITE_CHILD, directory],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, start_new_session=True)
        except (OSError, RuntimeError) as exc:
            # No interpreter (child_python raises RuntimeError) or no process:
            # nothing was written, and the caller refuses on an error.
            return {"error": f"store write child could not start: {exc}"}
        try:
            out, _ = child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            storage_health.reap_after_kill(child)
            if child.stdout is not None:
                child.stdout.close()
            return {"timed_out": True, "timeout": timeout}
        try:
            value = json.loads(out)
        except ValueError:
            return {"error": f"store write child exited {child.returncode} with no result"}
        return value if isinstance(value, dict) else {"error": "store write child: bad result"}

    def store_health(self, directory: str) -> tuple[str, str, str]:
        """(status, reason, checked_at) the storage-health gate last recorded
        for the Tart store: "healthy", "degraded", "quarantined" or "unknown".
        Reads only its state files under the home folder, never the volume."""
        import storage_health  # noqa: PLC0415 - sibling module; owns the state format
        target = Path(directory)
        state_path = storage_health.default_state(target)
        if not storage_health.state_path_is_safe(state_path, target, resolve_target=False):
            return "unknown", f"its state path {state_path} is unsafe", ""
        if Path(str(state_path) + ".quarantine").exists():
            return "quarantined", "a quarantine marker is present", ""
        try:
            state = storage_health.load_state(state_path, target)
        except Exception as exc:  # noqa: BLE001 - any unreadable state is "unknown"
            return "unknown", f"its state is unreadable ({exc})", ""
        if not state:
            return "unknown", f"no storage-health record at {state_path}", ""
        if state.get("state_unreadable"):
            return "unknown", "its state is unreadable", ""
        return storage_health.host_verdict(state)

    def process_start(self, pid: int) -> str | None:
        """The process's start time (identity across pid reuse), or None if gone."""
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        except PermissionError:
            pass
        result = self.run(["ps", "-o", "lstart=", "-p", str(pid)], timeout=10)
        return result.out.strip() or None if result.rc == 0 else None

    def process_parent(self, pid: int) -> int | None:
        """The live process parent, or None when it cannot be read."""
        result = self.run(["ps", "-o", "ppid=", "-p", str(pid)], timeout=10)
        try:
            return int(result.out.strip()) if result.rc == 0 else None
        except ValueError:
            return None

    def group_alive(self, pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def run_critical(self, argv: list[str], *, cwd: str | None = None,
                     env: dict[str, str] | None = None,
                     timeout: float = INSTALL_TIMEOUT,
                     record: Path | None = None) -> Result:
        """Run a command that must not be killed half way (the installer).

        It gets its own process group, so a signal to this process does not
        reach it. Its pgid and start time go to `record` while it runs, so a
        later run can see an installer that outlived us. A SIGTERM to this
        process is deferred for at most SIGTERM_DEFER_CAP seconds (below
        launchd's ExitTimeOut); then the group is sent TERM, given
        SIGTERM_TERM_WAIT for its restore trap, and Terminated is raised so
        recovery still runs before launchd's SIGKILL. A plain timeout sends
        TERM and waits INSTALL_TERM_GRACE before KILL.
        """
        import signal
        pending: list[float] = []
        previous = signal.signal(signal.SIGTERM, lambda signum, frame: pending.append(time.monotonic()))
        still_running = False
        try:
            with tempfile.TemporaryFile("w+") as out, tempfile.TemporaryFile("w+") as err:
                try:
                    proc = subprocess.Popen(argv, cwd=cwd, env={**os.environ, **(env or {})},
                                            stdout=out, stderr=err, text=True,
                                            start_new_session=True)
                except OSError as exc:
                    return Result(127, "", f"{type(exc).__name__}: {exc}")
                if record is not None:
                    _write_json(record, {"pgid": proc.pid, "start": self.process_start(proc.pid),
                                         "argv": list(argv), "owner_pid": os.getpid()})
                deadline = time.monotonic() + timeout
                timed_out = False
                while True:
                    try:
                        rc = proc.wait(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    now = time.monotonic()
                    if pending and now - pending[0] >= SIGTERM_DEFER_CAP:
                        _signal_group(proc.pid, signal.SIGTERM)
                        try:
                            proc.wait(timeout=SIGTERM_TERM_WAIT)
                        except subprocess.TimeoutExpired:
                            still_running = True
                        raise Terminated(f"SIGTERM; the installer did not finish within "
                                         f"{SIGTERM_DEFER_CAP}s and was sent TERM"
                                         + (f"; it is STILL RUNNING as pgid {proc.pid}"
                                            if still_running else ""))
                    if now >= deadline:
                        timed_out = True
                        _signal_group(proc.pid, signal.SIGTERM)
                        try:
                            proc.wait(timeout=INSTALL_TERM_GRACE)
                        except subprocess.TimeoutExpired:
                            _signal_group(proc.pid, signal.SIGKILL)
                            proc.wait()
                        rc = EXIT_TIMED_OUT
                        break
                out.seek(0)
                err.seek(0)
                result = Result(rc, out.read(), err.read())
                if timed_out:
                    result.err = (f"timed out after {timeout}s; the installer was sent TERM and "
                                  f"its restore trap given {INSTALL_TERM_GRACE}s\n" + result.err)
                return result
        finally:
            signal.signal(signal.SIGTERM, previous)
            if record is not None and not still_running:
                record.unlink(missing_ok=True)
            if pending and not still_running:
                # Deferred SIGTERM that arrived while the installer finished
                # within the cap: raise it now that the installer is done.
                import sys as _sys
                if _sys.exc_info()[0] is None:
                    raise Terminated("SIGTERM (deferred until the installer exited)")

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def now(self) -> float:
        return time.time()


@dataclasses.dataclass
class Config:
    home: Path
    soak_seconds: int = DEFAULT_SOAK_SECONDS
    rate_hours: float = DEFAULT_RATE_HOURS
    stale_hours: float = DEFAULT_STALE_HOURS
    wait_seconds: int = DEFAULT_WAIT_SECONDS
    wait_idle_unknown_phase_seconds: int = DEFAULT_WAIT_IDLE_UNKNOWN_PHASE_SECONDS
    poll_seconds: int = DEFAULT_POLL_SECONDS
    queue_light_max_jobs: int = QUEUE_LIGHT_MAX_JOBS
    queue_heavy_max_defer_seconds: int = QUEUE_HEAVY_MAX_DEFER_SECONDS
    idle_by_design: tuple[str, ...] = DEFAULT_IDLE_BY_DESIGN
    peers: dict[str, str] = dataclasses.field(default_factory=dict)
    fleet_source_repository: str | None = None
    fleet_source_canary: str | None = None
    # [tart]: upgrade to fleet/tart.toml's pin in the drained window. Off
    # unless set; the canary goes first, others after its soak.
    tart_upgrade: bool = False
    tart_canary: str | None = None
    tart_soak_seconds: int = tart_pin.DEFAULT_SOAK_SECONDS
    # [launcher] auto_apply: acknowledge a launcher change by itself when the
    # target is on main and keeps the installed Team ID. false is the owner's
    # override: every launcher change waits for launcher-change-ack again.
    launcher_auto_apply: bool = True

    @property
    def checkout(self) -> Path:
        return self.home / ".local" / "share" / "tartci" / "update-checkout"

    @property
    def fleet_source_store(self) -> Path:
        return self.home / ".local" / "share" / "tartci" / "fleet-sources"

    @property
    def state_dir(self) -> Path:
        return state_dir_for(self.home)

    @property
    def shim(self) -> Path:
        return self.home / ".local" / "bin" / "tartci"

    @property
    def installed_profile(self) -> Path:
        return self.home / ".config" / "tartci" / "macos-fleet-profile.toml"

    @property
    def install_receipt(self) -> Path:
        return self.home / ".config" / "tartci" / "macos-fleet-install.json"

    @property
    def network_profile(self) -> Path:
        return self.home / ".config" / "tartci" / "network-profile.toml"

    @property
    def settings(self) -> Path:
        return self.home / ".config" / "tartci" / "self-update.toml"


def state_dir_for(home: Path) -> Path:
    root = os.environ.get("TARTCI_HOME") or str(home / ".tartci")
    return Path(root) / "state" / "self-update"


def skew_stale_note(skew: dict | None, now: float | None = None) -> str | None:
    """STALE when the cached skew is older than the watchdog refreshes it."""
    if not skew:
        return None
    import state_age
    return state_age.stale_note(skew.get("measured_at"), SKEW_REFRESH_S,
                                "launchd watchdog (tartci launchd heal)", now)


def peer_reachability(home: Path | None = None) -> dict:
    """This host's record of unreachable peers, for status surfaces. Never raises.

    {"state": "ok" | "dark" | "unreadable", "peers": {peer: streak}}. A host
    that has never surveyed (or last found every peer readable) has no record.
    """
    path = state_dir_for(home or Path.home()) / PEER_UNREADABLE_NAME
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return {"state": "ok", "peers": {}}
    except (OSError, json.JSONDecodeError) as exc:
        return {"state": "unreadable", "error": str(exc)[:200], "peers": {}}
    if not isinstance(value, dict):
        return {"state": "unreadable", "error": "not an object", "peers": {}}
    peers = {peer: row for peer, row in value.items() if isinstance(row, dict)}
    return {"state": "dark" if peers else "ok", "peers": peers}


def guard_dir(state_dir: Path) -> Path:
    """The launchd interval guard's state directory for this self-update."""
    override = os.environ.get("TARTCI_INTERVAL_GUARD_DIR")
    return Path(override) if override else state_dir.parent / "launchd-interval-guard"


def guard_receipt(state_dir: Path) -> tuple[float | None, int | None]:
    """Last guard pass and the supervisor pid that wrote it, if readable."""
    value = _read_json(guard_dir(state_dir) / "status.json") or {}
    ts = value.get("ts")
    owner = value.get("owner_pid")
    return (float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None,
            owner if isinstance(owner, int) and not isinstance(owner, bool) and owner > 0 else None)


def fresh_guard_owner(state_dir: Path, now: float) -> int | None:
    """Return the receipt owner only when the guard receipt is fresh."""
    try:
        import launchd_interval_guard as guard  # noqa: PLC0415 - sibling module
        status = guard.status(guard_dir(state_dir), now=now)
    except Exception:  # noqa: BLE001 - stale/unreadable guard is unknown
        return None
    owner = status.get("owner_pid") if status.get("state") in ("ok", "stalled") else None
    return owner if isinstance(owner, int) and owner > 0 else None


def installed_lane_labels(cfg: Config) -> set[str]:
    """Labels the installed fleet receipt says this generation serves."""
    value = _read_json(cfg.install_receipt)
    if not isinstance(value, dict):
        return set()
    labels: set[str] = set()
    rows = value.get("plists")
    if isinstance(rows, dict):
        labels.update(name.removesuffix(".plist") for name in rows if isinstance(name, str))
    return labels


def recovery_guard_owner(cfg: Config, sys_: System, value: dict) -> int | None:
    """Preserve an explicit absent guard; infer only for old receipts."""
    if "guard_owner_before" in value:
        owner = value.get("guard_owner_before")
        if not isinstance(owner, int) or owner <= 0:
            return None
        # A persisted owner is only meaningful while the current receipt is
        # fresh. A stale receipt may mean the guard is disabled or absent.
        return owner if fresh_guard_owner(cfg.state_dir, sys_.now()) is not None else None
    return fresh_guard_owner(cfg.state_dir, sys_.now())


def stall_since(state_dir: Path, now: float | None = None) -> str | None:
    """The start of the launchd timer-stall episode the interval guard has
    open, None when a fresh receipt says there is none, or "unknown" when the
    receipt is missing, stale or unreadable.

    During a stall launchd starts no job on its own; only a demand spawn
    (`launchctl kickstart`) works. An update run in one demand-spawns and
    verifies every lane it brings back (Run._demand_spawn) instead of leaving
    any start to launchd. Read while the supervisors still run: after pool off
    no guard writes, and the receipt goes stale."""
    try:
        import launchd_interval_guard as guard  # noqa: PLC0415 - sibling module
        value = guard.status(guard_dir(state_dir), now=now)
    except Exception:  # noqa: BLE001 - an unreadable guard needs demand spawns
        return "unknown"
    if value.get("state") not in ("ok", "stalled"):
        return "unknown"
    if value.get("state") != "stalled":
        return None
    started = (value.get("episode") or {}).get("started_ts")
    return _iso(float(started)) if isinstance(started, (int, float)) else "an unknown time"


def summary(home: Path | None = None) -> dict:
    """Cached skew + last attempt for status surfaces. Never fetches or raises."""
    state = state_dir_for(home or Path.home())
    skew = _read_json(state / "skew.json")
    last = _read_json(state / "last.json")
    problem = None
    if skew is None:
        problem = None  # never measured: reported, but not a warning by itself
    elif skew.get("state") in ("unknown", "diverged"):
        problem = f"skew {skew.get('state')}: {skew.get('reason')}"
    elif skew.get("stale"):
        problem = f"{skew.get('behind')} commits behind main since {skew.get('oldest_undeployed')}"
    if last and last.get("host_off"):
        off = f"self-update LEFT THIS HOST {str(last.get('pool_state') or 'off').upper()}"
        problem = f"{problem}; {off}" if problem else off
    if last and last.get("status") in ("failed", "rolled_back"):
        failed = (f"last self-update {last['status'].upper().replace('_', ' ')} for "
                  f"{str(last.get('target'))[:12]}: {last.get('error')}")
        problem = f"{problem}; {failed}" if problem else failed
    signing = signing_blocked(state)
    if signing:
        problem = f"{problem}; {signing}" if problem else signing
    waiting = waiting_line(state)
    if waiting and "STARVED" in waiting:
        problem = f"{problem}; {waiting}" if problem else waiting
    halted = halt_reason(state)
    if halted:
        problem = f"{problem}; {halted}" if problem else halted
    aged = skew_stale_note(skew)
    if aged:
        problem = f"{problem}; skew {aged}" if problem else f"skew {aged}"
    for extra in (deferred_alarm_line(state), recurring_refusal_line(state)):
        if extra:
            problem = f"{problem}; {extra}" if problem else extra
    return {"skew": skew, "last": last, "lines": status_lines(state), "problem": problem,
            "self_update_deferred_hours": deferred_hours(skew),
            "recurring_refusal": recurring_refusal(state)}


def load_config(home: Path, settings: Path | None = None) -> Config:
    """Defaults, overridden by ~/.config/tartci/self-update.toml when present.

    [peers] maps each other published host_id to an SSH target; one-at-a-time
    needs to read every peer, so an unmapped peer refuses rather than guessing.
    """
    cfg = Config(home=home)
    path = settings or cfg.settings
    if path.is_file() and tomllib is not None:
        data = tomllib.loads(path.read_text())
        cfg.peers = {str(k): str(v) for k, v in (data.get("peers") or {}).items()}
        for key in ("soak_seconds", "wait_seconds", "wait_idle_unknown_phase_seconds", "poll_seconds", "queue_light_max_jobs",
                    "queue_heavy_max_defer_seconds"):
            if isinstance(data.get(key), int) and not isinstance(data.get(key), bool):
                setattr(cfg, key, data[key])
        for key in ("rate_hours", "stale_hours"):
            if isinstance(data.get(key), (int, float)):
                setattr(cfg, key, float(data[key]))
        if isinstance(data.get("idle_by_design_labels"), list):
            cfg.idle_by_design = tuple(str(v) for v in data["idle_by_design_labels"])
        section = data.get("fleet_source")
        if section is not None:
            if not isinstance(section, dict):
                raise ConfigError(f"{path}: [fleet_source] must be a table, not {section!r}")
            for key, value in section.items():
                if key not in ("repository", "canary") or not isinstance(value, str) or not value.strip():
                    raise ConfigError(f"{path}: [fleet_source] {key} must be a non-empty string "
                                      "(keys: repository, canary)")
            cfg.fleet_source_repository = section.get("repository", "").strip() or None
            cfg.fleet_source_canary = section.get("canary", "").strip() or None
        tart = data.get("tart")
        if tart is not None:
            if not isinstance(tart, dict):
                raise ConfigError(f"{path}: [tart] must be a table, not {tart!r}")
            for key, value in tart.items():
                ok = ((key == "upgrade" and isinstance(value, bool))
                      or (key == "canary" and isinstance(value, str) and value.strip())
                      or (key == "soak_seconds" and isinstance(value, int)
                          and not isinstance(value, bool) and value >= 0))
                if not ok:
                    raise ConfigError(f"{path}: [tart] {key} = {value!r} is not valid (keys: "
                                      "upgrade = true|false, canary = \"<host id>\", "
                                      "soak_seconds = <int>)")
            cfg.tart_upgrade = tart.get("upgrade", False)
            cfg.tart_canary = str(tart.get("canary", "")).strip() or None
            cfg.tart_soak_seconds = tart.get("soak_seconds", tart_pin.DEFAULT_SOAK_SECONDS)
        launcher = data.get("launcher")
        if launcher is not None:
            if not isinstance(launcher, dict) or any(
                    key != "auto_apply" or not isinstance(value, bool)
                    for key, value in launcher.items()):
                raise ConfigError(f"{path}: [launcher] {launcher!r} is not valid (keys: "
                                  "auto_apply = true|false)")
            cfg.launcher_auto_apply = launcher.get("auto_apply", True)
    return cfg


def _toml(path: Path) -> dict:
    if tomllib is None:
        raise Refused("Python 3.11+ with tomllib is required")
    return tomllib.loads(path.read_text())


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pause_seconds(text: str) -> int:
    match = re.fullmatch(r"([0-9]+)([smhd])", text.strip().lower())
    if not match:
        raise ValueError("duration must be an integer followed by s, m, h, or d")
    amount, unit = int(match.group(1)), match.group(2)
    seconds = amount * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    if seconds <= 0 or seconds > MAX_PAUSE_SECONDS:
        raise ValueError("duration must be greater than zero and at most 24h")
    return seconds


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    with os.fdopen(fd, "w") as handle:
        json.dump(value, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


# ── installed state and skew ───────────────────────────────────────────────

def launch_helper(cfg: Config) -> dict | None:
    try:
        helper = _toml(cfg.installed_profile).get("launch_helper")
    except (OSError, ValueError) as exc:
        raise Refused(f"installed profile unreadable: {exc}") from exc
    return helper if isinstance(helper, dict) else None


def launcher_pointer_path(cfg: Config) -> Path:
    return cfg.home / ".config" / "tartci" / "launcher-generation.json"


def _helper_app(cfg: Config) -> Path | None:
    helper = launch_helper(cfg)
    return Path(helper["path"]) if helper is not None and helper.get("path") else None


def installed_layout(cfg: Config) -> str | None:
    """The launcher layout this host runs: "v1", "v2", or None. The receipt
    decides; without a launch helper record, v2 evidence on disk does."""
    import launcher_layout  # noqa: PLC0415 - sibling module; owns the layout rules
    return launcher_layout.installed(_read_json(cfg.install_receipt), cfg.home, _helper_app(cfg))


def installed_commit(cfg: Config) -> tuple[str, str]:
    """(commit, source) of the cohort this host EXECUTES. Raises Refused.

    NotManaged when there is no installed fleet profile, or (unsealed) no
    install receipt: such a host has nothing self-update could measure, which
    is not the same as a managed host whose installed commit is unreadable.
    """
    if not cfg.installed_profile.is_file():
        raise NotManaged(f"no installed fleet profile at {cfg.installed_profile}")
    helper = launch_helper(cfg)
    if helper is None and not cfg.install_receipt.is_file():
        raise NotManaged(f"no install receipt at {cfg.install_receipt}")
    if helper is not None and installed_layout(cfg) == "v2":
        # A v2 app holds no commit: lanes run the generation its pointer names.
        pointer = launcher_pointer_path(cfg)
        generation = (_read_json(pointer) or {}).get("generation")
        commit = None
        if isinstance(generation, str) and generation:
            manifest = Path(generation) / ".tartci-support-manifest.json"
            commit = (_read_json(manifest) or {}).get("source_commit")
        source = f"launcher v2 pointer {pointer}"
    elif helper is not None:
        path = Path(helper["path"]) / "Contents" / "Resources" / "bundle.json"
        value = _read_json(path)
        commit = (value or {}).get("source_commit")
        source = f"sealed launcher {path}"
    else:
        value = _read_json(cfg.install_receipt)
        support = (value or {}).get("support")
        commit = support.get("source_commit") if isinstance(support, dict) else None
        source = f"installed generation {cfg.install_receipt}"
    if not isinstance(commit, str) or not is_full_object_id(commit):
        raise Refused(f"installed commit unknown (no source_commit in {source})")
    return commit, source


def refresh_checkout(cfg: Config, sys_: System) -> None:
    """Fetch main into the tartci-owned checkout, creating it atomically.

    The clone lands in a temporary sibling and is renamed into place only
    when complete, so a timeout or kill can never leave a half checkout that
    later runs look at.
    """
    path = cfg.checkout
    if not (path / ".git").exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".update-checkout.", dir=path.parent))
        repository = configured_repository(cfg, sys_)
        result = sys_.run(["git", "clone", "--quiet", "--no-checkout",
                           repository_url(repository), str(staging / "clone")])
        if result.rc != 0 or not (staging / "clone" / ".git").exists():
            shutil.rmtree(staging, ignore_errors=True)
            raise Refused(f"cannot create the update checkout: {result.text}")
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)  # a leftover without .git
        os.rename(staging / "clone", path)
        shutil.rmtree(staging, ignore_errors=True)
    origin = sys_.run(["git", "-C", str(path), "remote", "get-url", "origin"])
    remote = origin.out.strip().rstrip("/").removesuffix(".git").lower()
    accepted_remotes = {repository_url(value).removesuffix(".git").lower()
                        for value in ACCEPTED_REPOSITORIES}
    if origin.rc != 0 or remote not in accepted_remotes:
        raise Refused(f"update checkout {path} is not an accepted TartCI clone")
    fetched = sys_.run(["git", "-C", str(path), "fetch", "--quiet", "--prune", "origin", "main"])
    if fetched.rc != 0:
        raise Refused(f"git fetch failed: {fetched.text}")


FLEET_SOURCE_ENV = ("TARTCI_FLEET_SOURCE_ROOT", "TARTCI_FLEET_SOURCE_COMMIT",
                    "TARTCI_FLEET_SOURCE_REPOSITORY")


def installed_fleet_source_commit(cfg: Config) -> str | None:
    """The private source commit the installed generation was built from."""
    recorded = (_read_json(cfg.install_receipt) or {}).get("fleet_source")
    if isinstance(recorded, dict) and recorded.get("configured"):
        commit = recorded.get("commit")
        return commit if isinstance(commit, str) else None
    return None


def installed_fleet_source_record(cfg: Config) -> dict[str, Any] | None:
    """The complete private-source record for the installed generation."""
    recorded = (_read_json(cfg.install_receipt) or {}).get("fleet_source")
    if isinstance(recorded, dict) and recorded.get("configured") is True:
        if all(isinstance(recorded.get(key), str) and recorded[key].strip()
               for key in ("repository", "commit", "root")):
            return {key: recorded[key] for key in ("repository", "commit", "root")}
    return None


def fleet_source_receipt_is_configured(cfg: Config) -> bool:
    recorded = (_read_json(cfg.install_receipt) or {}).get("fleet_source")
    return (isinstance(recorded, dict) and "configured" in recorded
            and recorded.get("configured") is not False)


def fleet_source_env(record: dict[str, Any] | None) -> dict[str, str]:
    """Return the source environment represented by an install receipt."""
    if record is None:
        return {}
    return {
        "TARTCI_FLEET_SOURCE_ROOT": record["root"],
        "TARTCI_FLEET_SOURCE_COMMIT": record["commit"],
        "TARTCI_FLEET_SOURCE_REPOSITORY": record["repository"],
    }


def fleet_source_env_snapshot() -> dict[str, str | None]:
    return {name: os.environ.get(name) for name in FLEET_SOURCE_ENV}


def restore_fleet_source_env(snapshot: dict[str, str | None]) -> None:
    for name, value in snapshot.items():
        if value:
            os.environ[name] = value
        else:
            os.environ.pop(name, None)


def _source_name(commit: str | None) -> str:
    return commit[:12] if commit else "the public profiles"


# A private-source commit the canary has installed and verified is adopted by
# the other hosts only after it has served this long on the canary.
FLEET_SOURCE_SOAK_SECONDS = 30 * 60
FLEET_SOURCE_VERIFIED = "fleet-source-verified.json"


def read_canary_verified(cfg: Config, sys_: System, canary: str) -> dict | None:
    """The canary's last verified source commit, aged on the canary's clock.

    {"repository", "commit", "age"} or None when it is unreadable or absent.
    """
    if canary == self_host_id(cfg):
        value = _read_json(cfg.state_dir / FLEET_SOURCE_VERIFIED)
        clock = sys_.now()
    else:
        target = published_peers(cfg, sys_).get(canary)
        if not target:
            return None
        ssh = peer_ssh(target)
        if ssh is None:
            print(f"self-update: {refused_destination(canary, target)}", file=sys.stderr)
            return None
        result = sys_.run([*ssh,
                           'date +%s; cat "${TARTCI_HOME:-$HOME/.tartci}/state/self-update/'
                           + FLEET_SOURCE_VERIFIED + '" 2>/dev/null || true'], timeout=60)
        first, _, rest = result.out.partition("\n")
        if result.rc != 0 or not first.strip().isdigit():
            return None
        clock = float(first.strip())
        try:
            value = json.loads(rest) if rest.strip() else None
        except json.JSONDecodeError:
            value = None
    if (not isinstance(value, dict) or not isinstance(value.get("verified_at"), (int, float))
            or not isinstance(value.get("commit"), str)
            or not is_full_object_id(value["commit"])):
        return None
    return {"repository": value.get("repository"), "commit": value["commit"],
            "age": clock - float(value["verified_at"])}


def publish_fleet_source_verified(cfg: Config, sys_: System, selected: dict | None) -> None:
    """On the canary, after an install from `selected` verified: tell the fleet."""
    if not selected or cfg.fleet_source_canary is None:
        return
    if self_host_id(cfg) != cfg.fleet_source_canary:
        return
    if installed_fleet_source_commit(cfg) != selected["commit"]:
        return
    _write_json(cfg.state_dir / FLEET_SOURCE_VERIFIED,
                {"repository": selected["repository"], "commit": selected["commit"],
                 "verified_at": sys_.now()})


def sync_fleet_source(cfg: Config, sys_: System, *, write: bool = True) -> dict | None:
    """Select the configured private source's commit for this run.

    Without `[fleet_source] repository` in self-update.toml this does nothing
    and the public checkout stays the source. A move is one host first: the
    canary (`[fleet_source] canary`) adopts main's head; every other host
    adopts only the commit the canary has installed and verified, once it has
    served FLEET_SOURCE_SOAK_SECONDS there, and otherwise stays on the commit
    it was installed from (or on the public profiles). An unreadable or
    damaged source refuses; it never falls back to the public profiles. The
    selection goes into this process's environment, so every helper and the
    installer read the same commit. With `write` false (a plan) nothing is
    exported or pruned.
    """
    # self-update.toml alone selects the source. A source inherited from the
    # caller's shell or the agent's plist would otherwise survive a removed
    # [fleet_source] and reinstall private profiles while going "public".
    for name in FLEET_SOURCE_ENV:
        os.environ.pop(name, None)
    repository = cfg.fleet_source_repository
    if repository is None:
        return None
    if launch_helper(cfg) is not None and installed_layout(cfg) == "v2":
        # Launcher v2: the app holds only host policy, so a source move is a
        # refresh when the app's inputs are unchanged and an acknowledged
        # launcher change when they are not (the turn measures both). The
        # installer's layout rules still apply first.
        planned_layout(cfg)
    elif launch_helper(cfg) is not None:
        # A v1 sealed launcher seals the profile: a source move is a
        # same-generation refresh, which keeps the live launcher; the
        # installer then verifies it against the moved profile's policy
        # digest, fails after the drain, and rolls back, every turn. Refuse
        # before anything is read or drained.
        raise Refused(
            "fleet source refused on a sealed-launcher host: a [fleet_source] move changes the "
            "profile the sealed TartCI Launcher's policy digest covers, and a source move does "
            "not rebuild the launcher, so the install would fail after the drain and roll back "
            "every turn. Fix: remove [fleet_source] from self-update.toml on this host, or move "
            "it to launcher v2 (~/.config/tartci/launcher-v2.enabled, then an acknowledged "
            "install), where a source move rebuilds the launcher only when its inputs change. "
            "Verify: `tartci fleet-macos self-update --plan` no longer reports this refusal")
    if cfg.fleet_source_canary is None:
        raise Refused("fleet source has no canary: set [fleet_source] canary to the host that "
                      "installs a new source commit first")

    def api(path: str) -> tuple[int, str, str]:
        result = sys_.run([gh_cli(), "api", path], cwd=str(cfg.home),
                          env={"GH_REPO": repository}, timeout=60)
        return result.rc, result.out, result.err

    installed = installed_fleet_source_commit(cfg)
    me = self_host_id(cfg)
    if me != cfg.fleet_source_canary:
        # A mistyped canary would leave every host on its installed commit
        # forever with nothing saying why: refuse instead.
        published = set(published_peers(cfg, sys_)) | {me}
        if cfg.fleet_source_canary not in published:
            raise Refused(f"[fleet_source] canary {cfg.fleet_source_canary!r} is not a published "
                          f"host id ({', '.join(sorted(published))}); fix self-update.toml")
    try:
        if me == cfg.fleet_source_canary:
            commit, tree = fleet_source_sync.head(api, repository)
            why = "canary: main's head"
        else:
            verified = read_canary_verified(cfg, sys_, cfg.fleet_source_canary)
            if (verified and verified["repository"] == repository
                    and verified["age"] >= FLEET_SOURCE_SOAK_SECONDS):
                commit, tree = fleet_source_sync.head(api, repository, verified["commit"])
                why = (f"verified on canary {cfg.fleet_source_canary} "
                       f"{int(verified['age'] // 60)} min ago")
            elif installed:
                commit, tree = fleet_source_sync.head(api, repository, installed)
                why = (f"staying on the installed commit: canary {cfg.fleet_source_canary} "
                       + ("has verified nothing newer" if not verified else
                          f"verified {verified['commit'][:12]} only "
                          f"{int(verified['age'] // 60)} min ago"))
            else:
                print(f"self-update: fleet source {repository}: staying on the public "
                      f"profiles until canary {cfg.fleet_source_canary} verifies a commit")
                return None
        if write:
            root = fleet_source_sync.export(api, repository, commit, tree, cfg.fleet_source_store)
        else:
            root = cfg.fleet_source_store / commit
            if fleet_source.marker_problem(root, repository, commit) is not None:
                raise Refused(f"fleet source {repository}@{commit[:12]} is not exported yet; "
                              "a plan writes nothing, an apply exports it")
    except (fleet_source_sync.SyncError, OSError) as exc:
        raise Refused(f"fleet source {repository}: {exc}") from exc
    os.environ.update(dict(zip(FLEET_SOURCE_ENV, (str(root), commit, repository))))
    try:
        resolved_source = fleet_source.resolve(cfg.checkout)
    except ValueError as exc:
        raise Refused(f"fleet source {repository}@{commit[:12]}: {exc}") from exc
    if write:
        keep = {commit, installed or ""}
        fleet_source_sync.prune(cfg.fleet_source_store, keep, now=sys_.now())
    return {"repository": repository, "commit": commit, "root": str(root), "why": why,
            **resolved_source.provenance}


# A read that failed in transit (a timeout, a connection error, a 5xx) is
# retried once after this pause; a definite answer (404, 403) is not. m1 on
# 2026-10-16 refused a self-update because both reads hung for 60 s while
# every other ghapp call on the host was also timing out.
REPOSITORY_READ_RETRY_SECONDS = 20
# gh's own transport errors read "error connecting to api.github.com" and
# "dial tcp: lookup api.github.com: no such host". Only a failed read (rc != 0)
# is matched: a successful read's JSON can contain any of these words.
_TRANSIENT_READ = re.compile(r"(?i)TimeoutExpired|timed out|connection (?:reset|refused)|"
                             r"error connecting to|no such host|dial tcp|i/o timeout|"
                             r"could not resolve|network|HTTP 5\d\d|\b50[0-4]\b|EOF")


def _read_repository(cfg: Config, sys_: System, repository: str) -> tuple[str | None, str]:
    """(canonical full_name or None, why it was not read)."""
    for attempt in (1, 2):
        result = sys_.run([gh_cli(), "api", f"repos/{repository}"],
                          cwd=str(cfg.checkout), env={"GH_REPO": repository}, timeout=60)
        try:
            canonical = json.loads(result.out).get("full_name")
        except (json.JSONDecodeError, AttributeError):
            canonical = None
        if result.rc == 0 and canonical in ACCEPTED_REPOSITORIES:
            return canonical, ""
        why = (f"exit {result.rc}: {result.text.strip()[:160]}" if result.rc != 0
               else f"answered {canonical or 'no full_name'}")
        if attempt == 1 and result.rc != 0 and _TRANSIENT_READ.search(result.text or ""):
            sys_.sleep(REPOSITORY_READ_RETRY_SECONDS)
            continue
        return None, why + (" (after one retry)" if attempt == 2 else "")
    return None, "unreachable"


def configured_repository(cfg: Config, sys_: System) -> str:
    """Resolve an explicit binding or the first readable accepted slug."""
    bound = os.environ.get("GH_REPO", "").strip()
    candidates = (bound,) if bound else (LEGACY_REPOSITORY, DEFAULT_REPOSITORY)
    reasons = []
    for repository in candidates:
        if repository not in ACCEPTED_REPOSITORIES:
            raise Refused(f"unsupported TartCI repository identity: {repository}")
        canonical, why = _read_repository(cfg, sys_, repository)
        if canonical:
            return canonical
        reasons.append(f"{repository}: {why}")
        if bound:
            break
    raise Refused("no accepted TartCI repository is readable: " + "; ".join(reasons))


def repository_url(repository: str) -> str:
    return f"https://github.com/{repository}.git"


def gh_cli() -> str:
    return os.environ.get("TARTCI_GH_CLI") or ("ghapp" if shutil.which("ghapp") else "gh")


def canonical_repository(cfg: Config, sys_: System) -> str:
    """Resolve and validate the API's canonical full_name for a commit."""
    return configured_repository(cfg, sys_)


# Workflow events that run the default branch's definition to judge a pull
# request. Their check runs land on whatever commit main's tip was at the
# time, but they say nothing about that commit: the review-verdict job, run
# for every pull-request comment, sat in_progress on main's tip and held a
# host's self-update as "not green" (m5s, 2026-10-22).
PULL_REQUEST_EVENTS = frozenset({
    "issue_comment", "pull_request_review", "pull_request_review_comment",
    "pull_request_target", "workflow_run",
})


_GITHUB_PAGE_SIZE = 100


def _positive_int(value: object) -> int | None:
    return (value if isinstance(value, int) and not isinstance(value, bool) and value > 0
            else None)


def _nonnegative_int(value: object) -> int | None:
    return (value if isinstance(value, int) and not isinstance(value, bool) and value >= 0
            else None)


def _read_paginated_collection(cfg: Config, sys_: System, repository: str,
                               binding: dict[str, str], endpoint: str,
                               key: str, identity_key: str | None = None) -> list[Any] | None:
    """Read every API page, rejecting transport or shape failures.

    The GitHub API's default page can look complete even when a later page
    contains a failing check.  Stop only after a short page; a full page must
    be followed by another read.  A bounded page count prevents a broken proxy
    that ignores ``page=`` from making self-update loop forever.
    """
    values: list[Any] = []
    reported_total: int | None = None
    identities: set[int] = set()
    for page in range(1, 1001):
        url = endpoint if page == 1 else f"{endpoint}&page={page}"
        result = sys_.run([gh_cli(), "api", url], cwd=str(cfg.checkout),
                          env=binding, timeout=60)
        if result.rc != 0:
            return None
        try:
            payload = json.loads(result.out)
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(payload, dict):
            return None
        page_total = _nonnegative_int(payload.get("total_count"))
        if page_total is None or (reported_total is not None and page_total != reported_total):
            return None
        reported_total = page_total
        page_values = payload.get(key)
        if not isinstance(page_values, list):
            return None
        if identity_key is not None:
            for value in page_values:
                if not isinstance(value, dict):
                    return None
                identity = _positive_int(value.get(identity_key))
                if identity is None or identity in identities:
                    return None
                identities.add(identity)
        values.extend(page_values)
        if len(values) > reported_total:
            return None
        if len(page_values) < _GITHUB_PAGE_SIZE:
            return values if len(values) == reported_total else None
    return None


def _workflow_runs_for_sha(cfg: Config, sys_: System, repository: str,
                           binding: dict[str, str], sha: str) -> list[Any] | None:
    runs = _read_paginated_collection(
        cfg, sys_, repository, binding,
        f"repos/{repository}/actions/runs?head_sha={sha}&per_page={_GITHUB_PAGE_SIZE}",
        "workflow_runs")
    if runs is None:
        return None
    identities: set[tuple[int, int]] = set()
    suite_events: dict[int, str | None] = {}
    for run in runs:
        if not isinstance(run, dict):
            return None
        run_id = _positive_int(run.get("id"))
        attempt = _positive_int(run.get("run_attempt"))
        suite_id = _positive_int(run.get("check_suite_id"))
        if run_id is None or attempt is None or suite_id is None:
            return None
        identity = (run_id, attempt)
        if identity in identities:
            return None
        identities.add(identity)
        event = run.get("event") if isinstance(run.get("event"), str) else None
        prior_event = suite_events.setdefault(suite_id, event)
        if prior_event != event:
            return None
    return runs


def _workflow_attempt_jobs(cfg: Config, sys_: System, repository: str,
                           binding: dict[str, str], workflow: dict) -> list[Any] | None:
    run_id = _positive_int(workflow.get("id"))
    attempt = _positive_int(workflow.get("run_attempt"))
    if run_id is None or attempt is None:
        return None
    return _read_paginated_collection(
        cfg, sys_, repository, binding,
        f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page={_GITHUB_PAGE_SIZE}",
        "jobs", identity_key="id")


def pull_request_check_suites(cfg: Config, sys_: System, repository: str,
                              binding: dict[str, str], sha: str) -> set[int]:
    """The check suites on ``sha`` whose workflow ran for a pull-request event.
    An unreadable answer names none, so every check run still counts."""
    runs = _workflow_runs_for_sha(cfg, sys_, repository, binding, sha)
    if runs is None:
        return set()
    return {suite_id for run in runs
            for suite_id in [_pull_request_suite_id(run, sha)]
            if suite_id is not None}


def _pull_request_suite_id(run: object, sha: str) -> int | None:
    if not isinstance(run, dict) or run.get("head_sha") != sha:
        return None
    event = run.get("event")
    if not isinstance(event, str) or event not in PULL_REQUEST_EVENTS:
        return None
    return _positive_int(run.get("check_suite_id"))


def _github_timestamp(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value):
        return None
    try:
        timestamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return timestamp if timestamp.tzinfo is not None else None


def _check_run_finished(run: object, workflow_runs: list[Any] | None,
                        workflow_jobs: dict[tuple[int, int], list[Any] | None],
                        repository: str, sha: str) -> bool:
    """Accept a stale status only with matching, completed workflow evidence.

    GitHub has left a finished run's status at ``in_progress``: python-floor on
    main 7a9694e1 (2026-12-16) had a conclusion and completed_at, but the
    fallback must stay narrow so fabricated fields cannot make a check green.
    """
    if not isinstance(run, dict):
        return False
    if "id" in run and _positive_int(run.get("id")) is None:
        return False
    suite_shape = run.get("check_suite")
    if not isinstance(suite_shape, dict) or _positive_int(suite_shape.get("id")) is None:
        return False
    if run.get("status") == "completed":
        return True
    if run.get("status") != "in_progress":
        return False
    if not run.get("conclusion") or _github_timestamp(run.get("completed_at")) is None:
        return False
    check_id = _positive_int(run.get("id"))
    suite_id = _positive_int(suite_shape.get("id"))
    if check_id is None or suite_id is None or not workflow_runs:
        return False
    expected_url = f"https://api.github.com/repos/{repository}/check-runs/{check_id}"
    for workflow in workflow_runs:
        if not isinstance(workflow, dict):
            continue
        workflow_suite_id = _positive_int(workflow.get("check_suite_id"))
        if (workflow_suite_id != suite_id
                or workflow.get("head_sha") != sha
                or workflow.get("status") != "completed"
                or workflow.get("conclusion") != "success"):
            continue
        run_id = _positive_int(workflow.get("id"))
        attempt = _positive_int(workflow.get("run_attempt"))
        if run_id is None or attempt is None:
            continue
        jobs = workflow_jobs.get((run_id, attempt))
        if jobs is None:
            continue
        if any(isinstance(job, dict)
               and _positive_int(job.get("id")) == check_id
               and job.get("check_run_url") == expected_url
               and job.get("status") == "completed"
               and job.get("conclusion") == run.get("conclusion")
               and _github_timestamp(job.get("completed_at")) is not None
               for job in jobs):
            return True
    return False


def checks_green(cfg: Config, sys_: System, sha: str) -> tuple[bool, str]:
    """Every check run on main's commit completed successfully (and there is one).

    Age alone is not evidence: a commit that broke main's CI soaks like any
    other. An unreadable answer is not green. Check runs a workflow left
    there while judging a pull request (PULL_REQUEST_EVENTS) are not the
    commit's checks and are skipped.
    """
    repository = canonical_repository(cfg, sys_)
    binding = {"GH_REPO": repository, "SHIPYARD_GHAPP_REPO": repository,
               "SHIPYARD_GH_APP_REPO": repository}
    runs = _read_paginated_collection(
        cfg, sys_, repository, binding,
        f"repos/{repository}/commits/{sha}/check-runs?per_page={_GITHUB_PAGE_SIZE}",
        "check_runs", identity_key="id")
    if runs is None:
        return False, "check runs unreadable (transport or malformed response)"
    workflow_runs = _workflow_runs_for_sha(cfg, sys_, repository, binding, sha) if runs else []
    foreign = ({suite_id for run in workflow_runs
                for suite_id in [_pull_request_suite_id(run, sha)]
                if suite_id is not None}
               if workflow_runs is not None else set())
    runs = [run for run in runs
            if not (isinstance(run, dict)
                    and isinstance(run.get("check_suite"), dict)
                    and _positive_int(run["check_suite"].get("id")) in foreign)]
    if not runs:
        return False, "no check runs recorded"
    workflow_jobs: dict[tuple[int, int], list[Any] | None] = {}
    workflow_identities: set[tuple[int, int]] = set()
    if workflow_runs is not None and any(isinstance(run, dict)
                                         and run.get("status") == "in_progress"
                                         for run in runs):
        stale_suites = {_positive_int(run.get("check_suite", {}).get("id"))
                        for run in runs if isinstance(run, dict)
                        and isinstance(run.get("check_suite"), dict)
                        and run.get("status") == "in_progress"}
        for workflow in workflow_runs:
            if (isinstance(workflow, dict)
                    and _positive_int(workflow.get("check_suite_id")) in stale_suites
                    and workflow.get("head_sha") == sha
                    and workflow.get("status") == "completed"):
                run_id = _positive_int(workflow.get("id"))
                attempt = _positive_int(workflow.get("run_attempt"))
                if run_id is not None and attempt is not None:
                    identity = (run_id, attempt)
                    if identity in workflow_identities:
                        workflow_jobs[identity] = None
                    else:
                        workflow_identities.add(identity)
                        workflow_jobs[identity] = _workflow_attempt_jobs(
                            cfg, sys_, repository, binding, workflow)
    bad = [run_label(run) if isinstance(run, dict) else "<malformed>=unverified" for run in runs
           if not _check_run_finished(run, workflow_runs, workflow_jobs, repository, sha)
           or not isinstance(run, dict)
           or run.get("conclusion") not in ("success", "skipped", "neutral")]
    return (not bad), ("all checks green" if not bad else "not green: " + ", ".join(bad))


def run_label(run: dict) -> str:
    """`name=conclusion`, `name=status` while it runs, or `name=status/conclusion`
    when a run that is not completed carries a conclusion. The bare conclusion
    read "not green: python-floor=success" for a run held back only by its
    status (2026-12-16)."""
    name = run.get("name", "<malformed>")
    status, conclusion = run.get("status"), run.get("conclusion")
    if conclusion and status != "completed":
        return f"{name}={status}/{conclusion}"
    return f"{name}={conclusion or status}"


def measure_skew(cfg: Config, sys_: System, installed: str, now: float,
                 target_ref: str = "origin/main", verify_checks: bool = True,
                 explicit: bool | None = None) -> dict:
    """First-parent commits on main the host does not run, and the target.

    The target is the newest first-parent main commit that is past the soak
    AND whose check runs are green. An explicit --target must itself be on
    main's first-parent chain and meet both. If the recorded install is not
    in the checkout, an explicit target may still recover the host, but skew
    counts remain unknown rather than pretending the whole main history is
    undeployed.
    """
    git = ["git", "-C", str(cfg.checkout)]
    skew: dict[str, Any] = {"installed": installed, "measured_at": _iso(now),
                            "state": "unknown", "behind": None, "oldest_undeployed": None,
                            "target": None, "soak_seconds": cfg.soak_seconds}
    main = sys_.run([*git, "rev-parse", "--verify", "origin/main^{commit}"])
    head = sys_.run([*git, "rev-parse", "--verify", f"{target_ref}^{{commit}}"])
    if head.rc != 0 or not is_full_object_id(head.out.strip()) or main.rc != 0:
        skew["reason"] = f"cannot resolve {target_ref}: {head.text}"
        return skew
    skew["main"] = main.out.strip()
    head_sha = head.out.strip()
    if explicit is None:
        explicit = target_ref != "origin/main"
    skew.update(explicit=explicit, requested_target=head_sha if explicit else None,
                selected_target=None)
    if explicit:
        chain = sys_.run([*git, "rev-list", "--first-parent", skew["main"]])
        if head_sha not in chain.out.split():
            skew.update(state="unknown", selected_target=None, selection_reason="not on first-parent chain",
                        reason=f"--target {target_ref} is not on origin/main's first-parent chain")
            return skew
    resolved_installed = sys_.run([*git, "rev-parse", "--verify", installed + "^{commit}"])
    installed_known = (resolved_installed.rc == 0
                       and resolved_installed.out.strip() == installed)
    if not installed_known and not explicit:
        skew["reason"] = f"installed commit {installed[:12]} is not in the tartci history"
        return skew
    if installed_known and sys_.run(
        [*git, "merge-base", "--is-ancestor", installed, skew["main"]]
    ).rc != 0:
        skew.update(state="diverged",
                    reason=f"installed {installed[:12]} is not an ancestor of origin/main")
        return skew
    log_ref = f"{installed}..{skew['main']}" if installed_known else skew["main"]
    log = sys_.run([*git, "log", "--first-parent", "--format=%H %ct", log_ref])
    if log.rc != 0:
        skew["reason"] = f"git log failed: {log.text}"
        return skew
    commits = []
    for line in log.out.splitlines():
        parts = line.split()
        if len(parts) == 2 and is_full_object_id(parts[0]) and parts[1].isdigit():
            commits.append((parts[0], int(parts[1])))
    skew["behind"] = None if not installed_known else len(commits)
    if not installed_known:
        skew["reason"] = f"installed commit {installed[:12]} is not in the tartci history"
    if not commits:
        skew["state"] = "unknown" if not installed_known else "current"
        return skew
    if installed_known:
        skew["oldest_undeployed"] = _iso(min(ts for _, ts in commits))
        skew["stale"] = min(ts for _, ts in commits) <= now - cfg.stale_hours * 3600
    if explicit:
        commits = [(sha, ts) for sha, ts in commits if sha == head_sha]
        if not commits:
            skew.update(state="unknown",
                        reason=f"--target {head_sha[:12]} is not newer than the installed commit")
            return skew
    soaked = [(sha, ts) for sha, ts in commits if ts <= now - cfg.soak_seconds]
    if not soaked:
        skew["state"] = "soaking"
        if explicit:
            soak_until = min(ts for _, ts in commits) + cfg.soak_seconds
            skew["soak_until"] = _iso(soak_until)
            skew["selection_reason"] = f"soaking until {skew['soak_until']}"
        return skew
    if not verify_checks:
        skew.update(state="behind", target=None, selected_target=None, selection_reason="same")
        return skew
    rejected = []
    for sha, _ in soaked[:CHECK_CANDIDATES]:
        green, detail = checks_green(cfg, sys_, sha)
        if green:
            skew.update(state="behind", target=sha, selected_target=sha,
                        selection_reason="same" if explicit else None)
            if rejected:
                skew["skipped"] = rejected
            return skew
        rejected.append(f"{sha[:12]}: {detail}")
    skew.update(state="unverified", reason="; ".join(rejected))
    if explicit:
        detail = rejected[0].split(": ", 1)[1]
        if detail.startswith("not green: "):
            detail = detail[len("not green: "):]
        skew["selection_reason"] = "not green: " + detail
    return skew


def render_skew(skew: dict | None) -> str:
    if not skew:
        return "tartci: skew UNKNOWN (never measured; run tartci fleet-macos self-update --plan)"
    state = skew.get("state")
    if state == "current":
        return f"tartci: current with main (measured {skew.get('measured_at')})"
    if state == "not_applicable":
        return f"tartci: skew n/a ({skew.get('reason')})"
    if state in ("behind", "soaking", "unverified") and skew.get("behind") is None:
        requested = skew.get("requested_target")
        selection = (f"; selected {skew.get('selected_target') or 'none'} (requested {requested}; "
                     f"{skew.get('selection_reason', 'same')})" if requested else "")
        return f"tartci: skew UNKNOWN ({skew.get('reason') or 'unknown installed commit'})" + selection
    if state in ("behind", "soaking", "unverified"):
        flag = " STALE" if skew.get("stale") else ""
        requested = skew.get("requested_target")
        selection = (f"; selected {skew.get('selected_target') or 'none'} (requested {requested}; "
                     f"{skew.get('selection_reason', 'same')})" if requested else "")
        return (f"tartci: {skew['behind']} commits behind main (oldest undeployed: "
                f"{skew['oldest_undeployed']}){flag}"
                + {"behind": "", "soaking": " [all still soaking]",
                   "unverified": f" [no soaked commit has green checks: {skew.get('reason')}]"}[state]
                + selection + f" (measured {skew.get('measured_at')})")
    return f"tartci: skew {str(state).upper()} ({skew.get('reason') or 'no reason'})"


# ── one host at a time ─────────────────────────────────────────────────────

def published_supply(cfg: Config, sys_: System) -> dict[str, Any]:
    """The target's published supply, from the selected fleet source."""
    source = fleet_source.resolve(cfg.checkout)
    if source.configured:
        try:
            value = json.loads(source.published_supply.read_text())
        except (OSError, json.JSONDecodeError):
            value = None
        if not isinstance(value, dict):
            raise Refused(f"published supply {source.published_supply} is unreadable")
        return value
    shown = sys_.run(["git", "-C", str(cfg.checkout), "show",
                      "origin/main:fleet/advertised-labels.json"])
    try:
        value = json.loads(shown.out) if shown.rc == 0 else None
    except json.JSONDecodeError:
        value = None
    if not isinstance(value, dict):
        raise Refused("published supply origin/main:fleet/advertised-labels.json is unreadable")
    return value


def published_peers(cfg: Config, sys_: System) -> dict[str, str]:
    """host_id -> SSH target for every host in the CURRENT published supply.

    A profile's `host.ssh` is published there; without it the alias
    convention tartci-<host_id> applies; [peers] only overrides. Adding a
    machine therefore needs its profile and nothing on other hosts.
    Targets are returned as published; every SSH caller validates them
    through peer_ssh before use.
    """
    value = published_supply(cfg, sys_)
    ssh = {row["host_id"]: row.get("ssh") for row in value.get("hosts", [])
           if isinstance(row, dict) and isinstance(row.get("host_id"), str)}
    ids = {row["host_id"] for row in value.get("registrations", [])
           if isinstance(row, dict) and isinstance(row.get("host_id"), str)} | set(ssh)
    return {host_id: cfg.peers.get(host_id) or ssh.get(host_id)
            or SSH_ALIAS_CONVENTION.format(host_id=host_id) for host_id in sorted(ids)}


def published_hosts(cfg: Config, sys_: System) -> list[str]:
    return list(published_peers(cfg, sys_))


def _lane_classes(profile: Path) -> set[str]:
    """Return the lane classes a profile enables, for anchor canary gating."""
    if tomllib is None:
        return set()
    # macos_fleet_lanes needs tomllib at import time, so it loads only once
    # this interpreter is known to have it.
    import macos_fleet_lanes

    data = tomllib.loads(profile.read_text())
    classes: set[str] = set()
    for lane in data.get("lane", []):
        if not isinstance(lane, dict):
            continue
        declared = lane.get("v2_gate_classes")
        if isinstance(declared, list):
            classes.update(str(value) for value in declared)
        elif lane.get("assignment_mode") == "event-class-v2":
            classes.update(macos_fleet_lanes.v2_gate_classes(str(lane.get("id", "")), None))
        for tier in lane.get("tier", []) if isinstance(lane.get("tier"), list) else []:
            if isinstance(tier, dict) and isinstance(tier.get("label"), str):
                classes.add(tier["label"])
    return classes


class PublicationUnreadable(Exception):
    """A published list exists or may exist but could not be read or parsed."""


def _read_publication(cfg: Config, sys_: System, host: str, name: str) -> list[dict]:
    """A peer's published list. An absent file is []; anything else that goes
    wrong (no usable SSH target, ssh failure, bad JSON) raises
    PublicationUnreadable so callers can fail closed."""
    target = published_peers(cfg, sys_).get(host)
    ssh = peer_ssh(target) if target else None
    if not ssh:
        raise PublicationUnreadable(f"{host}: no usable SSH destination")
    path = f"${{TARTCI_HOME:-$HOME/.tartci}}/state/self-update/{name}"
    result = sys_.run([*ssh, f'if [ -e "{path}" ]; then echo present; cat "{path}"; '
                             'else echo absent; fi'], timeout=60)
    if result.rc != 0:
        raise PublicationUnreadable(f"{host}: {name} unreadable (rc {result.rc})")
    marker, _, body = result.out.partition("\n")
    if marker.strip() == "absent":
        return []
    if marker.strip() != "present":
        raise PublicationUnreadable(f"{host}: {name} read gave no presence marker")
    try:
        value = json.loads(body)
    except json.JSONDecodeError as exc:
        raise PublicationUnreadable(f"{host}: {name} is not valid JSON") from exc
    if not isinstance(value, list):
        raise PublicationUnreadable(f"{host}: {name} is not a list")
    return value


def _read_publication_file(path: Path) -> list[dict]:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as exc:
        raise PublicationUnreadable(f"{path.name} unreadable: {exc}") from exc
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PublicationUnreadable(f"{path.name} is not valid JSON") from exc
    if not isinstance(value, list):
        raise PublicationUnreadable(f"{path.name} is not a list")
    return value


def _target_is_descendant(cfg: Config, sys_: System, refused: str, target: str) -> bool:
    if refused == target:
        return True
    result = sys_.run(["git", "-C", str(cfg.checkout), "merge-base", "--is-ancestor", refused, target])
    if result.rc not in (0, 1):  # 1 is "not an ancestor"; anything else is "cannot tell"
        raise PublicationUnreadable(f"cannot relate refused {refused[:12]} to {target[:12]} (git rc {result.rc})")
    return result.rc == 0


def fleet_refusal_reason(cfg: Config, sys_: System, target: str) -> str | None:
    # Fail closed: a refusal list that cannot be read may hold the refusal.
    try:
        rows = _read_publication_file(cfg.state_dir / FLEET_REFUSALS_NAME)
        me = self_host_id(cfg)
        for host in published_hosts(cfg, sys_):
            if host == me:
                continue  # this host's list was read directly above, never over SSH
            rows.extend(_read_publication(cfg, sys_, host, FLEET_REFUSALS_NAME))
    except (PublicationUnreadable, Refused) as exc:
        return f"fleet refusal state unreadable ({exc}); refusing until it can be read"
    for row in rows:
        try:
            hit = isinstance(row, dict) and row.get("target") and _target_is_descendant(
                cfg, sys_, str(row["target"]), target)
        except PublicationUnreadable as exc:
            return f"fleet refusal state unreadable ({exc}); refusing until it can be read"
        if hit:
            return (f"fleet-wide refusal: {row['target'][:12]} broke host "
                    f"{row.get('host', 'unknown')} ({row.get('reason', 'unknown failure')}); "
                    "operator must clear the refusal before retrying")
    return None


def publish_fleet_refusal(cfg: Config, target: str, reason: str, now: float) -> None:
    path = cfg.state_dir / FLEET_REFUSALS_NAME
    try:
        rows = _read_publication_file(path)
    except PublicationUnreadable:
        # Never overwrite a refusal list that cannot be read: it may hold
        # refusals, and the unreadable file keeps this host failing closed.
        return
    try:
        host = (_toml(cfg.installed_profile).get("host") or {}).get("id", "unknown")
    except (OSError, ValueError, TypeError):
        host = "unknown"
    rows = [row for row in rows if not (isinstance(row, dict) and row.get("target") == target)]
    rows.append({"target": target, "host": host, "reason": reason[:500], "at": _iso(now)})
    _write_json(path, rows)


def clear_fleet_refusal(cfg: Config, target: str) -> None:
    path = cfg.state_dir / FLEET_REFUSALS_NAME
    try:
        rows = _read_publication_file(path)
    except PublicationUnreadable:
        return  # never rewrite a list that cannot be read
    if isinstance(rows, list):
        _write_json(path, [row for row in rows if not (isinstance(row, dict) and row.get("target") == target)])


def anchor_canary_reason(cfg: Config, sys_: System, me: str, target: str,
                         profile: Path, *, override: bool = False) -> str | None:
    if me not in ANCHOR_HOSTS or override:
        return None
    new_classes = _lane_classes(profile) - _lane_classes(cfg.installed_profile)
    if not new_classes:
        return None
    for host in published_hosts(cfg, sys_):
        if host == me or host in ANCHOR_HOSTS:
            continue  # only a non-anchor host's install counts as a canary
        try:
            canaries = _read_publication(cfg, sys_, host, LANE_CLASS_CANARIES_NAME)
        except PublicationUnreadable:
            continue
        for row in canaries:
            classes = row.get("classes") if isinstance(row, dict) else None
            if not isinstance(classes, list) or not all(isinstance(c, str) for c in classes):
                continue  # malformed row: not a usable canary
            if row.get("target") == target and new_classes <= set(classes):
                return None
    return (f"anchor host {me} refuses untried lane class(es): {', '.join(sorted(new_classes))}; "
            "the same class must install successfully on a non-anchor host first "
            "or an operator must pass --anchor-override")


def publish_lane_class_canary(cfg: Config, target: str, profile: Path, now: float) -> None:
    path = cfg.state_dir / LANE_CLASS_CANARIES_NAME
    try:
        rows = _read_publication_file(path)
    except PublicationUnreadable:
        rows = []  # canaries only ever widen what an anchor may do; a lost list refuses more
    rows.append({"target": target, "classes": sorted(_lane_classes(profile)), "at": _iso(now)})
    _write_json(path, rows[-20:])


def self_host_id(cfg: Config) -> str:
    host = _toml(cfg.installed_profile).get("host") or {}
    if not isinstance(host.get("id"), str):
        raise Refused("installed profile has no host.id")
    return host["id"]


# Printed by the peer: its own clock, then its marker. Ages are computed on
# the peer's clock so host clock skew cannot make a live marker look stale.
WAITING_SEPARATOR = "--- waiting ---"
UNREADABLE_SEPARATOR = "--- unreadable ---"
POOL_SINCE_SEPARATOR = "--- pool-state-since ---"
PAUSED_SEPARATOR = "--- self-update-paused ---"
# halt_reason, run by the PEER's own /usr/bin/python3 (any 3.x, no imports
# from tartci) so a peer of any version reports whether its self-update is
# halted. test_fleet_self_update checks it agrees with halt_reason.
_PEER_HALTED = (
    "import json, os, glob, datetime as d\n"
    "s = (os.environ.get(\"TARTCI_HOME\") or os.path.expanduser(\"~/.tartci\")) + \"/state/self-update\"\n"
    "def t(x):\n"
    "    try: return d.datetime.strptime(str(x), \"%Y-%m-%dT%H:%M:%SZ\").replace(tzinfo=d.timezone.utc).timestamp()\n"
    "    except ValueError: return 0.0\n"
    "def r(p):\n"
    "    try: v = json.load(open(p))\n"
    "    except Exception: return None\n"
    "    return v if isinstance(v, dict) else None\n"
    "c = t((r(s + \"/halt-cleared.json\") or {}).get(\"at\")); streaks = {}; latest = None\n"
    "for p in sorted(glob.glob(s + \"/attempts/*.json\")):\n"
    "    v = r(p)\n"
    f"    if not v or v.get(\"mode\") != \"apply\" or v.get(\"status\") not in {json.dumps(list(TERMINAL_STATUSES))}:\n"
    "        continue\n"
    "    if t(v.get(\"started_at\")) < c: continue\n"
    "    target = v.get(\"target\") or \"<legacy>\"; latest = target\n"
    "    streaks[target] = 0 if v.get(\"status\") == \"succeeded\" else streaks.get(target, 0) + 1\n"
    f"print(\"halted\" if latest is not None and streaks.get(latest, 0) >= {MAX_CONSECUTIVE_FAILURES} else \"\")\n")
_PEER_PAUSED = (
    "import json, os, datetime as d, time\n"
    "p = (os.environ.get(\"TARTCI_HOME\") or os.path.expanduser(\"~/.tartci\")) + \"/state/self-update/scheduled-pause.json\"\n"
    "try: v = json.load(open(p))\n"
    "except Exception: v = None\n"
    "def t(x):\n"
    "    try: return d.datetime.strptime(str(x), \"%Y-%m-%dT%H:%M:%SZ\").replace(tzinfo=d.timezone.utc).timestamp()\n"
    "    except ValueError: return 0.0\n"
    "if isinstance(v, dict) and v.get(\"reason\"):\n"
    f"    at = t(v.get(\"paused_at\") or v.get(\"at\")); expires = t(v.get(\"expires_at\")) or (at + {MAX_PAUSE_SECONDS} if at else float(\"inf\"))\n"
    "    if time.time() < expires: print(\"paused\")\n")
_PEER_MARKER = ('date +%s; cat "${TARTCI_HOME:-$HOME/.tartci}/state/self-update/active.json" '
                '2>/dev/null || true; echo; echo "' + WAITING_SEPARATOR + '"; '
                'cat "${TARTCI_HOME:-$HOME/.tartci}/state/self-update/waiting.json" 2>/dev/null || true; '
                'echo; echo "' + UNREADABLE_SEPARATOR + '"; '
                'cat "${TARTCI_HOME:-$HOME/.tartci}/state/self-update/' + PEER_UNREADABLE_NAME
                + '" 2>/dev/null || true; echo; echo "' + POOL_SINCE_SEPARATOR + '"; '
                'stat -f %m "${TARTCI_POOL_STATE_FILE:-$HOME/.config/tartci/pool-state}" '
                '2>/dev/null || true; echo; echo "' + PAUSED_SEPARATOR + '"; '
                "/usr/bin/python3 -c '" + _PEER_PAUSED + "' 2>/dev/null || true; "
                "/usr/bin/python3 -c '" + _PEER_HALTED + "' 2>/dev/null || true")


def _ssh_failure_kind(result: Result) -> str:
    """Classify a failed peer SSH probe for an actionable operator receipt."""
    text = f"{result.text}\n{result.out}".lower()
    if any(token in text for token in (
            "permission denied", "publickey", "authentication failed",
            "host key verification failed", "no supported authentication methods")):
        return "authentication"
    if any(token in text for token in (
            "timed out", "timeout", "connection refused", "connection reset",
            "network is unreachable", "no route to host", "could not resolve hostname",
            "ssh: unreachable")):
        return "transport"
    return "command"


PEER_READ_RETRY_SECONDS = 15


def read_peer(cfg: Config, sys_: System, host_id: str, target: str) -> dict[str, Any]:
    """One peer's pool state, update marker and waiting ticket.

    {"busy": bool, "evidence": str, "active_age": seconds | None,
     "since": epoch | None, "off": bool, "readable": bool, "clock": epoch | None,
     "unreadable": {host: streak} | None}. Marker ages are computed on the
    PEER's clock, so host clock skew cannot make a live marker look stale.
    `since` is when the peer's live waiting ticket joined the queue. Unreachable
    or unreadable peers are busy: fail closed. `readable` is whether its pool
    status parsed; `unreadable` is the peer's own record of which hosts it
    could not read, for corroboration.

    A peer that is OFF with no live update marker is not busy: it is out of
    service on purpose (m5studio, off for a store move on 2026-10-01, blocked
    every other host's update for 11 h). It is marked `off`, and whether this
    host may still go out is the capacity floor's call, which counts an off
    host as serving nothing. So is a DRAINING peer with no live update marker
    whose self-update is paused or halted, or whose markerless drain is older
    than PEER_DRAIN_GRACE_SECONDS (an operator drain: a containment drain on
    2026-10-16, held every other host's turn for 3 h). Updating, unreadable
    and freshly draining peers still refuse.
    """
    out: dict[str, Any] = {"busy": True, "evidence": "", "active_age": None, "since": None,
                           "off": False, "readable": False, "clock": None, "unreadable": None}
    ssh = peer_ssh(target)
    if ssh is None:
        out["evidence"] = refused_destination(host_id, target)
        return out
    value = None
    for attempt in (1, 2):
        status = sys_.run([*ssh, "cd ~ && ~/.local/bin/tartci pool status --json"], timeout=60)
        try:
            value = json.loads(status.out)
            break
        except json.JSONDecodeError:
            kind = _ssh_failure_kind(status)
            # A single SSH banner or connect timeout to a healthy peer is
            # common (6% of attempts fleet-wide); one retry absorbs it. An
            # authentication or command failure will not change on a retry.
            if attempt == 1 and kind == "transport":
                sys_.sleep(PEER_READ_RETRY_SECONDS)
                continue
            label = {
                "authentication": "SSH authentication failed",
                "transport": "SSH transport failed",
                "command": "pool status unreadable",
            }[kind]
            out["evidence"] = (f"peer {host_id} ({target}) {label} (exit {status.rc}): "
                               f"{status.text[:160]}"
                               + (" (after one retry)" if attempt == 2 else ""))
            return out
    out["readable"] = True
    marker = sys_.run([*ssh, _PEER_MARKER], timeout=60)
    first, _, rest = marker.out.partition("\n")
    clock = int(first.strip()) if marker.rc == 0 and first.strip().isdigit() else None
    out["clock"] = clock
    rest, _, pool_since_text = rest.partition(POOL_SINCE_SEPARATOR)
    pool_since_text, _, paused_text = pool_since_text.partition(PAUSED_SEPARATOR)
    held = set(paused_text.split())   # "paused" and/or "halted"
    active_text, _, waiting_text = rest.partition(WAITING_SEPARATOR)
    waiting_text, _, unreadable_text = waiting_text.partition(UNREADABLE_SEPARATOR)
    pool_since = (int(pool_since_text.strip())
                  if clock is not None and pool_since_text.strip().isdigit() else None)
    if clock is not None and unreadable_text.strip():
        try:
            report = json.loads(unreadable_text)
        except json.JSONDecodeError:
            report = None
        out["unreadable"] = report if isinstance(report, dict) else None
    if clock is not None and waiting_text.strip():
        try:
            ticket = json.loads(waiting_text)
        except json.JSONDecodeError:
            ticket = None
        # A peer that stopped refreshing its ticket has stopped trying.
        if (isinstance(ticket, dict) and isinstance(ticket.get("since"), (int, float))
                and clock - float(ticket.get("ts", 0)) < WAITING_TICKET_TTL):
            out["since"] = float(ticket["since"])
    is_off = value.get("state") == "off"
    serving = value.get("state") == "on" and value.get("participating") is True
    not_serving = (f"peer {host_id} is {value.get('state')} "
                   f"(participating={value.get('participating')})")
    if clock is None:
        out["evidence"] = (not_serving if not (is_off or serving)
                           else f"peer {host_id} self-update marker unreadable (exit {marker.rc})")
        return out
    # The update marker is read BEFORE the pool state. A self-update announces,
    # then drains, so a peer mid-update reads as draining; checked first, the
    # pool state hid that it was the turn holder and how long it had held the
    # turn (m5 on 2026-10-09 read "peer m5studio is draining" for an update
    # that was 10 minutes in).
    active = None
    try:
        active = json.loads(active_text) if active_text.strip() else None
    except json.JSONDecodeError:
        out["evidence"] = (not_serving if not (is_off or serving)
                           else f"peer {host_id} self-update marker unreadable")
        return out
    if isinstance(active, dict) and clock - float(active.get("ts", 0)) < ACTIVE_MARKER_TTL:
        age = max(0.0, clock - float(active.get("ts", 0)))
        out.update(evidence=(f"peer {host_id} is self-updating to "
                             f"{str(active.get('target'))[:12]} ({int(age // 60)} min in)"),
                   active_age=age)
        return out
    if value.get("state") == "draining" and pool_since is not None \
            and clock - pool_since >= PEER_DRAIN_STALE_SECONDS:
        out.update(busy=False, off=True,
                   evidence=(f"peer {host_id} has been draining for "
                             f"{(clock - pool_since) / 3600:.1f} h with no update marker "
                             "(left to the capacity floor)"))
        return out
    # An operator's drain: no update marker at all, so no self-update is in
    # it. A self-update writes its marker BEFORE it drains, and a dead one's
    # marker keeps it busy above until the marker's TTL; the grace only
    # covers a marker written between this read's marker and pool reads.
    # A peer whose own self-update the operator paused cannot be in an
    # update without a live marker either. Both are left to the capacity
    # floor, like an off peer.
    operator_drain = (active is None and pool_since is not None
                      and clock - pool_since >= PEER_DRAIN_GRACE_SECONDS)
    stopped = sorted(held & {"paused", "halted"})
    if value.get("state") == "draining" and (stopped or operator_drain):
        why = (f"its self-update is {' and '.join(stopped)}, so no update is in this drain"
               if stopped else
               f"an operator drain: no update marker for more than "
               f"{PEER_DRAIN_GRACE_SECONDS // 60} min")
        age = (f" for {int((clock - pool_since) // 60)} min" if pool_since is not None else "")
        out.update(busy=False, off=True,
                   evidence=f"peer {host_id} is draining{age}, {why} (left to the capacity floor)")
        return out
    if not is_off and not serving:
        since = (f", pool state unchanged for {int((clock - pool_since) // 60)} min"
                 if pool_since is not None else "")
        out["evidence"] = not_serving + since
        return out
    if is_off:
        out.update(busy=False, off=True,
                   evidence=f"peer {host_id} is off and not updating (left to the capacity floor)")
        return out
    out.update(busy=False, evidence=f"peer {host_id} on, not updating")
    return out


def peer_state(cfg: Config, sys_: System, host_id: str, target: str) -> tuple[bool, str]:
    """(busy, evidence). Unreachable or unreadable peers are busy: fail closed."""
    peer = read_peer(cfg, sys_, host_id, target)
    return peer["busy"], peer["evidence"]


def check_peers(cfg: Config, sys_: System, me: str) -> list[str]:
    return survey_peers(cfg, sys_, me).busy


@dataclasses.dataclass
class Survey:
    busy: list[str]                 # why each blocking peer blocks
    waiting: dict[str, float]       # peer -> when its ticket joined the queue
    off: list[str]                  # off and not updating: left to the capacity floor
    excluded: list[str]             # unreachable long enough to stop holding the turn
    notes: list[str]                # why each excluded peer is excluded
    unread: list[str] = dataclasses.field(default_factory=list)  # blocking peers this host cannot read
    away: list[str] = dataclasses.field(default_factory=list)    # declared away and unreadable
    away_notes: list[str] = dataclasses.field(default_factory=list)
    stale_away: list[str] = dataclasses.field(default_factory=list)  # declared away, readable


def peers_away(cfg: Config) -> dict[str, dict]:
    """Peers declared out of the fleet on this host. A missing or malformed
    file declares nothing, so every peer is held to the normal reads."""
    value = _read_json(cfg.state_dir / PEER_AWAY_NAME) or {}
    return {peer: row for peer, row in value.items()
            if isinstance(peer, str) and isinstance(row, dict)
            and isinstance(row.get("reason"), str) and row["reason"].strip()}


def declare_away(cfg: Config, host: str, reason: str | None, now: float) -> None:
    """Record (reason) or clear (None) one peer's away declaration."""
    current = _read_json(cfg.state_dir / PEER_AWAY_NAME) or {}
    if reason is None:
        current.pop(host, None)
    else:
        current[host] = {"reason": reason, "since": _iso(now)}
    if current:
        _write_json(cfg.state_dir / PEER_AWAY_NAME, current)
    else:
        (cfg.state_dir / PEER_AWAY_NAME).unlink(missing_ok=True)


def peer_streaks(cfg: Config) -> dict[str, dict]:
    """This host's record of peers whose pool status it could not read."""
    value = _read_json(cfg.state_dir / PEER_UNREADABLE_NAME) or {}
    return {peer: row for peer, row in value.items() if isinstance(row, dict)
            and isinstance(row.get("since"), (int, float)) and isinstance(row.get("reads"), int)}


def survey_peers(cfg: Config, sys_: System, me: str, *, record: bool = False) -> Survey:
    """Read every other published host once.

    An off peer neither blocks nor holds a place in the queue: it cannot take
    a turn while it is off, and yielding to it would stall the fleet the same
    way refusing on it did.

    An unreachable peer blocks, except that one dark long enough stops holding
    the turn (`excluded`), when all of these hold, so two hosts never go out
    at once:
    - this host's own streak: PEER_UNREACHABLE_MIN_READS consecutive
      unreadable reads over at least PEER_UNREACHABLE_EXCLUDE_SECONDS; any
      readable read, whatever it shows, ends the streak;
    - quorum: this host reads more than half the published fleet, counting
      itself, so a host cut off from the rest excludes nobody and the two
      halves of an even split cannot both proceed;
    - unanimity: at least one peer is readable, and every readable peer's own
      read of X in the last PEER_UNREACHABLE_FRESH_SECONDS failed too. One
      peer that can still reach X means X is alive and may be updating.
    A host that flaps readable/unreadable never qualifies and keeps blocking;
    STARVED_AFTER_SECONDS reports that. A host that cannot read a peer
    (`unread`) keeps its place privately, and the same bound runs on it.
    `record` persists the streaks and emits the transition events; a plan
    reads them without writing.

    A peer declared away on this host (PEER_AWAY_NAME) that cannot be read is
    `away`: it neither blocks nor holds a place, and the capacity floor counts
    it as serving nothing. Its streak is still recorded, since other hosts
    corroborate from it. A declared peer that can be read is surveyed as
    usual and named in `stale_away`.
    """
    import host_off  # noqa: PLC0415 - sibling module; owns the event log format
    now = sys_.now()
    infos = {peer: read_peer(cfg, sys_, peer, target)
             for peer, target in published_peers(cfg, sys_).items() if peer != me}
    prior = peer_streaks(cfg)
    streaks: dict[str, dict] = {}
    for peer, info in infos.items():
        was = prior.get(peer)
        if info["readable"]:
            if record and was and was.get("excluded"):
                host_off.event(cfg.state_dir, "peer_unreachable_rejoined",
                               f"peer {peer} is readable again after {int(now - was['since'])}s dark",
                               {"peer": peer, "dark_for_s": int(now - was["since"])}, now=now)
            continue
        streaks[peer] = {"since": was["since"] if was else now,
                         "reads": (was["reads"] if was else 0) + 1, "last": now,
                         "excluded": bool(was and was.get("excluded"))}
    readable = sorted(peer for peer, info in infos.items() if info["readable"])
    fleet = len(infos) + 1
    quorum = 1 + len(readable) > fleet / 2
    excluded: list[str] = []
    notes: list[str] = []
    for peer, streak in sorted(streaks.items()):
        dark = now - streak["since"]
        corroborated_by = []
        for other in readable:
            report = (infos[other]["unreadable"] or {}).get(peer)
            clock = infos[other]["clock"]
            last = report.get("last") if isinstance(report, dict) else None
            if (clock is not None and isinstance(last, (int, float))
                    and 0 <= clock - last <= PEER_UNREACHABLE_FRESH_SECONDS):
                corroborated_by.append(other)
        unanimous = bool(readable) and corroborated_by == readable
        qualifies = (streak["reads"] >= PEER_UNREACHABLE_MIN_READS
                     and dark >= PEER_UNREACHABLE_EXCLUDE_SECONDS)
        if not (qualifies and quorum and unanimous):
            streak["excluded"] = False
            continue
        excluded.append(peer)
        note = (f"{peer} unreadable since {_iso(streak['since'])} ({streak['reads']} reads; "
                f"also dark to {', '.join(corroborated_by)}; {1 + len(readable)}/{fleet} read)")
        notes.append(note)
        if record and not streak["excluded"]:
            host_off.event(cfg.state_dir, "peer_unreachable_excluded",
                           f"peer {note}: it no longer holds the update turn",
                           {"peer": peer, "since": _iso(streak["since"]), "reads": streak["reads"],
                            "corroborated_by": corroborated_by,
                            "readable": 1 + len(readable), "fleet": fleet}, now=now)
        streak["excluded"] = True
    if record:
        _write_json(cfg.state_dir / PEER_UNREADABLE_NAME, streaks)
    busy: list[str] = []
    waiting: dict[str, float] = {}
    off: list[str] = []
    unread: list[str] = []
    declared = peers_away(cfg)
    away: list[str] = []
    away_notes: list[str] = []
    stale_away: list[str] = []
    for peer, info in infos.items():
        if peer in excluded:
            continue
        if peer in declared:
            if not info["readable"]:
                away.append(peer)
                row = declared[peer]
                away_notes.append(f"{peer} declared away since {row.get('since', '?')}: "
                                  f"{str(row['reason'])[:120]}")
                continue
            stale_away.append(peer)
        if info["busy"]:
            busy.append(info["evidence"])
            # Either SSH read failed on this host's route: pool status, or the
            # marker read after it (no clock). A marker that every host reads
            # but that does not parse is the peer's state, not this route's.
            if not info["readable"] or info["clock"] is None:
                unread.append(peer)
        elif info.get("off"):
            off.append(peer)
            continue
        if info["since"] is not None:
            waiting[peer] = info["since"]
    return Survey(busy, waiting, off, excluded, notes, sorted(unread),
                  sorted(away), away_notes, sorted(stale_away))


def queue_ahead(me: str, my_since: float, waiting: dict[str, float]) -> list[str]:
    """Peers whose tickets joined the queue before this host's, and so go first.

    Without an order, the host whose stagger comes first in the window won
    every contended turn: m3 was refused at every attempt for hours while a
    peer updated. The order is the tickets' recorded `since`, earliest first,
    ties to the lower id: a total order every host computes identically from
    the same tickets. Comparing waits measured during each host's survey made
    the order depend on when the survey ran: on 2026-10-02 m3 held the
    earliest ticket but surveyed after a 10 min checkout, measured itself
    short, and yielded to m5 while m5 yielded back, so no host updated.
    """
    return [f"{peer} (waiting since {_iso(since)})"
            for peer, since in sorted(waiting.items(), key=lambda item: (item[1], item[0]))
            if (since, peer) < (my_since, me)]


# Where a host that stepped aside keeps its place. Peers read only
# waiting.json, so a place kept here holds no turn.
STEPPED_ASIDE_NAME = "waiting-aside.json"


def waiting_ticket(cfg: Config) -> dict | None:
    """This host's place in the queue, published (waiting.json) or kept
    privately while it steps aside."""
    for name in ("waiting.json", STEPPED_ASIDE_NAME):
        value = _read_json(cfg.state_dir / name)
        if isinstance(value, dict):
            return value
    return None


def _place(cfg: Config, me: str, target: str, reason: str, now: float) -> dict:
    ticket = waiting_ticket(cfg) or {}
    since = ticket.get("since") if isinstance(ticket.get("since"), (int, float)) else now
    return {"host_id": me, "target": target, "since": since, "ts": now, "reason": reason[:300],
            "starved_evented": ticket.get("starved_evented"), "issue": ticket.get("issue"),
            "issue_body": ticket.get("issue_body")}


def note_waiting(cfg: Config, me: str, target: str, reason: str, now: float) -> dict:
    """Keep this host's place in the queue: `since` survives new targets."""
    ticket = _place(cfg, me, target, reason, now)
    _write_json(cfg.state_dir / "waiting.json", ticket)
    (cfg.state_dir / STEPPED_ASIDE_NAME).unlink(missing_ok=True)
    return ticket


def step_aside(cfg: Config, me: str, target: str, reason: str, now: float) -> dict:
    """Withdraw this host's published ticket and keep its place privately.

    A refreshed ticket from a host the capacity floor refuses held the turn
    while that host could never take it: on 2026-11-04 m5studio, the last
    host whose fleet was ready, refused on its peers' disk pressure, and
    m1, m3 and m5 yielded to its ticket for hours. The place (`since`) is
    kept, and is published again by the first run that can take a turn.
    """
    ticket = _place(cfg, me, target, reason, now)
    ticket["stepped_aside"] = True
    _write_json(cfg.state_dir / STEPPED_ASIDE_NAME, ticket)
    (cfg.state_dir / "waiting.json").unlink(missing_ok=True)
    return ticket


PENDING_FIX_NAME = "pending-fix.json"


def clear_waiting(cfg: Config, now: float | None = None) -> None:
    """This host has its turn: leave the queue, and finish its starvation issue.

    The fix time is recorded first (pending-fix.json), then the ticket goes.
    The issue's marker is PATCHed with fixed_at and only then is the issue
    closed; a failed PATCH or close is retried on the next run, so a transient
    API error never leaves a closed issue whose marker says fixed_at null.
    """
    ticket = waiting_ticket(cfg) or {}
    if ticket.get("issue"):
        fixed_at = _iso(time.time() if now is None else now)
        body = ticket.get("issue_body")
        try:
            fixed_body = tartci_incident.fixed(body, fixed_at) if isinstance(body, str) and body else None
        except ValueError:
            fixed_body = None
        pending = _pending_fixes(cfg)
        pending.append({"issue": str(ticket["issue"]), "issue_body": fixed_body,
                        "fixed_at": fixed_at, "patched": fixed_body is None})
        _write_json(cfg.state_dir / PENDING_FIX_NAME, {"fixes": pending})
    (cfg.state_dir / "waiting.json").unlink(missing_ok=True)
    (cfg.state_dir / STEPPED_ASIDE_NAME).unlink(missing_ok=True)
    finish_pending_fixes(cfg)


def _pending_fixes(cfg: Config) -> list[dict]:
    value = _read_json(cfg.state_dir / PENDING_FIX_NAME)
    fixes = value.get("fixes") if isinstance(value, dict) else None
    return [fix for fix in fixes if isinstance(fix, dict) and fix.get("issue")] \
        if isinstance(fixes, list) else []


# GitHub answers 404 for an issue that no longer exists (or that the App can
# no longer see) and 410 for a deleted one. Neither changes on a retry.
_ISSUE_GONE = re.compile(r"HTTP 40[4]|HTTP 410|\"status\"\s*:\s*\"?(?:404|410)\b|\b(?:Not Found|was deleted)\b")


def _issue_gone(text: str) -> bool:
    return bool(_ISSUE_GONE.search(text or ""))


def finish_pending_fixes(cfg: Config) -> bool:
    """PATCH each recorded fix time into its issue's marker, then close the
    issue. Whatever fails stays recorded for the next run, except an issue
    GitHub says is gone (404 or 410): that is dropped and logged once, since
    no retry can reach it. True when none is left."""
    pending = _pending_fixes(cfg)
    if not pending:
        return True
    import host_off  # noqa: PLC0415 - sibling module; owns the issue helpers
    left = []
    for fix in pending:
        step, rc, text = "", 0, ""
        if not fix.get("patched"):
            step = "patch"
            rc, text = host_off._patch_issue_body(fix["issue"], str(fix["issue_body"]))
            if rc == 0:
                fix["patched"] = True
        if rc == 0:
            step = "close"
            rc, text = host_off._close_issue(fix["issue"])
        if rc == 0:
            continue
        fix["error"] = f"{step}: {text}"[:300]
        if _issue_gone(text):
            print(f"self-update: starvation issue #{fix['issue']} is gone ({fix['error']}); "
                  f"dropping its fix time {fix.get('fixed_at')}")
            host_off.event(cfg.state_dir, "self_update_issue_gone",
                           f"starvation issue #{fix['issue']} is gone; fix time not recorded",
                           {"issue": fix["issue"], "fixed_at": fix.get("fixed_at"),
                            "error": fix["error"]})
            continue
        print(f"self-update: starvation issue #{fix['issue']}: "
              + ("fixed_at not recorded" if step == "patch" else "not closed")
              + f" ({fix['error']}); retrying next run")
        left.append(fix)
    path = cfg.state_dir / PENDING_FIX_NAME
    if left:
        _write_json(path, {"fixes": left})
    else:
        path.unlink(missing_ok=True)
    return not left


def _turn_holder(reason: str) -> tuple[str, str]:
    """(cause, the peers named) from the reason a deferral recorded."""
    text = reason or ""
    if text.startswith("yielding the update turn to a host that has waited longer: "):
        return "waited_longer", text.split(": ", 1)[1]
    if text.startswith("another fleet host is not serving normally: "):
        evidence = text.split(": ", 1)[1]
        dark = any(word in evidence.lower() for word in ("unreadable", "unreachable"))
        return ("dark" if dark else "busy"), evidence
    if text.startswith("peer announced first") or text.startswith("peer changed after announcing"):
        return "announced", text.split(": ", 1)[1] if ": " in text else text
    return "unknown", text


def starvation_body(cfg: Config, me: str, ticket: dict, waited: float, reason: str,
                    now: float) -> str:
    """What happened, the evidence, the likely cause, the exact fix, whether it
    is safe to apply unattended, and how to verify: one issue a reader can act
    on without opening a host."""
    cause, named = _turn_holder(reason)
    since = _iso(float(ticket["since"]))
    demand = ticket.get("demand") or []
    dark = _read_json(cfg.state_dir / PEER_UNREADABLE_NAME) or {}
    if demand:
        bound = (f"while gate jobs it serves were queued. The bound with queued gate demand "
                 f"is {STARVED_AFTER_SECONDS // 3600} h: one hour past the "
                 f"{PEER_UNREACHABLE_EXCLUDE_SECONDS // 3600} h after which a dark peer stops "
                 "holding the turn.")
    else:
        bound = (f"with no queued gate demand read for it"
                 f"{' (the demand read failed)' if ticket.get('demand_error') else ''}. "
                 f"The bound without demand is {STARVED_FALLBACK_SECONDS // 3600} h.")
    lines = [
        f"**What happened.** {me} has had no tartci self-update turn for "
        f"{waited / 3600:.1f} h (in the update queue since {since}), {bound}",
        "",
        "**Evidence.**",
        f"- Deferral reason: {reason[:300]}",
        f"- Waiting ticket: since {since}, target {str(ticket.get('target') or '')[:12]}",
    ]
    for job in demand[:5]:
        lines.append(f"- Queued gate job {job.get('id')} ({job.get('repo')} "
                     f"{job.get('workflow')}: {job.get('name')}) since {job.get('created_at')}")
    if len(demand) > 5:
        lines.append(f"- ...and {len(demand) - 5} more queued gate jobs")
    if ticket.get("demand_error"):
        lines.append(f"- Gate demand read failed: {str(ticket['demand_error'])[:200]}")
    for peer, streak in sorted(dark.items()) if isinstance(dark, dict) else []:
        if isinstance(streak, dict) and isinstance(streak.get("since"), (int, float)):
            lines.append(f"- {peer} unreadable since {_iso(float(streak['since']))} "
                         f"({streak.get('reads')} reads; excluded: {bool(streak.get('excluded'))})")
    lines += ["", "**Likely cause and fix.**"]
    aside = bool(ticket.get("stepped_aside"))
    if aside:
        # defer(aside=True): this host could not read a peer over its own route.
        lines += [
            f"{me} cannot read a peer over its own route ({named[:200]}), so it cannot take a "
            "turn. It stepped aside: peers that read every host take their turns meanwhile, "
            "and its place is kept. A peer that the other hosts still read is never "
            "excluded automatically, so this lasts until the route is back.",
            f"- On {me}: `ssh <peer> true` for each peer named above, and the fleet-ssh "
            "route checks (`<peer>-lan`, `<peer>-wifi`) to find the broken route.",
            "- Safe to auto-apply: no; fix the route, then the next scheduled attempt goes.",
        ]
    elif cause == "dark":
        lines += [
            f"A peer this host cannot read holds the turn ({named[:200]}). It stops holding "
            f"it automatically once it has been dark for {PEER_UNREACHABLE_EXCLUDE_SECONDS // 3600} h, "
            "read unreadable by every readable peer.",
            "- Check the dark host at the machine: `tartci pool status`.",
            f"- To update {me} now instead, on {me}: `tartci fleet-macos self-update --plan`, "
            "then `tartci fleet-macos self-update --apply`.",
            "- Safe to auto-apply: no. The automatic exclusion already runs; a manual "
            "update takes this host out of service.",
        ]
    elif cause == "busy":
        lines += [
            f"A peer is not serving normally ({named[:200]}), so this host will not drain too.",
            "- On that peer: `tartci pool status`, and let its update or drain finish.",
            "- Safe to auto-apply: no; wait for the peer, or fix it by hand.",
        ]
    elif cause == "waited_longer":
        lines += [
            f"{named[:200]} joined the update queue first and goes first.",
            "- On that host: `tartci fleet-macos self-update --plan` shows why it has not "
            "updated. If its ticket is stale, move it aside there: "
            "`mv ~/.tartci/state/self-update/waiting.json ~/.tartci/state/self-update/waiting.json.aside` "
            "(it rejoins at the back on its next attempt).",
            "- Safe to auto-apply: no; moving a ticket changes the queue order.",
        ]
    else:
        lines += [
            f"A peer holds the turn ({named[:200]}).",
            "- On every host: `tartci pool status`.",
            "- Safe to auto-apply: no.",
        ]
    lines += [
        "",
        (f"**Verify.** On {me}, `tartci fleet-macos self-update --plan` passes its peers "
         "step. This issue records the fix time on its marker and closes itself when the "
         "host gets its turn." if aside else
         f"**Verify.** On {me}, `tartci fleet-macos self-update --plan` takes the turn, or "
         "`~/.tartci/state/self-update/waiting.json` is gone. This issue records the fix "
         "time on its marker and closes itself when the host gets its turn."),
    ]
    marker = tartci_incident.marker(me, "self_update_starved", since, _iso(now))
    return tartci_incident.with_marker("\n".join(lines), marker)


def starvation_issue(cfg: Config, me: str, ticket: dict, waited: float, reason: str,
                     now: float | None = None) -> None:
    """Once per episode, a GitHub issue: the event log alone was read by nobody.

    During the 2026-10-01 stall three hosts crossed the bound and wrote
    self_update_starved, and nobody saw it for hours. Best effort, like
    host_off: a failure is recorded on the ticket and retried next run.
    """
    if ticket.get("issue") or os.environ.get("TARTCI_SELF_UPDATE_ISSUE", "1") == "0":
        return
    import host_off  # noqa: PLC0415 - sibling module; owns the issue helpers
    now = time.time() if now is None else now
    title = (f"[tartci] {me} self-update starved for {waited / 3600:.1f} h "
             f"since {_iso(float(ticket['since']))}")
    body = starvation_body(cfg, me, ticket, waited, reason, now)
    rc, text = host_off._open_issue(title, body)
    if rc == 0 and text.strip().isdigit():
        ticket["issue"] = text.strip()
        ticket["issue_body"] = body
    else:
        ticket["issue_error"] = text[:300]


def clip_refusal(text: str, head: int = 200, tail: int = 500) -> str:
    """A refusal kept to its start and its end: the reason is the last lines.

    m3's receipts clipped `pool off --plan` after 300 characters, inside the
    list of agents it would stop, so the capacity message that followed was
    never recorded.
    """
    if len(text) <= head + tail:
        return text
    return f"{text[:head]} [...] {text[-tail:]}"


def mid_job_lanes(plan_text: str) -> list[str]:
    """The `lane: state, detail` rows under `mid-job lanes:` in `pool off --plan`."""
    rows: list[str] = []
    inside = False
    for line in plan_text.splitlines():
        if line.strip() == "mid-job lanes:":
            inside = True
            continue
        if inside:
            if not line.startswith("    ") or ":" not in line:
                break
            rows.append(line.strip()[:300])
    return rows


_UNKNOWN_HEARTBEAT_PHASE = re.compile(r"unrecognised heartbeat phase ['\"]([^'\"]+)['\"]")


def wait_idle_rows(rows: list[str]) -> tuple[list[str], list[str]]:
    """Split plan rows into genuinely busy rows and unknown phase rows.

    ``pool off --plan`` historically rendered every unknown heartbeat as a
    mid-job row. Linux's ``pool-off`` is an intentional idle state, so use the
    shared vocabulary before deciding whether the drain must keep waiting.
    """
    busy: list[str] = []
    unknown: list[str] = []
    for row in rows:
        match = _UNKNOWN_HEARTBEAT_PHASE.search(row)
        if not match:
            busy.append(row)
            continue
        phase = match.group(1)
        classification = heartbeat_phases.classify(phase)
        if classification in (heartbeat_phases.IDLE, heartbeat_phases.TERMINAL):
            continue
        if classification is None:
            unknown.append(phase)
        else:
            busy.append(row)
    return busy, unknown


def launcher_ack_path(cfg: Config) -> Path:
    return cfg.home / ".config" / "tartci" / "launcher-change-ack"


def launcher_change_refusal(cfg: Config, target: str, installed: str,
                            refresh: bool) -> str | None:
    """Why this update must not replace the sealed launcher yet, or None.

    The launcher bundle seals the support tree and its commit, so every update
    to a new commit replaces TartCILauncher.app, and replacing it can reset
    its Removable Volumes consent. On a host whose Tart store is on an
    external volume the helper's open() then blocks and every lane stops. The
    update proceeds only once that exact target commit is acknowledged, in
    launcher-change-ack by an operator or automatically (auto_acknowledge);
    the bundle digest cannot be the key: each build is re-signed with a new
    timestamp. Checked before any drain.
    """
    if launch_helper(cfg) is None or refresh or target == installed:
        return None
    try:
        acknowledged = launcher_ack_path(cfg).read_text().strip()
    except OSError:
        acknowledged = ""
    if acknowledged == target:
        return None
    return (f"launcher change needs consent: {installed[:12]} -> {target[:12]} replaces "
            "TartCI Launcher, which can reset its Removable Volumes consent; acknowledge "
            f"with: echo {target} > {launcher_ack_path(cfg)}")


def planned_layout(cfg: Config) -> str | None:
    """The launcher layout the installer will write ("v1"/"v2"), None on a host
    without a launch helper. Refuses with the installer's own finding (an
    untrusted opt-in file, a v2 host whose opt-in is gone) before any drain."""
    if launch_helper(cfg) is None:
        return None
    import launcher_layout  # noqa: PLC0415 - sibling module; owns the layout rules
    try:
        return launcher_layout.decide(cfg.home,
                                      launcher_layout.read_receipt(cfg.install_receipt),
                                      app=_helper_app(cfg))
    except launcher_layout.LayoutError as exc:
        raise Refused(f"launcher layout: {exc}") from exc


@dataclasses.dataclass
class LauncherChange:
    """Whether a v2 turn replaces the stable app, and why (B1).

    The app is keyed on what it is made of (the inputs digest of main.swift,
    Info.plist and policy.json), who signs it and for which team. A turn that
    leaves all three equal installs no new app, so its Removable Volumes grant
    stands; any difference, or a move from v1, is a launcher change.
    """
    live_layout: str | None
    live_inputs: str | None
    target_inputs: str
    live_identity: str
    identity: str
    live_team: str | None
    team: str

    @property
    def differs(self) -> list[str]:
        out = []
        if self.live_layout != "v2":
            out.append(f"layout {self.live_layout or 'none'} -> v2")
        if self.live_inputs != self.target_inputs:
            out.append(f"inputs {str(self.live_inputs)[:12]} -> {self.target_inputs[:12]}")
        if self.live_identity != self.identity:
            out.append(f"identity {self.live_identity[:12]} -> {self.identity[:12]}")
        if self.live_team != self.team:
            out.append(f"team {self.live_team} -> {self.team}")
        return out

    @property
    def changed(self) -> bool:
        return bool(self.differs)

    @property
    def ack(self) -> str:
        return f"v2 inputs={self.target_inputs} identity={self.identity} team={self.team}"

    def describe(self) -> str:
        if not self.changed:
            return ("launcher v2: no launcher change (inputs, signing identity and team equal "
                    "the live app's); the app stays in place")
        return "launcher v2: launcher change (" + "; ".join(self.differs) + ")"


def choose_signer(sys_: System, home: Path, live_identity: str) -> str:
    """The identity a v2 turn signs with: the live app's own certificate while
    the dedicated keychain still holds it, else the keychain's one Developer ID
    Application identity (a rotated certificate, so a launcher change)."""
    keychain = signing_keychain(home)
    result = sys_.run(["security", "find-identity", "-v", "-p", "codesigning",
                       *([keychain] if keychain else [])])
    found = re.findall(r'\b([0-9A-F]{40})\b "Developer ID Application', result.out or "")
    if live_identity in found:
        return live_identity
    if len(set(found)) == 1:
        return found[0]
    raise Refused(f"the dedicated signing keychain holds {len(set(found))} Developer ID "
                  f"Application identities and not the live launcher's {live_identity}; "
                  "keep exactly one there (`pulp ship doctor`)")


def certificate_team(sys_: System, home: Path, identity: str) -> str | None:
    """The Team ID in the dedicated keychain's Developer ID Application
    certificate `identity` ("Developer ID Application: Name (TEAMID)")."""
    keychain = signing_keychain(home)
    result = sys_.run(["security", "find-identity", "-v", "-p", "codesigning",
                       *([keychain] if keychain else [])])
    match = re.search(rf'\b{re.escape(identity)}\b "Developer ID Application: [^"]*\(([A-Z0-9]{{10}})\)"',
                      result.out or "")
    return match.group(1) if match else None


def v2_launcher_change(cfg: Config, sys_: System, helper: dict, profile: Path,
                       identity: str, live_identity: str) -> LauncherChange:
    """Measure, before any drain, whether this v2 turn needs a new app."""
    resources = Path(helper["path"]) / "Contents" / "Resources"
    digest = sys_.run(["python3", "-c",
                       "import sys, tomllib; sys.path.insert(0, 'scripts'); "
                       "import macos_launcher_identity as m; "
                       "print(m.source_inputs_digest('.', tomllib.loads(open(sys.argv[1]).read())))",
                       str(profile)], cwd=str(cfg.checkout))
    target_inputs = digest.out.strip()
    if digest.rc != 0 or not re.fullmatch(r"[0-9a-f]{64}", target_inputs):
        raise Refused(f"cannot measure the target's launcher inputs: {digest.text[:300]}")
    detail = sys_.run(["codesign", "-d", "--verbose=2", helper["path"]])
    team = re.search(r"^TeamIdentifier=(\S+)$", detail.text or "", re.MULTILINE)
    return LauncherChange(
        live_layout=installed_layout(cfg),
        live_inputs=(_read_json(resources / "inputs.json") or {}).get("sha256"),
        target_inputs=target_inputs, live_identity=live_identity, identity=identity,
        live_team=team.group(1) if team else None,
        team=signing_team(sys_, cfg.home, identity, str(helper.get("team_id"))))


def signing_team(sys_: System, home: Path, identity: str, profile_team: str) -> str:
    """The team the new app would carry: the signing certificate's own Team
    ID, which must be the profile's launch_helper.team_id (the policy pins it)."""
    team = certificate_team(sys_, home, identity)
    if team != profile_team:
        raise Refused(f"the signing certificate {identity} is for team {team or 'unknown'}, not "
                      f"the profile's launch_helper.team_id {profile_team}; a launcher signed by it "
                      "would fail its own policy. Fix the keychain (`pulp ship doctor`) or the profile")
    return team


def v2_ack_refusal(cfg: Config, change: LauncherChange) -> str | None:
    """Why a v2 launcher change may not go ahead yet, or None: the operator
    acknowledges exactly this inputs digest, signing identity and team."""
    if not change.changed:
        return None
    try:
        acknowledged = launcher_ack_path(cfg).read_text().strip()
    except OSError:
        acknowledged = ""
    if acknowledged == change.ack:
        return None
    return (f"launcher change needs consent ({'; '.join(change.differs)}): a new TartCI "
            "Launcher can reset its Removable Volumes consent; acknowledge with: "
            f"echo '{change.ack}' > {launcher_ack_path(cfg)}")


LAUNCHER_AUTO_APPLY_NAME = "launcher-auto-apply.json"
REMOVABLE_VOLUMES_GRANT = ("grant Removable Volumes to TartCI Launcher (System Settings > "
                           "Privacy & Security > Files and Folders)")


def bundle_team(sys_: System, path: str | Path) -> str | None:
    """The TeamIdentifier `codesign -dv` reports for a signed bundle."""
    detail = sys_.run(["codesign", "-d", "--verbose=2", str(path)])
    match = re.search(r"^TeamIdentifier=(\S+)$", detail.text or "", re.MULTILINE)
    return match.group(1) if match and match.group(1) != "not" else None


def launcher_auto_apply_hold(cfg: Config) -> dict | None:
    """The target whose automatic launcher change failed, with why and how to
    take it by hand; None when nothing is held."""
    value = _read_json(cfg.state_dir / LAUNCHER_AUTO_APPLY_NAME)
    return value if isinstance(value, dict) and value.get("target") else None


def hold_launcher_auto_apply(cfg: Config, sys_: System, target: str, outcome: str,
                             detail: str, ack: str) -> None:
    """Never auto-acknowledge `target` again: the next attempt at it waits for
    launcher-change-ack, and a new target is tried automatically once."""
    _write_json(cfg.state_dir / LAUNCHER_AUTO_APPLY_NAME, {
        "target": target, "outcome": outcome, "at": _iso(sys_.now()), "detail": detail[:500],
        "acknowledge": f"echo '{ack}' > {launcher_ack_path(cfg)}"})


def launcher_auto_ack_refusal(cfg: Config, sys_: System, target: str,
                              refresh: str | None) -> str | None:
    """Why this launcher change may not be acknowledged automatically, or None.

    Daniel approved acknowledging routine launcher changes (2026-10-27): a
    target on tartci main, signed for the installed app's team (checked by
    the callers), not one whose automatic apply already failed here.
    """
    if not cfg.launcher_auto_apply:
        return f"launcher auto-apply is off ([launcher] auto_apply = false in {cfg.settings})"
    if refresh:
        return "a same-generation refresh (" + refresh[:120] + ") is acknowledged by a person"
    held = launcher_auto_apply_hold(cfg)
    if held and held.get("target") == target:
        return (f"the automatic apply of {target[:12]} already failed here "
                f"({held.get('outcome')} at {held.get('at')}); held until the target changes")
    on_main = sys_.run(["git", "-C", str(cfg.checkout), "merge-base", "--is-ancestor",
                        target, "origin/main"])
    if on_main.rc != 0:
        return f"{target[:12]} is not on tartci origin/main"
    return None


def auto_acknowledge(cfg: Config, sys_: System, receipt: Receipt, target: str,
                     refresh: str | None, *, key: str, team: str | None, live_bundle: str,
                     live_team: str | None = None, why_not: str | None = None) -> bool:
    """Acknowledge this launcher change in the receipt instead of
    launcher-change-ack when launcher_auto_ack_refusal allows it and the new
    app keeps the installed Team ID. `team` None means the build decides
    (verify_auto_ack_team); a v1 launcher is signed by the live identity."""
    why_not = why_not or launcher_auto_ack_refusal(cfg, sys_, target, refresh)
    if why_not is None and live_team is None:
        live_team = bundle_team(sys_, live_bundle)
    if why_not is None and live_team is None:
        why_not = "the installed launcher's Team ID is unreadable"
    if why_not is None and team is not None and team != live_team:
        why_not = f"the new launcher is for team {team}, the installed one for {live_team}"
    if why_not is not None:
        receipt.value["launcher_ack"] = {"mode": "manual", "auto_refused": why_not}
        receipt.step("launcher-ack", f"not acknowledged automatically: {why_not}", ok=False)
        return False
    receipt.value["launcher_ack"] = {
        "mode": "automatic", "target": target, "key": key, "at": _iso(sys_.now()),
        "reason": "target is on tartci main and the new launcher keeps the installed Team ID",
        "team_id": team, "installed_team_id": live_team}
    receipt.step("launcher-ack", f"acknowledged automatically: {target[:12]} is on tartci main; "
                 f"team {team or '(checked on the built bundle)'} = installed {live_team}")
    return True


def verify_auto_ack_team(cfg: Config, sys_: System, receipt: Receipt, bundle: Path,
                         live_team: str | None) -> None:
    """Before any drain: the built launcher verifies and carries the installed
    app's TeamIdentifier, or the change waits for a person and this target is
    held."""
    ack = receipt.value["launcher_ack"]
    check = sys_.run(["codesign", "--verify", "--strict", str(bundle)])
    team = bundle_team(sys_, bundle) if check.rc == 0 else None
    ack["team_id"] = team
    if check.rc == 0 and team is not None and team == live_team:
        receipt.step("launcher-ack-team", f"built launcher verifies, team {team} = installed")
        return
    why = (f"codesign --verify failed: {check.text[:200]}" if check.rc != 0 else
           f"the built launcher is for team {team or 'unknown'}, the installed one for {live_team}")
    ack.update(mode="manual", auto_refused=why)
    receipt.step("launcher-ack-team", why, ok=False)
    hold_launcher_auto_apply(cfg, sys_, str(ack["target"]), "team_mismatch", why, str(ack["key"]))
    raise Refused(f"launcher change not acknowledged automatically: {why}; refused before drain, "
                  f"the host keeps serving; acknowledge with: echo '{ack['key']}' > "
                  f"{launcher_ack_path(cfg)}")


def launcher_auto_apply_line(state_dir: Path) -> str | None:
    """For status: an automatic launcher change rolled back for lost consent
    and the last attempt is still that one."""
    held = _read_json(state_dir / LAUNCHER_AUTO_APPLY_NAME) or {}
    last = _read_json(state_dir / "last.json") or {}
    if (not held or held.get("outcome") != "probe_failed"
            or last.get("target") != held.get("target") or last.get("status") == "succeeded"):
        return None
    return (f"self-update: LAUNCHER CONSENT LOST for {str(held['target'])[:12]} at "
            f"{held.get('at')}: {REMOVABLE_VOLUMES_GRANT} once it installs; install it with: "
            f"{held.get('acknowledge')} (auto-apply rolled back and holds this target)")


def launcher_consent_alert(cfg: Config, me: str, target: str, installed: str,
                           refusal: str | None, now: float) -> None:
    """One issue while a launcher change waits for consent; it closes once the
    change is acknowledged or no longer needed. Best effort: never raises."""
    if os.environ.get("TARTCI_SELF_UPDATE_ISSUE", "1") == "0":
        return
    try:
        import host_off  # noqa: PLC0415 - sibling module; owns the issue helpers
        path = cfg.state_dir / "launcher-consent-alert.json"
        since = (host_off._read_json(path) or {}).get("since") or _iso(now)
        ack = launcher_ack_path(cfg)

        def render() -> tuple[str, str]:
            body = "\n".join([
                "## What happened",
                f"`{me}`'s self-update to `{target[:12]}` would replace TartCI Launcher "
                f"(installed from `{installed[:12]}`). It refused before draining: the host "
                "is still serving on the installed generation.", "",
                "## Evidence",
                f"- `{ack}` does not name `{target}`",
                "- the self-update receipt's `refused` step quotes this refusal", "",
                "## Likely cause",
                "Every TartCI commit seals a new launcher bundle. Replacing the bundle can "
                "reset its per-app Removable Volumes consent; this host's Tart store is on "
                "an external volume, so without that consent the helper blocks in open() "
                "and no lane starts.", "",
                "## Fix", "```sh",
                "# 1. allow this one update to replace the launcher",
                f"echo {target} > {ack}",
                "# 2. right after it installs: grant Removable Volumes to TartCI Launcher",
                "#    System Settings > Privacy & Security > Files and Folders >",
                "#    TartCI Launcher > Removable Volumes (on)",
                "```", "",
                "## Safe to auto-apply",
                "No. The consent is a person's decision in System Settings.", "",
                "## How to verify",
                "The next self-update passes this gate and installs; `tartci pool on` then "
                "passes the launch-helper volume probe. This issue closes itself.",
            ])
            title = (f"[tartci] {me}: grant Removable Volumes to TartCI Launcher before "
                     f"self-update installs {target[:12]}")
            marker = tartci_incident.marker(me, "launcher_consent_needed", since, since)
            return title, tartci_incident.with_marker(body, marker)

        host_off.episode_alert(
            path, active=refusal is not None, resolved=refusal is None,
            since=since if refusal is not None else None,
            raise_event=lambda: host_off.event(cfg.state_dir, "launcher_consent_needed",
                                               (refusal or "")[:300],
                                               {"target": target, "installed": installed}, now),
            render=render)
    except Exception as exc:  # noqa: BLE001 - an alert never fails the update
        print(f"self-update: launcher-consent alert failed: {type(exc).__name__}: {exc}", flush=True)


# pool on's readiness failure from macos_launcher_probe (any outcome: a denial
# exits at once, a blocked open() times out).
LAUNCH_PROBE_FAILED = re.compile(r"launch helper volume probe")
# The probe's own control write was slow too (macos_launcher_probe): the volume,
# not the launcher's consent, is the cause.
LAUNCH_PROBE_SLOW_VOLUME = re.compile(r"volume I/O slow")


def probe_slow_volume(probe: str) -> bool:
    return bool(LAUNCH_PROBE_SLOW_VOLUME.search(probe or ""))


# The probe calls a control write this slow a slow volume (macos_launcher_probe).
STORE_SLOW_MS = 1000.0
# How old a "healthy" storage-health record may be. Each idle lane rewrites
# it on every loop (runner.sh, TARTCI_VM_POLL, 20 s), but a lane mid-job does
# not, so twice that would refuse whenever every lane is busy. No lane
# having looked at the store for this long means the record says nothing
# about the store now.
STORAGE_HEALTH_MAX_AGE_SECONDS = 10 * 60


def previous_store_timeout(cfg: Config, current: Path | None = None) -> str | None:
    """When the most recent apply that actually ran a store write saw it
    time out: that receipt's name; None otherwise.

    Receipts that ran no write (a deferral, a pause, a rate limit, or the
    stale-record refusal this guards) are skipped, so the guard stays on
    until a write is seen to finish.
    """
    for path, value in reversed(_attempts(cfg.state_dir)):
        if path == current or value.get("mode") != "apply" or "store_write" not in value:
            continue
        return path.name if value["store_write"] == "timed_out" else None
    return None


def store_volume_slow(cfg: Config, sys_: System, *, write: bool = True,
                      receipt: Receipt | None = None) -> str | None:
    """Why the Tart store is not fit to change the launcher now, or None.

    m5studio, 2026-10-18: the store volume was slow, the NEW launcher's
    volume probe timed out after the install, and since a rollback replaces
    the launcher again the host was left OFF until a person turned it on.
    Before the drain, while nothing has changed and the host is still
    serving: the storage-health gate's record must say healthy (read from
    the home folder, so a quarantined or unknown store is never written
    to), then, unless `write` is False (a plan writes nothing), the same
    control write the probe makes, from a bounded child.

    A healthy record older than STORAGE_HEALTH_MAX_AGE_SECONDS is normal on
    a busy host (only a lane at its loop top rewrites it), so it does not
    refuse by itself; the write decides. It refuses only when the previous
    attempt's write timed out, so a wedged store is not written to again on
    the strength of an old record.
    """
    # tart_home from the INSTALLED profile: that is the store the running
    # launcher, and so the post-install volume probe, uses. A target profile
    # that moves tart_home is checked against the old store; the move itself
    # is checked when the new profile's lanes first run.
    try:
        store = (_toml(cfg.installed_profile).get("host") or {}).get("tart_home")
    except (OSError, ValueError):
        store = None
    if not isinstance(store, str) or not store:
        return None
    status, reason, checked_at = sys_.store_health(store)
    if status != "healthy":
        return f"storage health for {store} is {status}" + (f" ({reason})" if reason else "")
    try:
        checked = dt.datetime.strptime(checked_at, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return f"storage health for {store} is healthy but its record has no check time"
    age = sys_.now() - checked
    if age > STORAGE_HEALTH_MAX_AGE_SECONDS:
        timed_out = previous_store_timeout(cfg, receipt.path if receipt else None)
        if timed_out:
            return (f"storage health for {store} is stale: its healthy record is {age / 60:.0f} "
                    f"min old (checked {checked_at}; at most "
                    f"{STORAGE_HEALTH_MAX_AGE_SECONDS // 60} min), and the last store write "
                    f"timed out ({timed_out})")
    if not write:
        return None
    result = sys_.store_write(store)
    if receipt is not None:
        # What the write did, for the next attempt's previous_store_timeout.
        receipt.value["store_write"] = ("ms" if "ms" in result else
                                        "timed_out" if result.get("timed_out") else "error")
    if "ms" in result:
        if result["ms"] < STORE_SLOW_MS:
            return None
        return f"a small write to {store} took {result['ms']:.0f} ms"
    if result.get("timed_out"):
        return f"a small write to {store} did not finish within {result.get('timeout', 0):g}s"
    return f"a small write to {store} failed: {result.get('error', 'unknown')}"


def launcher_probe_alert(cfg: Config, me: str, target: str, probe: str, now: float,
                         rolled_back: str | None = None) -> None:
    """One issue when a new launcher's volume probe fails: the host is left
    OFF without a rollback, or, after an automatic acknowledgement, rolled
    back to `rolled_back`. Best effort: never raises."""
    if os.environ.get("TARTCI_SELF_UPDATE_ISSUE", "1") == "0":
        return
    try:
        import host_off  # noqa: PLC0415 - sibling module; owns the issue helpers
        path = cfg.state_dir / "launcher-probe-alert.json"
        since = _iso(now)

        def render() -> tuple[str, str]:
            if probe_slow_volume(probe):
                return render_slow()
            if rolled_back:
                return render_rolled_back()
            body = "\n".join([
                "## What happened",
                f"`{me}`'s self-update installed `{target[:12]}`, which replaced TartCI "
                "Launcher, and then `pool on` failed the launch-helper volume probe. "
                "Self-update STOPPED with the host OFF and did not roll back.", "",
                "## Evidence",
                f"- pool on: `{probe.strip()[:600]}`",
                "- the self-update receipt's `pool-on` and `failed` steps", "",
                "## Likely cause",
                "Replacing the launcher app reset its per-app Removable Volumes consent, so "
                "the helper blocks in open() on the external-volume Tart store. A rollback "
                "would replace the app again and reset the consent again, so none was done.",
                "",
                "## Fix", "```sh",
                "# 1. System Settings > Privacy & Security > Files and Folders >",
                "#    TartCI Launcher > Removable Volumes (on)",
                "# 2. then, on the host:",
                "tartci pool on",
                "```", "",
                "## Safe to auto-apply",
                "No. The consent is a person's decision in System Settings, and a rollback "
                "would undo it again.", "",
                "## How to verify",
                "`tartci pool on` passes the launch-helper volume probe and the lanes start. "
                "This issue closes after the next self-update that completes.",
            ])
            title = f"[tartci] {me} is OFF: grant Removable Volumes to TartCI Launcher, then pool on"
            marker = tartci_incident.marker(me, "launcher_probe_failed", since, since)
            return title, tartci_incident.with_marker(body, marker)

        def render_rolled_back() -> tuple[str, str]:
            held = launcher_auto_apply_hold(cfg) or {}
            body = "\n".join([
                "## What happened",
                f"`{me}`'s self-update acknowledged a new TartCI Launcher for `{target[:12]}` "
                "automatically (on main, same Team ID), installed it, and `pool on` failed the "
                f"launch-helper volume probe. It rolled back to `{rolled_back[:12]}` and holds "
                "this target: it will not retry it by itself.", "",
                "## Evidence",
                f"- pool on: `{probe.strip()[:600]}`",
                "- the self-update receipt's `launcher-ack`, `pool-on` and `rollback` steps",
                f"- `{cfg.state_dir / LAUNCHER_AUTO_APPLY_NAME}`", "",
                "## Likely cause",
                "The new launcher app did not inherit the per-app Removable Volumes consent, "
                "so the helper blocks in open() on the external-volume Tart store.", "",
                "## Fix", "```sh",
                "# 1. let the next self-update install this launcher",
                str(held.get("acknowledge") or f"echo {target} > {launcher_ack_path(cfg)}"),
                "# 2. once it installs: System Settings > Privacy & Security >",
                "#    Files and Folders > TartCI Launcher > Removable Volumes (on)",
                "tartci pool on",
                "```", "",
                "## Safe to auto-apply",
                "No. The consent is a person's decision in System Settings.", "",
                "## How to verify",
                "`tartci pool on` passes the launch-helper volume probe and the lanes start. "
                "This issue closes after the next self-update that completes.",
            ])
            title = (f"[tartci] {me}: launcher auto-apply rolled back; grant Removable Volumes "
                     f"to TartCI Launcher for {target[:12]}")
            marker = tartci_incident.marker(me, "launcher_probe_failed", since, since)
            return title, tartci_incident.with_marker(body, marker)

        def render_slow() -> tuple[str, str]:
            body = "\n".join([
                "## What happened",
                f"`{me}`'s self-update installed `{target[:12]}`, which replaced TartCI "
                "Launcher, and then `pool on` failed the launch-helper volume probe because "
                "the Tart store's volume was slow. Self-update STOPPED with the host OFF and "
                "did not roll back.", "",
                "## Evidence",
                f"- pool on: `{probe.strip()[:600]}`",
                "- the probe's own control write into the same directory was slow too, so "
                "this is the volume, not the launcher's Removable Volumes consent", "",
                "## Likely cause",
                "Heavy I/O on the external volume that holds the Tart store (a large VM "
                "copy, a reclaim scan, Spotlight or backup), or a failing disk.", "",
                "## Fix", "```sh",
                "# 1. find what is loading the volume",
                "sudo fs_usage -w -f filesys | grep -i Volumes   # or Activity Monitor > Disk",
                "# 2. once a write to the store is fast again, on the host:",
                "tartci pool on",
                "```", "",
                "## Safe to auto-apply",
                "No. Whether the volume is healthy is a person's call; a rollback would "
                "replace the launcher again.", "",
                "## How to verify",
                "`tartci pool on` passes the launch-helper volume probe and the lanes start. "
                "This issue closes after the next self-update that completes.",
            ])
            title = f"[tartci] {me} is OFF: its Tart store volume was too slow for the launcher probe"
            marker = tartci_incident.marker(me, "launcher_probe_slow_volume", since, since)
            return title, tartci_incident.with_marker(body, marker)

        host_off.episode_alert(
            path, active=True, resolved=False, since=since,
            raise_event=lambda: host_off.event(cfg.state_dir, "launcher_probe_failed",
                                               probe[:300], {"target": target}, now),
            render=render)
    except Exception as exc:  # noqa: BLE001 - an alert never changes the outcome
        print(f"self-update: launcher-probe alert failed: {type(exc).__name__}: {exc}", flush=True)


def close_launcher_probe_alert(cfg: Config) -> None:
    """Close the issue once a self-update completes. Best effort."""
    path = cfg.state_dir / "launcher-probe-alert.json"
    if not path.is_file():
        return
    try:
        import host_off  # noqa: PLC0415
        host_off.episode_alert(path, active=False, resolved=True, since=None,
                               raise_event=lambda: None, render=lambda: ("", ""))
    except Exception as exc:  # noqa: BLE001
        print(f"self-update: launcher-probe alert close failed: {exc}", flush=True)


def lane_spawn_alert(cfg: Config, me: str, target: str, failures: list[str], *,
                     rolled_back: bool, pool_state: str, now: float,
                     during_stall: bool = True) -> None:
    """One issue when an update cannot restore its lanes or interval guard."""
    if os.environ.get("TARTCI_SELF_UPDATE_ISSUE", "1") == "0":
        return
    try:
        import host_off  # noqa: PLC0415 - sibling module; owns the issue helpers
        path = cfg.state_dir / "lane-spawn-alert.json"
        prior = (_read_json(path) or {}).get("since")
        since = prior if isinstance(prior, str) and prior else _iso(now)
        stall_suffix = " during a launchd stall" if during_stall else ""
        if pool_state == LANES_DOWN:
            title = f"[tartci] {me}: lanes NOT RUNNING after a self-update{stall_suffix}"
            outcome = ("The pool is on but at least one lane is not running, and the rollback "
                       "could not start it either.")
        elif pool_state == GUARD_DOWN:
            title = (f"[tartci] {me}: interval guard NOT RUNNING after a self-update"
                     f"{stall_suffix}")
            outcome = ("The lanes run, but no supervisor is running the interval guard, so "
                       "nothing will restart a lane or timer that stops.")
        elif pool_state == "draining":
            title = f"[tartci] {me} left DRAINING by a self-update{stall_suffix}"
            outcome = ("`pool on` failed while a lane was mid-job. That job may finish; the host "
                       "takes no new ones. Run `tartci pool on` on the host, or `tartci pool "
                       "undrain` to go on with the lanes that stayed loaded.")
        elif pool_state not in ("on", "undrained"):
            title = f"[tartci] {me} left {pool_state.upper()} by a self-update{stall_suffix}"
            outcome = ("Nothing retries `pool on` by itself: with the pool off no supervisor "
                       "runs the guard, and launchd starts neither the watchdog nor self-update. "
                       "Run `tartci pool on` on the host.")
        elif rolled_back:
            title = f"[tartci] {me}: self-update rolled back, lanes did not start{stall_suffix}"
            outcome = (f"Self-update rolled back from {target[:12]}; the previous generation's "
                       "lanes started and verified.")
        else:
            title = f"[tartci] {me}: self-update failed, lanes did not start{stall_suffix}"
            outcome = "Self-update failed; read the receipt for the host's state."
        if during_stall:
            opening = (f"`{me}`'s launchd is in a timer stall: it starts no job on its own, only "
                       "`launchctl kickstart`. Self-update did not get the host back to serving "
                       f"with its lanes and guard running. {outcome}")
        else:
            opening = f"`{me}`'s self-update did not get the host back to serving. {outcome}"
        body = "\n".join([
            "## What happened",
            opening, "",
            "## Evidence",
            *[f"- {failure[:400]}" for failure in failures[-3:]],
            "- the self-update receipt's `demand-spawn` steps under "
            "~/.tartci/state/self-update/attempts", "",
            "## Next step",
            f"`ssh {me} 'tartci doctor fleet'` and `launchctl print gui/$(id -u)/<lane>` for "
            "the lane named above. This closes on the next self-update that succeeds.",
        ])
        host_off.episode_alert(
            path, active=True, resolved=False, since=since,
            raise_event=lambda: host_off.event(cfg.state_dir, "self_update_lanes_not_started",
                                               failures[-1][:300], {"target": target}, now),
            render=lambda: (title, body))
    except Exception as exc:  # noqa: BLE001 - an alert never changes the outcome
        print(f"self-update: lane-spawn alert failed: {type(exc).__name__}: {exc}", flush=True)


def close_lane_spawn_alert(cfg: Config) -> None:
    """Close the lane-spawn issue once a self-update completes. Best effort."""
    path = cfg.state_dir / "lane-spawn-alert.json"
    if not path.is_file():
        return
    try:
        import host_off  # noqa: PLC0415
        host_off.episode_alert(path, active=False, resolved=True, since=None,
                               raise_event=lambda: None, render=lambda: ("", ""))
    except Exception as exc:  # noqa: BLE001
        print(f"self-update: lane-spawn alert close failed: {exc}", flush=True)


def drain_timeout_alert(cfg: Config, me: str, busy: list[str] | None, waited: float,
                        now: float) -> None:
    """One issue while the self-update drain timed out waiting on a lane; it
    closes on the next drain that completes. `busy` None means the wait ended.

    The bounded wait only failed the attempt, and a human heard of it only
    when consecutive failures halted self-update. Best effort: never raises.
    """
    if os.environ.get("TARTCI_SELF_UPDATE_ISSUE", "1") == "0":
        return
    try:
        import host_off  # noqa: PLC0415 - sibling module; owns the issue helpers
        path = cfg.state_dir / "drain-timeout-alert.json"
        # One episode across attempts: a later timeout keeps the first's time.
        since = (host_off._read_json(path) or {}).get("since") or _iso(now)
        lanes = "; ".join(busy or []) or "(not named)"

        def render() -> tuple[str, str]:
            body = "\n".join([
                "## What happened",
                f"`{me}`'s self-update drained the pool and then waited {waited / 60:.0f} min "
                f"(the bound) for its own lanes to finish, and they did not: {lanes}. "
                "The attempt failed and the host was put back ON; the update did not land.", "",
                "## Evidence",
                f"- the self-update receipt's `wait-idle` steps name what it waited on: {lanes}",
                "- `tartci pool off --plan` on the host lists `mid-job lanes:`", "",
                "## Likely cause",
                "A lane job that runs longer than the bound (a long build, or a hung job "
                "that is not timing out), or a lane supervisor whose VM lease or heartbeat "
                "outlived its work. Only tartci's own lanes count: a manual VM never "
                "blocks the drain.", "",
                "## Fix", "```sh",
                "tartci pool off --plan        # which lane, which pid",
                "# a real job: let it finish; self-update retries on its next tick",
                "# a hung job: cancel it in GitHub Actions, then let the lane tear down",
                "```", "",
                "## Safe to auto-apply",
                "No. Killing a lane mid-job kills someone's CI run.", "",
                "## How to verify",
                "The next self-update logs `wait-idle: no owned lane mid-job`; this issue "
                "then closes itself.",
            ])
            title = (f"[tartci] {me} self-update drain timed out after {waited / 60:.0f} min "
                     f"waiting on a lane")
            marker = tartci_incident.marker(me, "self_update_drain_timeout", since, since)
            return title, tartci_incident.with_marker(body, marker)

        host_off.episode_alert(
            path, active=busy is not None,
            resolved=busy is None, since=since if busy is not None else None,
            raise_event=lambda: host_off.event(cfg.state_dir, "self_update_drain_timeout",
                                               f"waited {waited:.0f}s on {lanes}"[:300],
                                               {"lanes": busy or []}, now),
            render=render)
    except Exception as exc:  # noqa: BLE001 - an alert never fails the update
        print(f"self-update: drain-timeout alert failed: {type(exc).__name__}: {exc}", flush=True)


# A host this long behind main (its oldest undeployed commit's age past the
# soak) is STARVED whatever held it: a step-aside, a host fault, the rate
# limit, a pause or no turn. Those paths never reach defer(), so on
# 2026-11-17 m3 sat ten hours behind with no STARVED line anywhere.
BEHIND_STARVED_SECONDS = int(2.5 * 3600)
# At most one behind-main issue per host in this long, across episodes.
BEHIND_ALERT_REPEAT_SECONDS = 6 * 3600
BEHIND_ALERT_NAME = "behind-alert.json"
BEHIND_ALERT_LAST_NAME = "behind-alert-last.json"
# The last skew that measured how far behind the host is. skew.json is
# overwritten with an unknown state when the checkout or the measurement
# fails, and a run that stops there still needs the age.
BEHIND_SKEW_NAME = "behind-skew.json"


def behind_main_seconds(skew: dict, soak_seconds: int, now: float) -> float | None:
    """How long a soaked main commit has waited for this host, or None when
    the skew does not say (installed commit unknown, main unread)."""
    if skew.get("state") == "current":
        return 0.0
    oldest = _ts(skew.get("oldest_undeployed")) if skew.get("oldest_undeployed") else 0.0
    if not oldest:
        return None
    return max(0.0, now - oldest - soak_seconds)


def behind_alert(cfg: Config, skew: dict, now: float) -> None:
    """A loud STARVED line every attempt while this host is more than
    BEHIND_STARVED_SECONDS behind main, and one event and issue per episode,
    at most one issue per BEHIND_ALERT_REPEAT_SECONDS. The issue closes once
    the host is back inside the bound. Best effort: never raises."""
    try:
        behind = behind_main_seconds(skew, cfg.soak_seconds, now)
        if behind is None:
            return
        _write_json(cfg.state_dir / BEHIND_SKEW_NAME, skew)
        import host_off  # noqa: PLC0415 - sibling module; owns the issue helpers
        me = self_host_id(cfg)
        path = cfg.state_dir / BEHIND_ALERT_NAME
        last_path = cfg.state_dir / BEHIND_ALERT_LAST_NAME
        active = behind > BEHIND_STARVED_SECONDS
        state = host_off._read_json(path) or {}
        since = state.get("since") or _iso(now)
        last = _ts((host_off._read_json(last_path) or {}).get("opened_at"))
        repeat_ok = bool(state.get("issue")) or now - last >= BEHIND_ALERT_REPEAT_SECONDS
        if active:
            print(f"self-update: STARVED: {behind / 3600:.1f} h behind main (oldest undeployed "
                  f"{skew.get('oldest_undeployed')}, {skew.get('behind')} commits), past the "
                  f"{BEHIND_STARVED_SECONDS / 3600:g} h bound", flush=True)

        def render() -> tuple[str, str]:
            body = "\n".join([
                "## What happened",
                f"`{me}` has run tartci {str(skew.get('installed') or '')[:12]} while main moved "
                f"on: {skew.get('behind')} commits behind, the oldest undeployed from "
                f"{skew.get('oldest_undeployed')}, {behind / 3600:.1f} h past its soak.", "",
                "## Evidence",
                f"- `~/.tartci/state/self-update/{BEHIND_SKEW_NAME}`: "
                f"{render_skew(skew)[:300]}",
                "- the newest receipts in `~/.tartci/state/self-update/attempts/` say why "
                "each attempt did not update (stepped aside, refused, deferred, rate limited)", "",
                "## Fix", "```sh",
                "tartci fleet-macos self-update --plan   # every gate that holds the turn",
                "tartci pool status                      # waiting / stepped-aside line",
                "```", "",
                "## Safe to auto-apply",
                "No. Each gate that refuses protects serving capacity or the host's store; "
                "fix the named gate.", "",
                "## How to verify",
                f"`tartci fleet-macos self-update --plan` reports the host current or under "
                f"{BEHIND_STARVED_SECONDS / 3600:g} h behind; this issue then closes itself.",
            ])
            title = (f"[tartci] {me} self-update STARVED: {behind / 3600:.1f} h behind main")
            marker = tartci_incident.marker(me, "self_update_behind", since, since)
            return title, tartci_incident.with_marker(body, marker)

        out = host_off.episode_alert(
            path, active=active, resolved=not active, since=since if active else None,
            raise_event=lambda: host_off.event(
                cfg.state_dir, "self_update_behind",
                f"{behind / 3600:.1f} h behind main since {skew.get('oldest_undeployed')}"[:300],
                {"behind": skew.get("behind"), "installed": str(skew.get("installed"))[:12]}, now),
            render=render,
            issues_enabled=os.environ.get("TARTCI_SELF_UPDATE_ISSUE", "1") != "0" and repeat_ok)
        if active and out.get("issue") and not state.get("issue"):
            _write_json(last_path, {"opened_at": _iso(now), "issue": out["issue"]})
    except Exception as exc:  # noqa: BLE001 - an alert never fails the update
        print(f"self-update: behind-main alert failed: {type(exc).__name__}: {exc}", flush=True)


def behind_alert_for_apply(cfg: Config, skew: dict, now: float, *, scheduled: bool) -> None:
    """Alert on scheduled applies; let a manual recovery close an open episode."""
    if scheduled:
        behind_alert(cfg, skew, now)
        return
    behind = behind_main_seconds(skew, cfg.soak_seconds, now)
    if behind is not None and behind <= BEHIND_STARVED_SECONDS:
        behind_alert(cfg, skew, now)


# A gate-demand snapshot older than this is not used: the bound falls back.
GATE_DEMAND_FRESH_SECONDS = 10 * 60


def _demand_fetch() -> gate_job_demand.Fetch:
    return gate_job_demand.gh_fetcher(os.environ.get("TARTCI_GH_CLI") or "ghapp")


def _gate_queue_path(cfg: Config) -> Path:
    return _gate_queue_path_in(cfg.state_dir)


def refresh_gate_demand(cfg: Config, me: str, now: float) -> dict:
    """Read the queued self-hosted gate jobs this host serves and keep them in
    gate-queue.json. A host with no published registration reads nothing."""
    source = fleet_source.resolve(cfg.checkout)
    advertised = _read_json(source.published_supply)
    regs = gate_job_demand.registrations(advertised, me)
    if not regs:
        return {}
    try:
        jobs, errors = gate_job_demand.queued_jobs(_demand_fetch(), regs, now)
    except Exception as error:  # noqa: BLE001 - a failed read is recorded, not raised
        jobs, errors = [], [str(error)[:300]]
    snapshot = {"observed_at": _iso(now), "host_id": me, "jobs": jobs, "errors": errors}
    _write_json(_gate_queue_path(cfg), snapshot)
    return snapshot


def gate_demand(cfg: Config, me: str, now: float | None = None) -> tuple[list[dict], list[str]]:
    """(queued gate jobs this host serves, read errors) from a fresh snapshot."""
    return gate_demand_at(_gate_queue_path(cfg), me, now)


def gate_demand_at(path: Path, me: str, now: float | None = None) -> tuple[list[dict], list[str]]:
    """gate_demand for the snapshot at `path`; a stale or missing snapshot is
    no demand, reported as an error."""
    now = time.time() if now is None else now
    value = _read_json(path)
    if not isinstance(value, dict) or value.get("host_id") != me:
        return [], ["no gate-demand snapshot for this host"]
    observed = gate_job_demand.epoch(value.get("observed_at"))
    if observed is None or not 0 <= now - observed <= GATE_DEMAND_FRESH_SECONDS:
        return [], ["the gate-demand snapshot is stale"]
    jobs = value.get("jobs") if isinstance(value.get("jobs"), list) else []
    errors = value.get("errors") if isinstance(value.get("errors"), list) else []
    return gate_job_demand.jobs_for(jobs, me, now), [str(error) for error in errors]


def gate_demand_waiting(cfg: Config, me: str = "", now: float | None = None) -> bool:
    """Whether queued gate jobs this host serves are waiting."""
    return bool(gate_demand(cfg, me, now)[0])


def behind_seconds(skew: dict, soak_seconds: int, now: float, last_turn: float = 0.0) -> float:
    """How long a soaked main commit has waited for this host: the age of the
    oldest undeployed commit past the soak, counted from no earlier than this
    host's last turn. Zero when current or unknown.

    Unlike the queue ticket's `since`, a pre-drain refusal does not reset it.
    A turn does, whatever its outcome, so a host whose update fails after the
    drain waits out a heavy queue again instead of draining every attempt.
    """
    oldest = _ts(skew.get("oldest_undeployed")) if skew.get("oldest_undeployed") else 0.0
    if not oldest:
        return 0.0
    return max(0.0, now - max(oldest + soak_seconds, last_turn))


# Commits examined for a capacity-class change, newest first; a host further
# behind than this is already past the 3 h bound.
CAPACITY_SCAN_MAX_COMMITS = 50


def capacity_behind(cfg: Config, sys_: System, installed: str, target: str, profile: Path,
                    now: float, last_turn: float = 0.0) -> tuple[float, str | None]:
    """(seconds, commit): how long the oldest capacity-class commit this update
    installs (installed..target, first parent) has waited past its soak,
    counted from no earlier than this host's last turn. (0.0, None) when none
    is capacity-class or anything could not be read: unread means ordinary.
    """
    try:
        rel: str | None = profile.resolve().relative_to(cfg.checkout.resolve()).as_posix()
    except (ValueError, OSError):
        rel = None  # a profile from another fleet source: only scheduler scripts count
    git = ["git", "-C", str(cfg.checkout)]
    log = sys_.run([*git, "log", "--first-parent", "--format=%H %ct", f"{installed}..{target}"])
    if log.rc != 0:
        return 0.0, None
    found: tuple[float, str | None] = (0.0, None)
    for line in log.out.splitlines()[:CAPACITY_SCAN_MAX_COMMITS]:
        parts = line.split()
        if len(parts) != 2 or not is_full_object_id(parts[0]) or not parts[1].isdigit():
            continue
        sha, ts = parts[0], int(parts[1])
        names = sys_.run([*git, "diff", "--name-only", "--no-renames", f"{sha}^1", sha])
        if names.rc != 0 or not deploy_class.is_capacity(names.out.splitlines(), rel):
            continue
        waited = max(0.0, now - max(ts + cfg.soak_seconds, last_turn))
        if found[1] is None or waited >= found[0]:
            found = (waited, sha)
    return found


def source_change_is_capacity(previous_root: Path, selected_root: Path,
                              host_profile: Path) -> bool:
    """Whether a private-source move changes only capacity-class inputs.

    A source export contains only fleet profiles and the published supply. The
    source move fast path is safe only when the changed exported paths classify
    as capacity for this host; an unrelated host profile or a supply-only edit
    must retain the ordinary heavy-queue bound.
    """
    def contents(root: Path, path: str) -> bytes | None:
        candidate = root / path
        return candidate.read_bytes() if candidate.is_file() else None

    try:
        previous_root = previous_root.resolve()
        selected_root = selected_root.resolve()
        profile_name = host_profile.name
        if not profile_name.endswith("-macos-fleet.toml"):
            return False
        profile = f"profiles/{profile_name}"
        old_paths = set(fleet_source.source_files(previous_root))
        new_paths = set(fleet_source.source_files(selected_root))
        changed = [path for path in sorted(old_paths | new_paths)
                   if contents(previous_root, path) != contents(selected_root, path)]
    except (OSError, ValueError):
        return False
    return deploy_class.is_capacity(changed, profile)


CAPACITY_FAST_PATH_MARK = "deploy class capacity"


def last_capacity_drain_at(state_dir: Path) -> float:
    """When this host last drained on the capacity fast path: the newest apply
    receipt whose queue-light step names the class. 0.0 when it never has."""
    return max((_ts(value.get("started_at") or "") or 0.0
                for _, value in _attempts(state_dir)
                if value.get("mode") == "apply"
                and any(step.get("step") == "queue-light"
                        and CAPACITY_FAST_PATH_MARK in str(step.get("detail") or "")
                        for step in value.get("steps") or ())),
               default=0.0)


URGENT_DEPLOY_MARK = "urgent deploy"


def last_urgent_drain_at(state_dir: Path) -> float:
    """When this host last drained for an urgent deploy: the newest apply
    receipt whose queue-light step names it and that drained. A pass refused
    before the drain (a slow store volume) leaves the window unspent. 0.0
    when it never has."""
    return max((_ts(value.get("started_at") or "") or 0.0
                for _, value in _attempts(state_dir)
                if value.get("mode") == "apply"
                and any(step.get("step") == "drain" for step in value.get("steps") or ())
                and any(step.get("step") == "queue-light"
                        and URGENT_DEPLOY_MARK in str(step.get("detail") or "")
                        for step in value.get("steps") or ())),
               default=0.0)


@dataclasses.dataclass
class Urgency:
    """The urgent-deploy entries this update matches (urgent_deploy), read
    from the target's checkout, and whether this host's window is spent."""
    matched: list
    notes: list
    spent_at: float = 0.0   # this host's last urgent drain, inside the window

    @property
    def applies(self) -> bool:
        return bool(self.matched) and not self.spent_at

    def names(self) -> str:
        return ", ".join(f"{urgent_deploy.describe(entry)} ({entry['reason']})"
                         for entry in self.matched)


def urgency(cfg: Config, sys_: System, installed: str, target: str, now: float) -> Urgency:
    """Which urgent-deploy entries the update installed..target matches.

    The manifest is the target's own copy (cfg.checkout is detached at the
    target), as deploy_class classifies from the target. A listed commit is
    urgent only inside the first-parent range this update installs, so a
    listed commit still soaking, or red on main, is not the target and is not
    urgent. Anything unread means not urgent.
    """
    entries, notes = urgent_deploy.load(cfg.checkout)
    if not entries:
        return Urgency([], notes)
    commits: list[tuple[str, str]] = []
    git = ["git", "-C", str(cfg.checkout)]
    if target != installed:
        log = sys_.run([*git, "log", "--first-parent", "--format=%H %s", f"{installed}..{target}"])
        if log.rc != 0:
            return Urgency([], notes + [f"update range unread: {log.text[:160]}"])
        for line in log.out.splitlines():
            sha, _, subject = line.partition(" ")
            if is_full_object_id(sha):
                commits.append((sha, subject))
    tart_version = None
    if any(entry.get("tart") for entry in entries):
        decision = tart_decision(cfg, sys_)
        if decision is not None and decision.refusal is None and not decision.prove_only:
            tart_version = decision.pin.version

    def deployed(sha: str) -> bool | None:
        if sys_.run([*git, "merge-base", "--is-ancestor", sha, installed]).rc == 0:
            return True
        if sys_.run([*git, "cat-file", "-e", f"{sha}^{{commit}}"]).rc != 0:
            return False
        return None  # a known commit this update does not install

    matched, more = urgent_deploy.match(entries, commits, now, tart_version=tart_version,
                                        deployed=deployed)
    # An entry cannot list the change that adds it: a PR naming its own
    # number would certify itself. Unread means not urgent.
    for entry in list(matched):
        if not entry.get("commit"):
            continue
        names = sys_.run([*git, "diff", "--name-only", "--no-renames",
                          f"{entry['commit']}^1", entry["commit"]])
        if names.rc != 0 or str(urgent_deploy.MANIFEST) in names.out.split():
            matched.remove(entry)
            more.append(f"{urgent_deploy.describe(entry)} ignored: "
                        + ("its diff is unread" if names.rc != 0 else
                           f"it adds its own entry to {urgent_deploy.MANIFEST}; list it "
                           "from a later PR"))
    used = last_urgent_drain_at(cfg.state_dir)
    spent = used if used > 0 and now - used < cfg.queue_heavy_max_defer_seconds else 0.0
    return Urgency(matched, notes + more, spent)


def last_turn_at(state_dir: Path) -> float:
    """When this host last took an update turn: the newest apply receipt that
    drained, as of when that turn ended (a turn can run for hours). A refusal
    after the announcement but before the drain (a snapshot that does not
    verify) left the host serving, so it is not a turn. 0.0 when it never has."""
    return max((_ts(value.get("finished_at") or value.get("started_at"))
                for _, value in _attempts(state_dir)
                if value.get("mode") == "apply"
                and any(step.get("step") == "drain" for step in value.get("steps") or ())),
               default=0.0)


SCAN_BLIND_LOG_PREFIX = "macos-fleet-"


def scan_blind_lanes(cfg: Config) -> set[str]:
    """Lane ids on this host every installed slot of which is scan-blind now:
    its log ends in TARTCI_SCAN_BLIND_STATUS_THRESHOLD (default 3) or more
    consecutive SCAN BLIND lines, the reading `tartci pool status` reports as
    `scan_blind` (scripts/scan_blind_status.py). Raises when it cannot tell."""
    import scan_blind_status  # noqa: PLC0415 - sibling module; pool status's own reader
    receipt = _read_json(cfg.install_receipt)
    if not isinstance(receipt, dict):
        raise ValueError(f"no readable install receipt at {cfg.install_receipt}")
    threshold = int(os.environ.get("TARTCI_SCAN_BLIND_STATUS_THRESHOLD") or "3")
    logs = sorted(str(path) for path in
                  (cfg.home / "Library" / "Logs" / "tartci").glob(f"{SCAN_BLIND_LOG_PREFIX}*.log"))

    def identity(name: str) -> str:
        return name.removeprefix(SCAN_BLIND_LOG_PREFIX).removesuffix(".log")

    installed = {identity(name) for name in scan_blind_status.active_log_names(receipt)}
    blind = {identity(Path(str(problem.get("label"))).name)
             for problem in scan_blind_status.blind_problems(receipt, logs, threshold)}
    lanes = set()
    for lane in {re.sub(r"-slot\d+$", "", name) for name in blind}:
        slots = {name for name in installed
                 if name == lane or re.fullmatch(re.escape(lane) + r"-slot\d+", name)}
        if slots and slots <= blind:
            lanes.add(lane)
    return lanes


def served_by_blind_lanes_only(cfg: Config, me: str, jobs: list[dict]
                               ) -> tuple[list[dict], list[str]]:
    """(the jobs whose every serving lane on this host is scan-blind, those lanes).

    A scan-blind lane serves nothing, so draining it idles nothing: its queued
    demand must not hold this host's update back. m3's vellum-gate lanes,
    blind from a refused queue-scan argument, kept the host stepping aside for
    a heavy Vellum queue that only an update could unblind (2026-11-28). A job
    with no lane known to serve it, or a blindness reading that fails, still
    counts: an unread lane is not an idle one.
    """
    if not jobs:
        return [], []
    try:
        blind = scan_blind_lanes(cfg)
        if not blind:
            return [], []
        advertised = _read_json(fleet_source.resolve(cfg.checkout).published_supply)
        regs = gate_job_demand.registrations(advertised, me)
    except Exception:  # noqa: BLE001 - fail closed: every job counts
        return [], []
    return _served_only_by(regs, jobs, blind)


def _served_only_by(regs: list[dict], jobs: list[dict], lanes: set[str]
                    ) -> tuple[list[dict], list[str]]:
    """(the jobs every serving registration of which names a lane in `lanes`,
    those lanes). A registration that names no lane may be a lane outside the
    set: its job counts."""
    idle: list[dict] = []
    used: set[str] = set()
    for job in jobs:
        regs_for_job = [reg for reg in regs
                        if gate_job_demand.serving_hosts(job, str(job.get("repo") or ""),
                                                         str(job.get("workflow") or ""), [reg])]
        if any(not reg.get("lane") for reg in regs_for_job):
            continue
        serving = {str(reg["lane"]) for reg in regs_for_job}
        if serving and serving <= lanes:
            idle.append(job)
            used.update(serving)
    return idle, sorted(used)


# A lane whose every installed slot's latest lease attempt was refused
# admission within this window serves nothing now.
QUEUE_REFUSED_LANE_WINDOW_SECONDS = 30 * 60
# Clock skew tolerated on a receipt's observed_at.
QUEUE_REFUSED_LANE_SKEW_SECONDS = 5 * 60


def _disk_admission_dir(cfg: Config) -> Path:
    """The receipt directory the lanes are rendered with (macos_fleet_lanes.py,
    TARTCI_DISK_DENIAL_RECEIPT_DIR)."""
    return Path(os.environ.get("TARTCI_DISK_DENIAL_RECEIPT_DIR")
                or str(cfg.home / ".tartci" / "state" / "disk-admission"))


def refused_lanes(cfg: Config, me: str, now: float) -> dict[str, str]:
    """{lane id: why} for the lanes on this host every installed slot of which
    was refused admission on its latest lease attempt, within
    QUEUE_REFUSED_LANE_WINDOW_SECONDS of now.

    The runner rewrites <runner>.disk-admission.json on every lease attempt
    (scripts/disk_denial_receipt.py) and a granted lease replaces a denial, so
    a fresh `denied` receipt means the slot has not been admitted since. A
    slot with no receipt, an unreadable one, an old denial or a granted lease
    is serving, so its lane is not refused. Raises when it cannot tell which
    slots are installed.
    """
    import scan_blind_status  # noqa: PLC0415 - the installed-slot reader scan_blind_lanes uses
    receipt = _read_json(cfg.install_receipt)
    if not isinstance(receipt, dict):
        raise ValueError(f"no readable install receipt at {cfg.install_receipt}")
    installed = {name.removeprefix(SCAN_BLIND_LOG_PREFIX).removesuffix(".log")
                 for name in scan_blind_status.active_log_names(receipt)}
    latest: dict[str, tuple[float, dict]] = {}
    directory = _disk_admission_dir(cfg)
    for path in sorted(directory.glob("*.disk-admission.json")) if directory.is_dir() else ():
        value = _read_json(path)
        if not isinstance(value, dict) or value.get("kind") != "tartci.disk-admission":
            continue
        observed = gate_job_demand.epoch(value.get("observed_at"))
        lane = str(value.get("lane") or "")
        if observed is None or not lane.startswith(f"{me}-"):
            continue
        slot = lane.removeprefix(f"{me}-")
        if slot not in latest or observed > latest[slot][0]:
            latest[slot] = (observed, value)

    def refused(slot: str) -> str | None:
        observed, value = latest.get(slot, (None, None))
        if observed is None or not isinstance(value, dict) or value.get("status") != "denied":
            return None
        age = now - observed
        if not -QUEUE_REFUSED_LANE_SKEW_SECONDS <= age <= QUEUE_REFUSED_LANE_WINDOW_SECONDS:
            return None
        return f"{slot} {value.get('reason') or 'denied'} {max(0.0, age) / 60:.0f} min ago"

    lanes: dict[str, str] = {}
    for lane in {re.sub(r"-slot\d+$", "", name) for name in installed}:
        slots = sorted(name for name in installed
                       if name == lane or re.fullmatch(re.escape(lane) + r"-slot\d+", name))
        whys = [refused(slot) for slot in slots]
        if slots and all(whys):
            lanes[lane] = ", ".join(str(why) for why in whys)
    return lanes


def served_by_refused_lanes_only(cfg: Config, me: str, jobs: list[dict], now: float
                                 ) -> tuple[list[dict], dict[str, str]]:
    """(the jobs whose every serving lane on this host is refusing admission,
    {those lanes: why}).

    A lane refused admission serves nothing, so draining it idles nothing:
    deferring the update for its queue protects no throughput and starves the
    fix. m5studio's lanes refused every job for about 20 h on a false disk
    floor while the host stepped aside for the very queue they could not
    serve (2026-12-16). A job with no lane known to serve it, or a refusal
    reading that fails, still counts: an unread lane is not an idle one.
    """
    if not jobs:
        return [], {}
    try:
        refused = refused_lanes(cfg, me, now)
        if not refused:
            return [], {}
        advertised = _read_json(fleet_source.resolve(cfg.checkout).published_supply)
        regs = gate_job_demand.registrations(advertised, me)
    except Exception:  # noqa: BLE001 - fail closed: every job counts
        return [], {}
    idle, lanes = _served_only_by(regs, jobs, set(refused))
    return idle, {lane: refused[lane] for lane in lanes}


def queue_light(cfg: Config, me: str, now: float) -> tuple[bool, str]:
    """(whether the gate backlog this host serves is light enough to drain, why).

    A host with no published gate registration serves no gate job, so its
    queue is light. A failed or partial demand read is not light: a blind read
    is not "no demand" (QUEUE_HEAVY_MAX_DEFER_SECONDS still bounds the wait).
    """
    try:
        snapshot = refresh_gate_demand(cfg, me, now)
    except Exception as error:  # noqa: BLE001 - an unreadable supply is an unread queue
        return False, f"gate demand unread ({type(error).__name__}: {str(error)[:160]})"
    if not snapshot:
        return True, "this host serves no published gate registration"
    jobs, errors = gate_demand(cfg, me, now)
    if errors:
        return False, "gate demand unread (" + "; ".join(errors)[:200] + ")"
    idle, blind = served_by_blind_lanes_only(cfg, me, jobs)
    aside = (f"; {len(idle)} more served only by scan-blind lane(s) {', '.join(blind)}, which "
             "serve nothing, not counted" if idle else "")
    jobs = [job for job in jobs if job not in idle]
    refused_jobs, refused = served_by_refused_lanes_only(cfg, me, jobs, now)
    if refused_jobs:
        aside += (f"; queue_excluded_refused_lane: {len(refused_jobs)} more ("
                  + ", ".join(str(job.get("id")) for job in refused_jobs[:10])
                  + (", ..." if len(refused_jobs) > 10 else "")
                  + ") served only by lane(s) refused admission on every slot's latest "
                  f"attempt in the last {QUEUE_REFUSED_LANE_WINDOW_SECONDS // 60} min ("
                  + "; ".join(f"{lane}: {why}" for lane, why in sorted(refused.items()))
                  + "), which serve nothing, not counted")
        jobs = [job for job in jobs if job not in refused_jobs]
    if len(jobs) > cfg.queue_light_max_jobs:
        oldest = min((gate_job_demand.epoch(job.get("created_at")) or now) for job in jobs)
        return False, (f"{len(jobs)} queued gate jobs this host serves (light is at most "
                       f"{cfg.queue_light_max_jobs}; oldest queued {(now - oldest) / 60:.0f} min)"
                       + aside)
    return True, (f"{len(jobs)} queued gate jobs this host serves (light is at most "
                  f"{cfg.queue_light_max_jobs})" + aside)


def heavy_queue_reason(cfg: Config, sys_: System, me: str, target: str, installed: str,
                       skew: dict, my_since: float,
                       urgent: Urgency | None = None) -> str | None:
    """Why this host's gate queue would stop it from taking a turn now, else None.

    The same test the queue-light gate applies once the turn is reached: a
    heavy queue that has not yet run into the longest wait, no failed update
    that left the host off, and no urgent deploy this host may still drain for
    (so an urgent host keeps a published place and takes the next turn).
    """
    if urgent is not None and urgent.applies:
        return None
    light, why = queue_light(cfg, me, sys_.now())
    if light or failed_update_left_off(cfg):
        return None
    waited = max(0.0, sys_.now() - my_since)
    behind = (0.0 if target == installed else
              behind_seconds(skew, cfg.soak_seconds, sys_.now(), last_turn_at(cfg.state_dir)))
    return None if max(waited, behind) >= cfg.queue_heavy_max_defer_seconds else why


def _gate_queue_path_in(state_dir: Path) -> Path:
    return Path(os.environ.get("TARTCI_GATE_QUEUE_JSON") or str(state_dir / "gate-queue.json"))


def defer(cfg: Config, me: str, target: str, reason: str, now: float, *,
          aside: bool = False) -> int:
    """Record the deferral; become loud past the starvation bound: one hour
    after the dark-peer exclusion when gate jobs this host serves are queued,
    STARVED_FALLBACK_SECONDS otherwise or when the demand read failed. With
    `aside` the place is kept privately, and the bound and reporting are the
    same: a host that cannot read a peer must not go quiet."""
    ticket = (step_aside if aside else note_waiting)(cfg, me, target, reason, now)
    path = cfg.state_dir / (STEPPED_ASIDE_NAME if aside else "waiting.json")
    waited = max(0.0, now - float(ticket["since"]))
    refresh_gate_demand(cfg, me, now)
    demand, demand_errors = gate_demand(cfg, me, now)
    ticket["demand"] = demand[:20]
    # A failed demand read falls back to the long bound, and says so: a blind
    # read is not "no demand".
    ticket["demand_error"] = "; ".join(demand_errors)[:300] or None
    _write_json(path, ticket)
    if demand_errors:
        print(f"self-update: gate demand unread ({ticket['demand_error']}); "
              f"starvation bound {STARVED_FALLBACK_SECONDS // 3600} h")
    bound = STARVED_AFTER_SECONDS if demand else STARVED_FALLBACK_SECONDS
    if waited < bound:
        print(f"self-update: DEFERRED ({waited / 3600:.1f} h in the update queue): {reason}")
        return EXIT_DEFERRED
    print(f"self-update: STARVED: no update turn for {waited / 3600:.1f} h "
          f"(since {_iso(float(ticket['since']))}): {reason}")
    if not ticket.get("starved_evented"):
        import host_off  # noqa: PLC0415 - sibling module; owns the event log format
        host_off.event(cfg.state_dir, "self_update_starved",
                       f"no update turn for {waited / 3600:.1f} h: {reason[:200]}",
                       {"since": _iso(float(ticket["since"])), "target": target[:12],
                        "gate_jobs": [job.get("id") for job in demand[:20]],
                        "demand_error": ticket.get("demand_error")}, now)
        ticket["starved_evented"] = now
    starvation_issue(cfg, me, ticket, waited, reason, now)
    _write_json(path, ticket)
    return EXIT_REFUSED


# Two minutes. The stagger predates the update queue and the announce
# protocol, which now decide who goes and settle near-simultaneous starts; it
# only spreads the hosts' reads a little. At 600 s m3 ("studio") hashed to
# 596 s and slept almost 10 min in every scheduled attempt, between its peer
# survey and its checkout (the "checkout 9.9 min" in its receipts).
STAGGER_WINDOW_SECONDS = 120


def stagger_seconds(host_id: str, window: int = STAGGER_WINDOW_SECONDS) -> int:
    """A stable per-host offset so scheduled runs on different hosts spread out."""
    return int(hashlib.sha256(host_id.encode()).hexdigest(), 16) % window


# ── capacity floor ─────────────────────────────────────────────────────────

_PYTHON_SHIM_DIR: str | None = None


def python_shim_dir() -> str:
    """A private directory whose `python3` is this process's child interpreter.

    Prepended to PATH for every tartci call, so the installed generation AND an
    older one being rolled back to (whose shell helpers may call a bare
    `python3`) resolve the tomllib-capable interpreter this run already uses,
    not /usr/bin/python3 3.9 from a minimal ssh or launchd PATH.
    """
    global _PYTHON_SHIM_DIR
    if _PYTHON_SHIM_DIR is None or not os.path.isdir(_PYTHON_SHIM_DIR):
        directory = tempfile.mkdtemp(prefix="tartci-self-update-python-")
        os.symlink(child_python(), os.path.join(directory, "python3"))
        _PYTHON_SHIM_DIR = directory
    return _PYTHON_SHIM_DIR


MANAGED_PLIST_GLOBS = (
    "com.danielraffel.tartci.tart-runner-macos-fleet.*.plist",
    "com.danielraffel.tartci.tart-runner-linux-fleet.*.plist",
)


def installed_plist_digests(home: Path) -> dict[str, str]:
    """name -> sha256 of every installed profile-rendered LaunchAgent."""
    agents = home / "Library" / "LaunchAgents"
    out = {}
    for pattern in MANAGED_PLIST_GLOBS:
        for path in sorted(agents.glob(pattern)):
            digest = _file_sha256(path)
            if digest:
                out[path.name] = digest
    return out


def _file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def installed_lane_python(home: Path) -> str | None:
    """The absolute TARTCI_PYTHON the installed fleet lanes run, or None."""
    import plistlib  # noqa: PLC0415
    for plist in sorted((home / "Library" / "LaunchAgents").glob(
            "com.danielraffel.tartci.tart-runner-macos-fleet.*.plist")):
        try:
            value = plistlib.loads(plist.read_bytes()).get("EnvironmentVariables", {}).get(
                "TARTCI_PYTHON")
        except (OSError, plistlib.InvalidFileException, ValueError, AttributeError):
            continue
        if isinstance(value, str) and value.startswith("/"):
            return value
    return None


def python_pin_path(home: Path) -> Path:
    return Path(os.environ.get("TARTCI_PYTHON_PIN") or home / ".config" / "tartci" / "python.pin")


def failure_excerpt(text: str, limit: int = 300) -> str:
    """The part of a failed command's output that names the failure.

    The installer prints notes first and its refusal last, so a head-only
    excerpt recorded a note as the failure (m5studio, 2026-12-06: every
    attempt read as an interpreter note while write-receipt had refused).
    """
    text = text.strip()
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]} ... {text[-half:]}"


def pool_transition_lock(home: Path) -> Path:
    """The pool transition lock (providers/common/pool.lib.sh)."""
    return Path(os.environ.get("TARTCI_POOL_TRANSITION_LOCK")
                or home / ".config" / "tartci" / "pool-transition.lock")


def orphaned_lock_holder(home: Path, sys_: "System") -> int | None:
    """The recorded holder of a pool transition lock whose holder is dead.

    None when there is no lock, its holder is alive, or the pid is unreadable
    (`pool repair-lock` refuses that case, so it is not ours to try).
    """
    lock = pool_transition_lock(home)
    if lock.is_symlink() or not lock.is_dir():
        return None
    try:
        pid = int((lock / "pid").read_text().strip())
    except (OSError, ValueError):
        return None
    if pid <= 0 or pid == os.getpid() or sys_.process_start(pid) is not None:
        return None
    return pid


def census_env(repository: str | None = None) -> dict[str, str]:
    # The census binds its identity per call (#227); this also pins the CLI and
    # the interpreter every tartci helper runs under, including on rollback.
    env = {
        "TARTCI_GH_CLI": os.environ.get("TARTCI_GH_CLI") or "ghapp",
        "TARTCI_PYTHON": child_python(),
        "HOME": os.environ.get("HOME") or os.path.expanduser("~"),
        "PATH": f"{python_shim_dir()}:{os.environ.get('PATH') or '/usr/bin:/bin'}",
    }
    if repository is not None:
        env["GH_REPO"] = repository
    for name in (
        "TARTCI_FLEET_SOURCE_ROOT", "TARTCI_FLEET_SOURCE_COMMIT",
        "TARTCI_FLEET_SOURCE_REPOSITORY", "TARTCI_ADVERTISED_LABELS",
        "TARTCI_JOB_CLAIM_SUPPLY",
    ):
        value = os.environ.get(name, "").strip()
        if value:
            env[name] = value
    return env


# The capacity floor owns the judgement of whether a peer can mint on demand;
# this module reuses it so the two never disagree about the same peer.
peer_mints_on_demand = capacity_floor.peer_mints_on_demand
peer_store_admits = capacity_floor.peer_store_admits
PEER_STORE_HEALTH_COMMAND = capacity_floor.PEER_STORE_HEALTH_COMMAND


def on_demand_supply(cfg: Config, sys_: System, me: str,
                     wanted: list[tuple[str, str | None]],
                     blockers: dict[str, set[str]] | None = None) -> tuple[dict[str, list[str]], list[str]]:
    """Which wanted labels another host can serve by minting a runner on demand.

    On an ephemeral JIT fleet a runner exists only while it holds a job, so
    "no other host has a runner registered right now" is the normal idle state,
    not a missing server. A label still has a server when another host
    PUBLISHES a registration for it (main's advertised-labels.json) and that
    host's supervisors are all verified running, fleet-ready and not blocked.
    Returns ({label: [evidence]}, [why each uncovered label is uncovered]).
    `blockers`, when given, maps each uncovered label to the host ids that
    publish it but cannot mint it right now (an empty set means no publisher).
    """
    registrations = [r for r in published_supply(cfg, sys_).get("registrations", [])
                     if isinstance(r, dict) and isinstance(r.get("host_id"), str)
                     and r["host_id"] != me]
    peers = published_peers(cfg, sys_)
    health: dict[str, str | None] = {}

    def healthy(host_id: str) -> str | None:
        if host_id not in health:
            target = peers.get(host_id) or SSH_ALIAS_CONVENTION.format(host_id=host_id)
            ssh = peer_ssh(target)
            if ssh is None:
                health[host_id] = refused_destination(host_id, target)
                return health[host_id]
            status = sys_.run([*ssh, "cd ~ && ~/.local/bin/tartci pool status --json"], timeout=60)
            try:
                value = json.loads(status.out)
            except json.JSONDecodeError:
                value = None
            health[host_id] = (peer_mints_on_demand(value) if value is not None
                               else f"pool status unreadable (exit {status.rc})")
            if health[host_id] is None:
                # A host whose Tart store the watchdog reads as draining admits
                # no VM, however healthy its pool reads; unreadable is not
                # covering either.
                store = sys_.run([*ssh, PEER_STORE_HEALTH_COMMAND], timeout=60)
                health[host_id] = (peer_store_admits(store.out) if store.rc == 0
                                   else f"Tart store health unreadable (exit {store.rc})")
        return health[host_id]

    covered: dict[str, list[str]] = {}
    missing: list[str] = []
    for label, repo in wanted:
        hosts = sorted({r["host_id"] for r in registrations
                        if (label in (r.get("labels") or []) or r.get("class_label") == label)
                        and (repo is None or r.get("repo") == repo)})
        if not hosts:
            if blockers is not None:
                blockers[label] = set()
            missing.append(f"{label}: no other host publishes a registration for it")
            continue
        reasons = []
        for host_id in hosts:
            why = healthy(host_id)
            if why is None:
                covered.setdefault(label, []).append(host_id)
            else:
                reasons.append(f"{host_id} {why}")
                if blockers is not None:
                    blockers.setdefault(label, set()).add(host_id)
        if label not in covered:
            if blockers is not None:
                # Keep an explicit empty entry for a label with no publisher
                # (or no mintable publisher).  The tie-break may only cover
                # labels that have a concrete blocking peer.
                blockers.setdefault(label, set())
            missing.append(f"{label}: " + "; ".join(reasons))
    return covered, missing


# A host refused as the last server of a label whose only other publisher
# cannot mint it (not ready, paused, halted) is waiting on a peer that is not
# coming back by itself. After this long it may take the turn anyway, but
# only if no such peer has waited longer: two hosts that each read the other
# as their last server would otherwise stay behind main together (m3 for
# 130.7 h in December 2026). An update takes minutes, so the label is
# unserved for that long at most.
LAST_SERVER_TIE_BREAK_SECONDS = 6 * 3600
PLACE_ASIDE_SEPARATOR = "--- waiting-aside ---"
PLACE_ACTIVE_SEPARATOR = "--- active ---"
PEER_PLACE_COMMAND = (
    'd="${TARTCI_HOME:-$HOME/.tartci}/state/self-update"; date +%s; '
    'cat "$d/waiting.json" 2>/dev/null || true; echo; '
    f'echo "{PLACE_ASIDE_SEPARATOR}"; cat "$d/waiting-aside.json" 2>/dev/null || true; echo; '
    f'echo "{PLACE_ACTIVE_SEPARATOR}"; cat "$d/active.json" 2>/dev/null || true')


def read_peer_place(sys_: System, host_id: str, target: str) -> tuple[float | None, str | None]:
    """(oldest `since` among the peer's waiting tickets, why it cannot be read).

    Both the published ticket and the one kept privately while stepped aside
    count: a host the floor refuses keeps only the second. A peer with a live
    update marker is reported unreadable-for-this-purpose, since it holds the
    turn.
    """
    ssh = peer_ssh(target)
    if ssh is None:
        return None, refused_destination(host_id, target)
    result = sys_.run([*ssh, PEER_PLACE_COMMAND], timeout=60)
    first, _, rest = result.out.partition("\n")
    if result.rc != 0 or not first.strip().isdigit():
        return None, f"{host_id} waiting tickets unreadable (exit {result.rc})"
    clock = int(first.strip())
    rest, _, active_text = rest.partition(PLACE_ACTIVE_SEPARATOR)
    published, _, aside = rest.partition(PLACE_ASIDE_SEPARATOR)
    try:
        active = json.loads(active_text) if active_text.strip() else None
    except json.JSONDecodeError:
        return None, f"{host_id} update marker unreadable"
    if active is not None:
        if not isinstance(active, dict):
            return None, f"{host_id} update marker unreadable"
        try:
            active_ts = float(active.get("ts", 0))
        except (TypeError, ValueError):
            return None, f"{host_id} update marker unreadable"
        if not math.isfinite(active_ts):
            return None, f"{host_id} update marker unreadable"
        if clock - active_ts < ACTIVE_MARKER_TTL:
            return None, f"{host_id} is self-updating"
    sinces = []
    for text in (published, aside):
        if not text.strip():
            continue
        try:
            ticket = json.loads(text)
        except json.JSONDecodeError:
            return None, f"{host_id} waiting ticket unreadable"
        if not isinstance(ticket, dict):
            return None, f"{host_id} waiting ticket unreadable"
        since = ticket.get("since")
        if isinstance(since, bool) or not isinstance(since, (int, float)):
            return None, f"{host_id} waiting ticket unreadable"
        try:
            since_value = float(since)
        except (TypeError, ValueError):
            return None, f"{host_id} waiting ticket unreadable"
        if not math.isfinite(since_value):
            return None, f"{host_id} waiting ticket unreadable"
        sinces.append(since_value)
    return (min(sinces) if sinces else None), None


def last_server_tie_break(cfg: Config, sys_: System, me: str,
                          wanted: list[tuple[str, str | None]],
                          blockers: dict[str, set[str]]) -> str | None:
    """The rule text when this host may take down the last server, else None.

    Every condition must hold: some peer is the blocker; this host has waited
    LAST_SERVER_TIE_BREAK_SECONDS; every blocker's tickets can be read; and no
    blocker has waited longer (equal waits go to the lower host id). Anything
    unreadable keeps the refusal.
    """
    if not blockers or any(not hosts for hosts in blockers.values()):
        return None
    ticket = waiting_ticket(cfg)
    if not ticket:
        return None
    since = ticket.get("since")
    if isinstance(since, bool) or not isinstance(since, (int, float)):
        return None
    try:
        mine = float(since)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(mine):
        return None
    waited = sys_.now() - mine
    if waited < LAST_SERVER_TIE_BREAK_SECONDS:
        return None
    peers = published_peers(cfg, sys_)
    blocking_hosts = set().union(*blockers.values())
    for host_id in sorted(blocking_hosts):
        target = peers.get(host_id) or SSH_ALIAS_CONVENTION.format(host_id=host_id)
        theirs, why = read_peer_place(sys_, host_id, target)
        if why is not None:
            return None
        if theirs is not None and (theirs, host_id) < (mine, me):
            return None
    labels = ", ".join(label for label, _ in wanted if label in blockers)
    return (f"--allow-last-serving-host: tie-break: no other host can mint {labels}, this host "
            f"has waited {waited / 3600:.1f} h (at least "
            f"{LAST_SERVER_TIE_BREAK_SECONDS // 3600} h) and no blocking peer "
            f"({', '.join(sorted(blockers))}) has waited longer (rule: last-server tie-break)")


def floor_decision(cfg: Config, sys_: System, me: str = "") -> tuple[bool, str]:
    """(allow_last_serving_host, rule). Refuses unless the floor allows it."""
    result = sys_.run(["python3", "scripts/capacity_floor.py", "check", "--action", "drain",
                       "--json"], cwd=str(cfg.checkout), env=census_env(), timeout=180)
    try:
        decision = json.loads(result.out)
    except json.JSONDecodeError as exc:
        raise Refused(f"capacity floor gave no decision (exit {result.rc}): {result.text}") from exc
    if decision.get("allowed"):
        return False, "capacity floor: every required label is served elsewhere"
    if decision.get("reason") != "last_serving_host":
        raise Refused(f"capacity floor refused ({decision.get('reason')}): "
                      f"{decision.get('message')}")
    last = [f for f in decision.get("findings", []) if f.get("verdict") == "last_serving_host"]
    blocked = [f for f in last if f.get("label") not in cfg.idle_by_design]
    if blocked:
        wanted = list(dict.fromkeys((f["label"], f.get("repo") or None) for f in blocked))
        blockers: dict[str, set[str]] = {}
        covered, missing = (on_demand_supply(cfg, sys_, me, wanted, blockers)
                            if me else ({}, []))
        if missing or not covered:
            tie = last_server_tie_break(cfg, sys_, me, wanted, blockers) if me else None
            if tie:
                return True, tie
            detail = ("; ".join(missing) if missing
                      else "this host's identity is unknown, so peers cannot be told apart")
            raise Refused(f"this host is the last server of "
                          f"{', '.join(label for label, _ in wanted)}, which is not idle by "
                          f"design, and no other host can mint it on demand ({detail}); "
                          "refusing to take it down for an update")
        served = "; ".join(f"{label} by {', '.join(hosts)}" for label, hosts in covered.items())
        return True, (f"--allow-last-serving-host: no runner of this host's label(s) is "
                      f"registered elsewhere right now, but published supply is minted on "
                      f"demand by fully verified peers ({served}) (rule: on-demand supply)")
    labels = ", ".join(sorted({f["label"] for f in last}))
    return True, (f"--allow-last-serving-host: last server only of idle-by-design "
                  f"label(s) {labels} (rule: idle_by_design_labels)")


# ── sealed launcher ────────────────────────────────────────────────────────

def extract_signing_identity(sys_: System, bundle: Path, workdir: Path) -> str:
    """SHA-1 of the leaf certificate that signs the LIVE bundle."""
    prefix = workdir / "livecert"
    result = sys_.run(["codesign", "-d", f"--extract-certificates={prefix}", str(bundle)])
    if result.rc != 0:
        raise Refused(f"cannot extract the live launcher certificate: {result.text}")
    fp = sys_.run(["openssl", "x509", "-inform", "DER", "-in", f"{prefix}0", "-noout",
                   "-fingerprint", "-sha1"])
    match = re.search(r"Fingerprint=([0-9A-Fa-f:]{59})", fp.out)
    if fp.rc != 0 or match is None:
        raise Refused(f"cannot fingerprint the live launcher certificate: {fp.text}")
    return match.group(1).replace(":", "").upper()


def signing_secrets(home: Path) -> dict[str, str]:
    """pulp's dedicated signing keychain settings (~/.config/pulp/secrets/keychain.env).

    Only well-formed lines are returned; see secret_files.parse. Never put a
    value from here into a message: name the key instead.
    """
    env = secret_files.load(home, "keychain.env")
    values = dict(env.values) if env is not None else {}
    for key in ("PULP_SIGN_KEYCHAIN", "PULP_SIGN_KEYCHAIN_PW"):
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


def signing_secrets_problem(home: Path) -> str | None:
    """What is wrong with keychain.env, by key name only, or None."""
    env = secret_files.load(home, "keychain.env")
    if env is None:
        return None
    bad = list(env.malformed)
    keychain = signing_secrets(home).get("PULP_SIGN_KEYCHAIN")
    if keychain and not secret_files.keychain_path_ok(_expand_home(keychain, home)):
        bad.append("PULP_SIGN_KEYCHAIN (not a keychain path)")
    if not bad:
        return None
    return ("keychain.env is malformed: " + ", ".join(bad)
            + "; values withheld. Rewrite it with `pulp ship doctor`")


def _expand_home(value: str, home: Path) -> str:
    return str(Path(value.replace("$HOME", str(home))).expanduser())


def signing_keychain(home: Path) -> str | None:
    """The dedicated keychain every unattended signature must name.

    keychain.env's PULP_SIGN_KEYCHAIN, or its `-unattended` sibling when that
    exists: pulp's ensure_signing_ready.sh builds the sibling when the
    configured keychain cannot be unlocked, and signs from it from then on.
    A value that is not a keychain path is ignored (None): it is what a
    malformed file parses as, and it may hold the password.
    """
    keychain = signing_secrets(home).get("PULP_SIGN_KEYCHAIN")
    if not keychain:
        return None
    path = _expand_home(keychain, home)
    if not secret_files.keychain_path_ok(path):
        return None
    stem = path[: -len(".keychain-db")] if path.endswith(".keychain-db") else path
    sibling = Path(f"{stem}-unattended.keychain-db")
    return str(sibling if sibling.exists() else path)


def unlock_signing_keychain(sys_: System, home: Path) -> str:
    """Unlock the dedicated signing keychain in THIS process's session.

    A keychain unlock belongs to the security session that made it: running
    `pulp ship doctor` over SSH unlocks it for that SSH session only, and the
    launchd agent kept failing the probe with errSecInternalComponent (17
    refusals, about 9 h on m5studio, 2026-10-02). This is the same
    non-interactive step pulp's ensure_signing_ready.sh takes: only the
    dedicated keychain, its password from keychain.env, never the login
    keychain or a prompt. Returns what it did, for the receipt. A failed
    unlock does not refuse by itself; the probe that follows decides.
    """
    keychain = signing_keychain(home)
    password = signing_secrets(home).get("PULP_SIGN_KEYCHAIN_PW")
    if not keychain or not password:
        problem = signing_secrets_problem(home)
        return (f"{problem}; probing as-is" if problem else
                "no dedicated signing keychain configured in keychain.env; probing as-is")
    result = sys_.run(["security", "unlock-keychain", "-p", password, keychain], timeout=30)
    if result.rc != 0:
        return secret_files.redact(
            f"{keychain} could not be unlocked from keychain.env (exit {result.rc}); "
            "the signing probe decides", home)
    return secret_files.redact(f"unlocked {keychain} for this session", home)


def keychain_args(home: Path) -> list[str]:
    """`--keychain <dedicated>` for every codesign this module runs.

    Without it codesign walks the user search list, and a LOCKED keychain on
    that list makes securityd raise a password dialog in the GUI session. That
    is how the agent's probe put a dialog on m5studio's screen at each attempt
    on 2026-10-02 (SecurityAgent spawns at 06:06Z, 06:37Z, 13:59Z, 14:28Z,
    14:58Z, each probe ending in a 60 s TimeoutExpired).
    """
    keychain = signing_keychain(home)
    return ["--keychain", keychain] if keychain else []


def signing_probe(sys_: System, identity: str, workdir: Path,
                  keychain: list[str] | None = None) -> None:
    """Prove the identity signs unattended, with a timestamp, in bounded time.

    The equivalent of pulp's ensure_signing_ready.sh probe: an unattended run
    must never block on a keychain prompt, so a slow or failing probe refuses
    before the host is touched.
    """
    probe = workdir / "signing-probe"
    probe.write_bytes(b"tartci signing probe\n")
    result = sys_.run(["codesign", "--force", "--timestamp", *(keychain or []), "--sign", identity,
                       str(probe)], timeout=SIGNING_PROBE_TIMEOUT)
    probe.unlink(missing_ok=True)
    if result.rc != 0:
        raise Refused(f"SIGNING KEYCHAIN LOCKED or unusable: signing identity {identity} "
                      f"cannot sign unattended (exit {result.rc}: "
                      f"{secret_files.redact(result.text)[:200]}); run `pulp ship doctor` to prepare "
                      "the dedicated signing keychain, and never answer a keychain password prompt")


def set_immutable(root: Path, manifest: Path, sys_: System) -> None:
    """The build's `verify --immutable` preconditions (2026-09-21 reseal runbook)."""
    members = [m["path"] for m in json.loads(manifest.read_text())["members"]]
    directories = set()
    for member in members:
        path = root / member
        if path.exists():
            os.chmod(path, (path.stat().st_mode & 0o7777) & ~0o222)
        parent = path.parent
        while parent != root and root in parent.parents:
            directories.add(parent)
            parent = parent.parent
    os.chmod(manifest, 0o444)
    for directory in sorted(directories, key=lambda p: len(p.parts), reverse=True):
        os.chmod(directory, 0o555)
    os.chmod(root, 0o555)


def _signal_group(pgid: int, sig: int) -> None:
    """Signal a process group that may already have emptied."""
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def clear_dir(path: Path) -> None:
    """Remove a tree the launcher build left read-only (a-w files, 0555 dirs)."""
    if not path.exists():
        return
    for current, dirs, files in os.walk(path):
        os.chmod(current, 0o755)
        for name in dirs:
            target = Path(current) / name
            if not target.is_symlink():
                os.chmod(target, 0o755)
        for name in files:
            target = Path(current) / name
            if not target.is_symlink():
                os.chmod(target, (target.stat().st_mode & 0o7777) | 0o200)
    shutil.rmtree(path)


def prune_dirs(parent: Path, keep: int) -> None:
    """Keep the newest `keep` entries (names sort by time), removing the rest."""
    if not parent.is_dir():
        return
    entries = sorted((p for p in parent.iterdir() if p.is_dir()),
                     key=lambda p: p.stat().st_mtime)
    for old in entries[:-keep] if keep else entries:
        clear_dir(old)


def restore_writable(root: Path) -> None:
    os.chmod(root, 0o755)
    for current, dirs, files in os.walk(root):
        if ".git" in Path(current).parts:
            continue
        for name in dirs:
            path = Path(current) / name
            if not path.is_symlink():
                os.chmod(path, 0o755)
        for name in files:
            path = Path(current) / name
            if not path.is_symlink():
                os.chmod(path, (path.stat().st_mode & 0o7777) | 0o200)


def launch_python(profile: Path) -> str:
    """The interpreter a launcher is built and verified with: the profile's
    host.python when it declares one (the installer will pin exactly that),
    else the render handoff, TARTCI_PYTHON, or this process's own."""
    host = _toml(profile).get("host") or {}
    declared = host.get("python") if isinstance(host, dict) else None
    if isinstance(declared, str) and declared.startswith("/"):
        return os.path.realpath(declared)
    return os.path.realpath(os.environ.get("TARTCI_RENDER_PYTHON") or child_python())


def build_launcher(cfg: Config, sys_: System, helper: dict, profile: Path, target: str,
                   out_dir: Path, *, layout: str = "v1", identity: str | None = None,
                   expected_inputs: str | None = None) -> tuple[Path, Path]:
    live = Path(helper["path"])
    identity = identity or extract_signing_identity(sys_, live, out_dir)
    pinned = keychain_args(cfg.home)
    signing_probe(sys_, identity, out_dir, pinned)
    bundle = out_dir / "TartCILauncher.app"
    approval = out_dir / "approved.sha256"
    manifest = cfg.checkout / ".tartci-support-manifest.json"
    set_immutable(cfg.checkout, manifest, sys_)
    try:
        launcher_python = launch_python(profile)
        result = sys_.run(["bash", "scripts/build_macos_launcher.sh", "--output", str(bundle),
                           "--approval-output", str(approval), "--identity", identity,
                           "--support-root", ".", "--profile", str(profile),
                           "--python", launcher_python, *pinned,
                           *(["--layout", "v2"] if layout == "v2" else [])],
                          cwd=str(cfg.checkout),
                          env={"TARTCI_RENDER_PYTHON": launcher_python,
                               "TARTCI_PYTHON": launcher_python},
                          timeout=1800)
    finally:
        restore_writable(cfg.checkout)
    # The builder's cleanup trap cannot remove its read-only staging copy and
    # prints `rm:` noise after a successful build; the bundle is the verdict.
    if not bundle.is_dir() or not approval.is_file():
        raise Refused(f"launcher build produced no bundle (exit {result.rc}): "
                      + "\n".join(l for l in result.text.splitlines() if not l.startswith("rm:")))
    if layout == "v2":
        verify_bundle_v2(sys_, bundle, expected_inputs)
    else:
        verify_bundle(cfg, sys_, bundle, profile, target)
    return bundle, approval


def verify_bundle_v2(sys_: System, bundle: Path, expected_inputs: str | None) -> None:
    """A new v2 app: built from exactly the inputs this turn measured, and signed."""
    inputs = (_read_json(bundle / "Contents" / "Resources" / "inputs.json") or {}).get("sha256")
    if not expected_inputs or inputs != expected_inputs:
        raise Refused(f"new launcher v2 inputs {inputs} != the target's {expected_inputs}")
    if (bundle / "Contents" / "Resources" / "bundle.json").exists():
        raise Refused("new launcher v2 carries a v1 bundle.json")
    check = sys_.run(["codesign", "--verify", "--deep", "--strict", str(bundle)])
    if check.rc != 0:
        raise Refused(f"new launcher fails codesign --verify --deep --strict: {check.text}")


def verify_bundle(cfg: Config, sys_: System, bundle: Path, profile: Path, target: str) -> None:
    resources = bundle / "Contents" / "Resources"
    meta = _read_json(resources / "bundle.json") or {}
    if meta.get("source_commit") != target:
        raise Refused(f"new launcher bundle source_commit {meta.get('source_commit')} != "
                      f"target {target}")
    lanes = (_read_json(resources / "lanes.json") or {}).get("lanes") or {}
    rendered = cfg.state_dir / "verify-render"
    shutil.rmtree(rendered, ignore_errors=True)
    launcher_python = launch_python(profile)
    result = sys_.run(["python3", "scripts/macos_fleet_lanes.py", "render", str(profile),
                       "--output", str(rendered)], cwd=str(cfg.checkout),
                      env={"TARTCI_RENDER_PYTHON": launcher_python,
                           "TARTCI_PYTHON": launcher_python})
    if result.rc != 0:
        raise Refused(f"cannot render the profile to verify the bundle: {result.text}")
    import plistlib
    expected = {}
    for plist in sorted(rendered.glob("*.plist")):
        env = plistlib.loads(plist.read_bytes()).get("EnvironmentVariables") or {}
        expected[env.get("TARTCI_QUEUE_LANE_ID")] = dict(sorted(env.items()))
    if not expected or {k: (v or {}).get("environment") for k, v in lanes.items()} != expected:
        raise Refused("new launcher lanes.json does not carry the rendered lane environment")
    for lane, environment in expected.items():
        if environment.get("TARTCI_PYTHON") != launcher_python:
            raise Refused(f"new launcher lane {lane} is missing pinned TARTCI_PYTHON {launcher_python}")
        if environment.get("SHIPYARD_GHAPP_PYTHON_BINARY") != launcher_python:
            raise Refused(f"new launcher lane {lane} is missing pinned ghapp interpreter {launcher_python}")
    check = sys_.run(["codesign", "--verify", "--deep", "--strict", str(bundle)])
    if check.rc != 0:
        raise Refused(f"new launcher fails codesign --verify --deep --strict: {check.text}")
    check_support_agent_templates(cfg, sys_, profile, target)


def check_support_agent_templates(cfg: Config, sys_: System, profile: Path, target: str) -> None:
    """Every support agent the profile declares must render from the target
    checkout, checked before any drain so a missing or broken template refuses
    the update rather than surfacing after the lanes are back."""
    agents = sys_.run(["python3", "scripts/support_agents.py", "check-templates",
                       "--profile-file", str(profile)], cwd=str(cfg.checkout))
    if agents.rc != 0:
        raise Refused(f"declared support agents do not render from {target[:12]}: "
                      f"{agents.text.strip()[:300]}")


# ── receipts ───────────────────────────────────────────────────────────────

_GENERATION_DIR = re.compile(
    r"tartci-generations/((?:[0-9a-f]{7,40}|[0-9a-f]{64}))(?:-[0-9a-f]+)?(?:/|$)"
)


def orchestrator_generation(script: Path | None = None) -> str | None:
    """The tartci commit whose code is running this self-update.

    The orchestration (gates, drain, install sequencing, verify, rollback) is
    the INSTALLED generation's code: the agent runs ~/.local/bin/tartci. Only
    the steps run through tartci() (support-manifest, validate, install) and
    the template check run the TARGET's code. So a change to orchestration takes
    effect from the update after the one that installs it. Recording which code
    orchestrated each attempt makes that visible. None when the code is not
    running from an installed generation (a checkout).
    """
    match = _GENERATION_DIR.search(str((script or Path(__file__)).resolve()))
    return match.group(1) if match else None


class Receipt:
    def __init__(self, cfg: Config, sys_: System, target: str | None, mode: str) -> None:
        self.cfg, self.sys = cfg, sys_
        now = sys_.now()
        self.value: dict[str, Any] = {"schema": SCHEMA, "mode": mode, "target": target,
                                      "orchestrator_generation": orchestrator_generation(),
                                      "started_at": _iso(now), "steps": [], "status": "running",
                                      "pid": os.getpid(),
                                      "pid_start": sys_.process_start(os.getpid())}
        stamp = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.path = cfg.state_dir / "attempts" / f"{stamp}-{(target or 'none')[:12]}.json"

    def step(self, name: str, detail: str = "", ok: bool = True) -> None:
        self.value["steps"].append({"at": _iso(self.sys.now()), "step": name,
                                    "ok": ok, "detail": detail[:2000]})
        mark = "" if ok else ("REFUSED " if name == "refused" else "FAILED ")
        print(f"self-update: {mark}{name}{': ' + detail if detail else ''}", flush=True)
        if self.value["mode"] == "apply" and self.value["status"] == "running":
            # On disk from the first step, so a SIGKILL leaves a receipt the
            # next run can find and recover instead of nothing at all.
            _write_json(self.path, self.value)

    def finish(self, status: str, error: str = "") -> None:
        self.value.update(status=status, error=error or None, finished_at=_iso(self.sys.now()))
        _write_json(self.path, self.value)
        if self.value["mode"] != "apply" or status not in TERMINAL_STATUSES:
            # A plan or a refusal changed nothing; it must never overwrite (and
            # so hide) the record of the last real attempt.
            return
        _write_json(self.cfg.state_dir / "last.json", {
            "status": status, "target": self.value["target"], "error": error or None,
            "at": self.value["finished_at"], "receipt": str(self.path),
            "host_off": bool(self.value.get("host_off")),
            "pool_state": self.value.get("pool_state")})


def _attempts(state_dir: Path) -> list[tuple[Path, dict]]:
    rows = []
    for path in sorted((state_dir / "attempts").glob("*.json")):
        value = _read_json(path)
        if value is not None:
            rows.append((path, value))
    return rows


def _recovery_receipt(cfg: Config, sys_: System, path: Path | None = None,
                      value: dict | None = None) -> Receipt:
    """Build the receipt adapter used by early recovery's shared pool-on path."""
    if path is not None and value is not None:
        receipt = Receipt.__new__(Receipt)
        receipt.cfg, receipt.sys, receipt.path, receipt.value = cfg, sys_, path, value
        return receipt
    return Receipt(cfg, sys_, None, "plan")


def _verified_recovery_pool_on(cfg: Config, sys_: System, receipt: Receipt, *,
                               stopped_lanes: list[str],
                               guard_owner_before: int | None) -> Result:
    """Use Run's demand-spawn and guard verification for an early recovery.

    Recovery has no update target or install arguments, but the safety proof for
    ``pool on`` is identical: every lane it names must have a live pid, and a
    configured interval guard must write a pass owned by one of those pids.
    """
    run = Run.__new__(Run)
    run.cfg, run.sys, run.receipt = cfg, sys_, receipt
    run.stopped_lanes = list(stopped_lanes)
    run.guard_owner_before = guard_owner_before
    run.spawn_failure = run.spawn_state = None
    run.spawn_failures = []
    run.terminating = False
    run.pool_on_text = ""
    if run._pool_on():
        return Result(0, run.pool_on_text, state="on")
    detail = run.spawn_failure or run.pool_on_text or "pool on failed"
    # A failed `pool on` leaves the pool off, or draining while a lane is mid-job.
    left = "draining" if run._pool_state_quiet() == "draining" else "off"
    return Result(1, run.pool_on_text, detail, run.spawn_state or left)


def _recovery_lane_spawn_alert(cfg: Config, sys_: System, value: dict,
                               result: Result, *, target: str | None) -> None:
    """Open the lane incident when early recovery cannot restore service."""
    stall = value.get("launchd_stall") or stall_since(cfg.state_dir, sys_.now())
    if result.rc == 0:
        return
    try:
        me = self_host_id(cfg)
    except (Refused, OSError, ValueError):
        me = os.uname().nodename.split(".")[0]
    detail = result.text or "recovery pool on failed"
    lane_spawn_alert(cfg, me, target or value.get("target") or "unknown", [detail],
                     rolled_back=False,
                     # The real state: a recovery `pool on` that failed leaves the pool
                     # off, or draining while a job runs, and is reported as that,
                     # never as lanes down after a rollback this path did not perform.
                     pool_state=result.state or LANES_DOWN,
                     now=sys_.now(), during_stall=bool(stall and stall != "unknown"))


def _ts(text: str | None) -> float:
    try:
        return dt.datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return 0.0


def _same_fleet_source(first: Any, second: Any) -> bool:
    """Whether two attempts selected the same profile source.

    The target commit alone is not enough for a same-generation reinstall:
    moving from the public profiles to a private source deliberately keeps the
    TartCI generation unchanged.  Older receipts have no source field, which
    is the public-source value and remains comparable to ``None``.
    """
    if not first and not second:
        return True
    if not isinstance(first, dict) or not isinstance(second, dict):
        return False
    # A new commit on the same private authority is still the same source
    # class.  The source move itself gets a fresh window when crossing the
    # public/private boundary, but a busy private authority must not make the
    # canary drain once per commit.
    return bool(first) == bool(second)


def recent_attempt(cfg: Config, target: str, now: float,
                   fleet_source: dict[str, Any] | None = None) -> str | None:
    for path, value in _attempts(cfg.state_dir):
        # A refusal changed nothing, so it does not spend the attempt.
        if (value.get("mode") != "apply" or value.get("target") != target
                or value.get("status") not in TERMINAL_STATUSES
                or not _same_fleet_source(value.get("fleet_source"), fleet_source)):
            continue
        if now - _ts(value.get("started_at")) < cfg.rate_hours * 3600:
            return f"{path.name} ({value.get('status')})"
    return None


def halt_reason(state_dir: Path) -> str | None:
    """Stop automatic attempts after same-target failures until a human clears it."""
    cleared = _ts((_read_json(state_dir / "halt-cleared.json") or {}).get("at"))
    streaks: dict[str, int] = {}
    latest_target = None
    for _, value in _attempts(state_dir):
        if value.get("mode") != "apply" or value.get("status") not in TERMINAL_STATUSES:
            continue
        if _ts(value.get("started_at")) < cleared:
            continue
        target = value.get("target") or "<legacy>"
        latest_target = target
        streaks[target] = (0 if value.get("status") == "succeeded"
                           else streaks.get(target, 0) + 1)
    streak = streaks.get(latest_target, 0)
    if latest_target is not None and streak >= MAX_CONSECUTIVE_FAILURES:
        return (f"self-update HALTED after {streak} consecutive failed attempts; read the "
                "receipts, fix the cause, then tartci fleet-macos self-update --clear-halt")
    return None


def _pause_value(state_dir: Path) -> dict | None:
    value = _read_json(state_dir / "scheduled-pause.json")
    if not isinstance(value, dict) or not value.get("reason"):
        return None
    return value


def _pause_expiry(value: dict) -> float:
    paused_at = _ts(value.get("paused_at") or value.get("at"))
    expires_at = _ts(value.get("expires_at"))
    if expires_at:
        return expires_at
    if paused_at:
        return paused_at + MAX_PAUSE_SECONDS
    return float("inf")


def scheduled_pause(state_dir: Path, now: float | None = None) -> str | None:
    value = _pause_value(state_dir)
    if value is None:
        return None
    now = time.time() if now is None else now
    paused_at = value.get("paused_at") or value.get("at")
    if now >= _pause_expiry(value):
        return (f"self-update expired pause (not blocking): paused {paused_at}, "
                f"reason: {value['reason']}; updates are not held by it")
    expiry = _pause_expiry(value)
    expires = _iso(expiry) if expiry != float("inf") else "unknown"
    return (f"self-update PAUSED by operator at {paused_at}: {value['reason']} "
            f"(expires {expires}; resume with tartci fleet-macos self-update --resume)")


def active_pause(state_dir: Path, now: float | None = None) -> str | None:
    value = _pause_value(state_dir)
    if value is None:
        return None
    now = time.time() if now is None else now
    if now >= _pause_expiry(value):
        return None
    return scheduled_pause(state_dir, now)


def record_pause_control(state_dir: Path, action: str, reason: str | None = None) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "scheduled-pause-receipts.jsonl"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"action": action, "at": _iso(time.time()),
                                 **({"reason": reason} if reason else {})},
                                sort_keys=True) + "\n")


def automatic_pause(state_dir: Path, reason: str, now: float) -> None:
    """Pause scheduled updates after a host-affecting failure until resumed."""
    _write_json(state_dir / "scheduled-pause.json",
                {"at": _iso(now), "reason": f"automatic safety pause: {reason[:500]}"})
    record_pause_control(state_dir, "auto-pause", reason[:500])


def prune_refusals(state_dir: Path, now: float) -> None:
    for path, value in _attempts(state_dir):
        if value.get("status") in ("refused", "planned") \
                and now - _ts(value.get("started_at")) > REFUSAL_RECEIPT_TTL:
            path.unlink(missing_ok=True)


# ── the procedure ──────────────────────────────────────────────────────────

def checked_in_profile(cfg: Config) -> Path:
    name = _toml(cfg.installed_profile).get("name")
    source = fleet_source.resolve(cfg.checkout)
    for path in sorted(source.profiles_dir.glob("*-macos-fleet.toml")):
        if _toml(path).get("name") == name:
            return path
    raise Refused(f"no checked-in profile named {name!r} at the target commit")


def installed_as_recorded(cfg: Config) -> dict | None:
    """The installed profile, unvalidated, when it is the very file the install recorded.

    A profile was valid when it was installed, but a later TartCI may refuse
    it: m5studio's was refused from 2026-12-20, so that host could not take the
    very update that replaces it. The install receipt's digest tells that case
    from a file that was edited or damaged since. Only for comparing lanes:
    nothing is rendered, installed or served from it.
    """
    try:
        receipt = json.loads((cfg.home / ".config/tartci/macos-fleet-install.json").read_text())
        body = cfg.installed_profile.read_bytes()
        if hashlib.sha256(body).hexdigest() != receipt.get("config_sha256"):
            return None
        data = tomllib.loads(body.decode())
    except (OSError, ValueError, AttributeError):
        return None
    lanes = data.get("lane")
    if not isinstance(lanes, list) or not lanes or not all(
            isinstance(lane, dict) and isinstance(lane.get("id"), str) for lane in lanes):
        return None
    return data


def undeclared_lane_removal_refusal(cfg: Config, target_profile: Path) -> str | None:
    """Why the target profile may not replace the installed one, or None.

    Refused before the drain: a profile that drops an installed lane without
    declaring it (`host.removed_lanes`) leaves `pool on` short of a lane and
    rolls the update back after the host was drained. A profile either side
    cannot parse is not judged here; validation reports it. The installed
    profile is the baseline of the comparison, so one that cannot be read or
    validated is refused: proceeding would skip the check. The exception is a
    file unchanged since its install (installed_as_recorded), whose lanes are
    compared as written. The same goes for the last host of a release label.
    """
    if tomllib is None:
        return None
    # macos_fleet_lanes needs tomllib at import time, so it loads only once
    # this interpreter is known to have it.
    import macos_fleet_lanes
    try:
        installed = macos_fleet_lanes.load(cfg.installed_profile)
    except Exception as exc:  # noqa: BLE001 - any load failure leaves nothing to compare against
        installed = installed_as_recorded(cfg)
        if installed is None:
            return (f"cannot compare lanes: the installed profile {cfg.installed_profile} "
                    f"failed to load ({type(exc).__name__}: {exc}). Refused before drain, "
                    "nothing stopped")
        print(f"self-update: the installed profile no longer validates ({exc}); it is "
              "unchanged since its install, so its lanes are compared as written")
    try:
        target = macos_fleet_lanes.load(target_profile)
    except Exception as exc:  # noqa: BLE001 - an unreadable target is validation's to report
        print(f"self-update: lane-removal check skipped: {type(exc).__name__}: {exc}")
        return None
    dropped = macos_fleet_lanes.undeclared_lane_removals(installed, target)
    if not dropped:
        others = []
        for path in sorted(target_profile.parent.glob(macos_fleet_lanes.FLEET_PROFILE_GLOB)):
            if path == target_profile:
                continue
            try:
                others.append(macos_fleet_lanes.load(path))
            except Exception as exc:  # noqa: BLE001 - counts as serving nothing
                print(f"self-update: {path.name} not counted as serving: {exc}")
        lost = macos_fleet_lanes.undeclared_release_label_losses(installed, target, others)
        if lost:
            return (f"the target profile drops release label(s) {', '.join(lost)}, which no "
                    "other host serves; a release would wait forever. Give another host or a "
                    "host-native runner the label, or add it to `removed_release_labels` in "
                    "the [host] table if that is intended. Refused before drain, nothing stopped")
        return None
    return (f"the target profile drops installed lane(s) {', '.join(dropped)} without declaring "
            "them; add them to `removed_lanes` in its [host] table if that is intended, "
            "or restore them. Refused before drain, nothing stopped")


def relay_enabled(cfg: Config) -> bool:
    try:
        return bool((_toml(cfg.network_profile).get("http_connect_relay") or {}).get("enabled"))
    except (OSError, Refused):
        return False
    except ValueError:
        return True  # unreadable profile: run reconcile, which will say why


def tartci(cfg: Config, sys_: System, *args: str, timeout: float = 900,
           repository: str | None = None) -> Result:
    """The TARGET commit's tartci, run from the managed checkout."""
    return sys_.run(["./tartci", *args], cwd=str(cfg.checkout), env=census_env(repository),
                    timeout=timeout)


def handoff_target_orchestrator(cfg: Config, target: str, *,
                                apply: bool, scheduled: bool, refresh: bool) -> bool:
    """Run the target checkout's orchestration code before sealed builds.

    A sealed launcher starts the self-update script copied into its installed
    generation.  That copy may predate a launcher verification fix and can
    therefore reject the target's corrected bundle forever.  Once the
    authenticated checkout is detached at the selected target, hand off to
    its own dispatcher.  The environment marker prevents the target copy from
    handing off to itself again.
    """
    if (not apply or refresh
            or os.environ.get("TARTCI_SELF_UPDATE_TARGET_ORCHESTRATOR") == "1"):
        return False
    if orchestrator_generation() is None:
        return False
    if launch_helper(cfg) is None:
        return False
    dispatcher = cfg.checkout / "tartci"
    args = [str(dispatcher), "fleet-macos", "self-update", "--apply",
            "--target", target, "--home", str(cfg.home)]
    if scheduled:
        args.append("--scheduled")
    # The checkout was authenticated and detached immediately before this
    # call. Replace the installed-generation process so launchd's signal
    # reaches the real orchestrator and its output remains attached.
    environment = {**os.environ, "TARTCI_SELF_UPDATE_TARGET_ORCHESTRATOR": "1"}
    os.execve(str(dispatcher), args, environment)
    return True  # only reachable under the unit-test execve stub


def installed_tartci(cfg: Config, sys_: System, *args: str, timeout: float = 900) -> Result:
    """The INSTALLED shim, run from $HOME (never a checkout)."""
    return sys_.run([str(cfg.shim), *args], cwd=str(cfg.home), env=census_env(),
                    timeout=timeout)


# The pool transitions whose last entry in manual-changes.log says who left the
# pool out of service. A refused change changed nothing.
POOL_CHANGE_ACTIONS = ("pool on", "pool off", "pool drain", "pool undrain")
SELF_UPDATE_PARENT = "fleet_self_update.py"


def manual_change_log_path(cfg: Config) -> Path:
    """manual_change_log.py's log, under this host's home (tests move it)."""
    return Path(os.environ.get("TARTCI_MANUAL_CHANGE_LOG")
                or cfg.home / "Library" / "Logs" / "tartci" / "manual-changes.log")


def pool_set_by(cfg: Config) -> tuple[str, str | None, str]:
    """(who made the last pool change, its action, the evidence): who is
    "self-update" when a fleet_self_update.py process is among its parents,
    "operator" for any other caller, "unknown" (action None) when the log is
    missing or names no change.
    """
    path = manual_change_log_path(cfg)
    try:
        lines = path.read_text(errors="replace").splitlines()[-500:]
    except OSError as exc:
        return "unknown", None, f"{path} unreadable ({type(exc).__name__})"
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict) or row.get("action") not in POOL_CHANGE_ACTIONS:
            continue
        if str(row.get("outcome") or "").startswith("refused"):
            continue
        parents = row.get("parents") if isinstance(row.get("parents"), list) else []
        commands = " ".join(str(p.get("command") or "") for p in parents if isinstance(p, dict))
        who = "self-update" if SELF_UPDATE_PARENT in commands else "operator"
        return (who, str(row.get("action")),
                f"`{row.get('action')}` at {row.get('ts')} via {row.get('via') or '?'}")
    return "unknown", None, f"no pool change recorded in {path}"


def prior_pool(cfg: Config, sys_: System) -> dict:
    """This host's pool before the update touches it, and who left it so.

    `held` is a host an operator (or an unattributable change) took out of
    service: an update installs on it with the pool off and never turns it on,
    so the operator's off survives the update, its rollback and its recovery.
    A host this self-update machinery itself left out (a drain or off whose
    parent was fleet_self_update.py), or whose operator last asked for it on,
    is not held: it comes back on as before.
    m5, 2026-11-28: an operator `pool off` for travel was followed by a
    self-update's drain, off and `pool on`, and the host booted 58 VMs.
    """
    status = installed_tartci(cfg, sys_, "pool", "status", "--json")
    try:
        value = json.loads(status.out)
        state = str(value.get("state") or "unknown")
        participating = value.get("participating") is True
    except (json.JSONDecodeError, AttributeError):
        state, participating = "unknown", False
    if state == "on" and participating:
        return {"state": "on", "participating": True, "set_by": None, "held": False,
                "evidence": "serving"}
    who, action, evidence = pool_set_by(cfg)
    # Held: the operator's last change took the host out (an off or a drain),
    # or nothing says who did. An operator's `pool on` or `undrain` that left
    # it out (a `pool on` that failed rolls back to off) asked for service,
    # so the update brings it on as before.
    held = who == "unknown" or (who == "operator" and action in ("pool off", "pool drain"))
    return {"state": state, "participating": participating, "set_by": who,
            "action": action, "held": held, "evidence": evidence}


def describe_prior(prior: dict) -> str:
    part = 1 if prior.get("participating") else 0
    if not prior.get("held"):
        by = f" (set by {prior['set_by']})" if prior.get("set_by") else ""
        return f"{prior.get('state')}, participation {part}{by}"
    return (f"{prior.get('state')}, participation {part}, held by "
            f"{prior.get('set_by')} ({prior.get('evidence')})")


def _alive(sys_: System, pid: Any, start: Any) -> bool:
    return isinstance(pid, int) and start is not None and sys_.process_start(pid) == start


def owner_belongs_to_lane(sys_: System, owner: int, lane_pid: int) -> bool:
    """Accept a guard supervisor that is the launcher or its child process."""
    current = owner
    for _ in range(8):
        if current == lane_pid:
            return True
        try:
            parent = sys_.process_parent(current)
        except Exception:  # noqa: BLE001 - an unreadable ancestry is not proof
            return False
        if parent is None or parent == current:
            return False
        current = parent
    return False


RESTORE_MARKER_NAME = "restore-active.json"


def live_restore_marker(cfg: Config, sys_: System) -> dict | None:
    """The marker of a running --restore-snapshot, or None. A dead holder's marker is stale."""
    marker = _read_json(cfg.state_dir / RESTORE_MARKER_NAME)
    if marker is not None and _alive(sys_, marker.get("pid"), marker.get("pid_start")):
        return marker
    return None


def previous_run_state(cfg: Config, sys_: System) -> tuple[str | None, list[Path]]:
    """(refusal, interrupted receipts).

    An installer that outlived its self-update (recorded in installer.json) or
    a self-update that is still running refuses this run. A receipt still
    "running" whose process is gone was killed (launchd SIGKILL after
    ExitTimeOut) and must be recovered.
    """
    restoring = live_restore_marker(cfg, sys_)
    if restoring is not None and restoring.get("pid") != os.getpid():
        return (f"a --restore-snapshot is running (pid {restoring.get('pid')}); it owns the "
                "shared checkout and the installed generation until it finishes"), []
    installer = _read_json(cfg.state_dir / "installer.json")
    if installer and isinstance(installer.get("pgid"), int) and sys_.group_alive(installer["pgid"]) \
            and _alive(sys_, installer["pgid"], installer.get("start")):
        return (f"a previous self-update's installer is still running (pgid {installer['pgid']}, "
                f"started {installer.get('start')}); wait for it to exit, then run "
                "tartci fleet-macos self-update --verify"), []
    interrupted = []
    for path, value in _attempts(cfg.state_dir):
        if value.get("mode") != "apply" or value.get("status") != "running":
            continue
        if _alive(sys_, value.get("pid"), value.get("pid_start")):
            return (f"another self-update is running (pid {value.get('pid')}, receipt "
                    f"{path.name})"), []
        interrupted.append(path)
    return None, interrupted


def recover_interrupted(cfg: Config, sys_: System, paths: list[Path]) -> None:
    """Finish receipts of runs that were killed: re-pin, pool on, record, count."""
    for path in paths:
        value = _read_json(path) or {}
        target, previous = value.get("target"), value.get("previous")
        if not any(step.get("step") == "announce" for step in value.get("steps", [])):
            # Killed during the read-only gates: nothing on the host changed.
            message = (f"interrupted before any change (pid {value.get('pid')} was killed); "
                       "nothing to recover")
            value.update(status="refused", error=message, finished_at=_iso(sys_.now()))
            _write_json(path, value)
            print(f"self-update: {message} ({path.name})")
            continue
        notes = []
        try:
            running = installed_commit(cfg)[0]
        except Refused:
            running = None
        pin = Path(value["pin_path"]) if value.get("pin_path") else None
        source = None
        if pin is not None:
            if running == target and value.get("approval"):
                source = Path(value["approval"])
            elif running == previous and value.get("snapshot"):
                source = Path(value["snapshot"]) / "approved.sha256"
            if source is not None and source.is_file():
                tmp = pin.with_name(f".{pin.name}.new")
                tmp.write_text(source.read_text())
                os.chmod(tmp, 0o600)
                os.replace(tmp, pin)
                notes.append(f"pin re-matched to the live launcher ({str(running)[:12]})")
        pending = _read_json(cfg.state_dir / tart_pin.PENDING)
        on = None
        prior = value.get("pool_prior") if isinstance(value.get("pool_prior"), dict) else {}
        held = bool(prior.get("held"))
        if held:
            # The killed run found the pool held off by an operator and never
            # turned it on: neither does its recovery.
            notes.append(f"pool left OFF as {prior.get('set_by')} set it (held; no pool on)")
            value["pool_restored"] = {"prior": prior.get("state"),
                                      "prior_participating": bool(prior.get("participating")),
                                      "set_by": prior.get("set_by"), "held": True,
                                      "restored": "off", "ok": True}
        elif pending is not None:
            # Killed mid Tart upgrade: which Tart is linked is unknown. Hold
            # the host OFF rather than serve on it.
            notes.append(f"HOST HELD OFF: killed mid Tart upgrade ({pending.get('installed')} -> "
                         f"{pending.get('pin')}); {TART_RECOVERY}")
        else:
            stopped_lanes = value.get("stopped_lanes")
            if not isinstance(stopped_lanes, list) or not all(isinstance(label, str)
                                                               for label in stopped_lanes):
                # Receipts written before stopped_lanes was persisted are
                # treated conservatively: an unnamed pool-on cannot claim the
                # lanes this interrupted run may have stopped are healthy.
                stopped_lanes = ["<unknown interrupted lane>"]
            guard_owner = recovery_guard_owner(cfg, sys_, value)
            receipt = _recovery_receipt(cfg, sys_, path, value)
            on = _verified_recovery_pool_on(cfg, sys_, receipt,
                                            stopped_lanes=stopped_lanes,
                                            guard_owner_before=guard_owner)
            _recovery_lane_spawn_alert(cfg, sys_, value, on, target=target)
            notes.append("host is on" if on.rc == 0
                         else (f"host is on but recovery verification failed: {on.text[:200]}"
                               if on.state in (LANES_DOWN, GUARD_DOWN)
                               else f"HOST LEFT {(on.state or 'off').upper()}: pool on failed: "
                                    f"{on.text[:200]}"))
        message = (f"interrupted: the self-update process (pid {value.get('pid')}) was killed "
                   f"during {value['steps'][-1]['step'] if value.get('steps') else 'start'}; "
                   f"host runs {str(running)[:12]}; " + "; ".join(notes)
                   + "; run tartci fleet-macos self-update --verify")
        value.setdefault("steps", []).append({"at": _iso(sys_.now()), "step": "interrupted",
                                              "ok": False, "detail": message})
        value.update(status="failed", error=message, finished_at=_iso(sys_.now()))
        _write_json(path, value)
        left_off = pending is not None or on is None or (on.rc != 0 and on.state not in
                                                         (LANES_DOWN, GUARD_DOWN))
        _write_json(cfg.state_dir / "last.json", {"status": "failed", "target": target,
                                                  "error": message, "at": value["finished_at"],
                                                  "receipt": str(path),
                                                  "host_off": left_off and not held,
                                                  "pool_state": (on.state if on else None)
                                                  or ("off" if left_off else "on")})
        if pending is not None:
            tart_pin.hold(cfg.state_dir, sys_.now(), message)
        print(f"self-update: FAILED (recovered interrupted run): {message}", file=sys.stderr)
    marker = _read_json(cfg.state_dir / "active.json")
    if marker is not None and not _alive(sys_, marker.get("pid"), marker.get("pid_start")):
        (cfg.state_dir / "active.json").unlink(missing_ok=True)


def recover_left_off(cfg: Config, sys_: System) -> dict:
    """Before any update logic: put back in service a host a failed update left OFF.

    `pool on` for the generation installed now, backed off to one attempt per
    host_off.RECOVERY_BACKOFF_SECONDS. It installs nothing, so the same-target
    guard does not apply; it is what stood between m3 and six hours OFF.
    """
    import host_off  # noqa: PLC0415 - sibling module

    def pool_on() -> tuple[int, str]:
        last = _read_json(cfg.state_dir / "last.json") or {}
        prior_path = Path(last["receipt"]) if isinstance(last.get("receipt"), str) else None
        prior = _read_json(prior_path) if prior_path is not None else None
        receipt = _recovery_receipt(cfg, sys_)
        # A host_off record means a prior update stopped service. New receipts
        # persist the exact set; old records are conservative when pool on
        # names nothing. The current guard owner activates the same post-on
        # guard proof used by Run._pool_on.
        stopped = prior.get("stopped_lanes") if isinstance(prior, dict) else None
        if not isinstance(stopped, list) or not all(isinstance(label, str) for label in stopped):
            stopped = ["<unknown left-off lane>"]
        owner = recovery_guard_owner(cfg, sys_, prior if isinstance(prior, dict) else {})
        result = _verified_recovery_pool_on(cfg, sys_, receipt,
                                            stopped_lanes=stopped,
                                            guard_owner_before=owner)
        _recovery_lane_spawn_alert(cfg, sys_, prior or {}, result,
                                   target=(prior or {}).get("target") if isinstance(prior, dict)
                                   else None)
        state = result.state or ("on" if result.rc == 0 else "off")
        last.update(host_off=result.rc != 0 and state not in (LANES_DOWN, GUARD_DOWN),
                    pool_state=state)
        _write_json(cfg.state_dir / "last.json", last)
        return result.rc, result.text

    last_value = _read_json(cfg.state_dir / "last.json") or {}
    needs_recovery = bool(last_value.get("host_off")) or \
        last_value.get("pool_state") in (LANES_DOWN, GUARD_DOWN)
    if not needs_recovery:
        return {"attempted": False, "ok": None, "reason": "not left off"}
    status = installed_tartci(cfg, sys_, "pool", "status", "--json")
    try:
        pool_state = str(json.loads(status.out).get("state") or "unknown")
    except (json.JSONDecodeError, AttributeError):
        pool_state = "unknown"
    if pool_state == "on" and last_value.get("pool_state") in (LANES_DOWN, GUARD_DOWN):
        rc, text = pool_on()
        outcome = {"attempted": True, "ok": rc == 0,
                   "reason": "pool on verified" if rc == 0 else text}
    else:
        outcome = host_off.recover(cfg.state_dir, host_off.pool_state_file(cfg.home), pool_on,
                                   now=sys_.now(), who="self-update", pool_state=pool_state)
    if outcome["attempted"]:
        word = "ON again" if outcome["ok"] else "STILL OFF"
        print(f"self-update: host was left OFF by a failed update; pool on: {word} "
              f"({outcome['reason']})")
    return outcome


def rollback_target_error(cfg: Config, sys_: System, helper: dict, app: Path, profile: Path,
                          pin: str) -> str | None:
    """Why `app` (the live launcher, or its rollback snapshot) does not verify against `pin`
    and `profile`, or None when it does. A rollback reinstalls exactly this bundle."""
    policy = sys_.run(["python3", "-c",
                       "import sys; sys.path.insert(0, 'scripts'); "
                       "import macos_launcher_identity as m; "
                       "print(m.profile_policy_digest(sys.argv[1]))",
                       str(profile)], cwd=str(cfg.checkout))
    if installed_layout(cfg) == "v2":
        check = sys_.run(["python3", "scripts/macos_launcher_identity.py", "verify-v2", str(app),
                          "--identifier", str(helper.get("identifier", "")),
                          "--team-id", str(helper.get("team_id", "")),
                          "--sha256", pin, "--profile", str(profile)],
                         cwd=str(cfg.checkout))
    else:
        check = sys_.run(["python3", "scripts/macos_launcher_identity.py", "verify", str(app),
                          "--identifier", str(helper.get("identifier", "")),
                          "--team-id", str(helper.get("team_id", "")),
                          "--sha256", pin, "--profile-policy-sha256", policy.out.strip()],
                         cwd=str(cfg.checkout))
    if policy.rc != 0 or check.rc != 0:
        # Never an empty string: a silent nonzero exit is still a failure, and
        # callers test `is not None` (tartci#1566 HOLD 1566-r1-f2).
        return ((check.text or policy.text)[:300]
                or f"verification exited nonzero without a diagnostic (policy rc {policy.rc}, "
                   f"verify rc {check.rc})")
    return None


SELF_UPDATE_LABEL = "com.danielraffel.tartci.self-update"
HANDOFF_KICK_TIMEOUT = 30
# Run on each peer after this host's turn succeeded, or after it gave up a
# published queue place (step-aside, unread-peer deferral): start that peer's
# scheduled self-update now when it has a queue ticket file (published or
# kept aside; a stale one costs one extra ordinary run), instead of at its
# next StartInterval tick, up to 30 min later. A kick is a demand spawn, so it
# starts the peer's run even while its launchd timers are stalled, and that run
# demand-spawns its own lanes back (Run._demand_spawn).
# Plain `kickstart` is a no-op on a job that is already running; `-k` would
# SIGTERM a peer mid-drain or mid-install and is never used. The peer's plist
# has not changed, so the cached-spec rule in launchd/README.md (bootout +
# bootstrap after a plist edit) does not apply.
HANDOFF_KICK_COMMAND = (
    'd="${TARTCI_HOME:-$HOME/.tartci}/state/self-update"; '
    'if test -s "$d/waiting.json" || test -s "$d/' + STEPPED_ASIDE_NAME + '"; then '
    'launchctl kickstart "gui/$(id -u)/' + SELF_UPDATE_LABEL + '" && echo "kickstart sent"; '
    'else echo "nothing queued"; fi')


def kick_waiting_peers(cfg: Config, sys_: System, me: str, receipt: Receipt) -> None:
    """Start every queued peer's next attempt now.

    Best effort and once per turn. It never changes this run's result. It runs
    after a real success with this host's update marker gone, so a failed
    canary never speeds up the rest of the fleet, and after this host gave up a
    published queue place (a step-aside or an unread-peer deferral), which its
    callers check. The peers still take turns through the queue and announce
    protocol as on any tick.
    """
    outcomes = []
    for peer, target in sorted(published_peers(cfg, sys_).items()):
        if peer == me:
            continue
        ssh = peer_ssh(target)
        if ssh is None:
            outcomes.append(f"{peer}: {refused_destination(peer, target)}")
            continue
        result = sys_.run([*ssh, HANDOFF_KICK_COMMAND], timeout=HANDOFF_KICK_TIMEOUT)
        said = (result.out or "").strip().splitlines()
        outcomes.append(f"{peer}: " + (said[-1] if result.rc == 0 and said else
                                       f"kick failed (exit {result.rc}): {result.text[:120]}"))
    receipt.step("handoff-kick", "; ".join(outcomes) or "no peers")
    _write_json(receipt.path, receipt.value)


def hand_off_after_withdrawal(cfg: Config, sys_: System, me: str, receipt: Receipt) -> None:
    """Start the queued peers' next attempt after this host gave up a
    published queue place (a step-aside or an unread-peer deferral): they
    would otherwise wait for their next scheduled tick. Best effort."""
    try:
        kick_waiting_peers(cfg, sys_, me, receipt)
    except Exception as exc:  # noqa: BLE001 - best effort; the refusal stands
        print(f"self-update: handoff-kick skipped: {type(exc).__name__}: {exc}")


def plan_or_apply(cfg: Config, sys_: System, *, apply: bool, target_ref: str,
                  explicit: bool = False, scheduled: bool = False,
                  reinstall: bool = False, anchor_override: bool = False) -> int:
    now = sys_.now()
    prune_refusals(cfg.state_dir, now)
    # The last measured skew, for the behind-main alert on the paths that
    # return before measuring it (blocked, interrupted, checkout refused).
    last_skew = _read_json(cfg.state_dir / "skew.json") or {}
    if apply and scheduled:
        stuck_alarm(cfg, now)

    def early_alert() -> None:
        if not apply or not scheduled:
            return
        skew = (last_skew if behind_main_seconds(last_skew, cfg.soak_seconds, now) is not None
                else _read_json(cfg.state_dir / BEHIND_SKEW_NAME) or {})
        try:
            running = installed_commit(cfg)[0]
        except Exception:  # noqa: BLE001 - without proof, do not alert from stale skew
            return
        if not skew.get("installed") or skew["installed"] != running:
            return  # measured before an install moved the host, or lacks provenance
        behind_alert_for_apply(cfg, skew, now, scheduled=scheduled)
    blocked, interrupted = previous_run_state(cfg, sys_)
    if blocked:
        print(f"self-update: REFUSED: {blocked}")
        early_alert()
        return EXIT_REFUSED
    if interrupted:
        if not apply:
            print(f"self-update: {len(interrupted)} interrupted run(s) would be recovered first: "
                  + ", ".join(p.name for p in interrupted))
        else:
            recover_interrupted(cfg, sys_, interrupted)
            early_alert()
            return EXIT_FAILED
    if apply:
        recover_left_off(cfg, sys_)
        finish_pending_fixes(cfg)
    # Resolve launcher layout before reading the installed generation or any
    # selected source. A missing receipt must still refuse when the helper app
    # on disk proves that this host runs v2.
    try:
        planned_layout(cfg)
    except Refused as exc:
        reason = f"launcher layout: {exc}" if not str(exc).startswith("launcher layout:") else str(exc)
        if apply:
            receipt = Receipt(cfg, sys_, None, "apply")
            receipt.step("refused", reason, ok=False)
            receipt.finish("refused", reason)
        else:
            print(f"self-update: REFUSED {reason}")
        early_alert()
        return EXIT_REFUSED
    try:
        installed, source = installed_commit(cfg)
        previous_fleet_source = installed_fleet_source_record(cfg)
        if fleet_source_receipt_is_configured(cfg) and previous_fleet_source is None:
            raise Refused("installed private-source receipt lacks the source root and repository; "
                          "refusing a source move until the host is reinstalled from a complete "
                          "source receipt")
        refresh_checkout(cfg, sys_)
        selected_source = sync_fleet_source(cfg, sys_, write=apply)
    except NotManaged as exc:
        print(f"self-update: not applicable: {exc}")
        _write_json(cfg.state_dir / "skew.json", {"state": "not_applicable", "reason": str(exc),
                                                  "measured_at": _iso(now)})
        return EXIT_UNKNOWN
    except Refused as exc:
        print(f"self-update: UNKNOWN: {exc}")
        _write_json(cfg.state_dir / "skew.json", {"state": "unknown", "reason": str(exc),
                                                  "measured_at": _iso(now)})
        early_alert()
        return EXIT_UNKNOWN
    try:
        skew = measure_skew(cfg, sys_, installed, now, target_ref, explicit=explicit)
    except Refused as exc:
        # Repository authentication is a normal preflight refusal.  Keep the
        # scheduled agent alive and leave an attempt receipt behind instead of
        # allowing a refusal from configured_repository() to escape as a
        # traceback before Receipt has been created.
        reason = str(exc)
        skew = {"state": "unknown", "reason": reason, "measured_at": _iso(now),
                "installed": installed}
        _write_json(cfg.state_dir / "skew.json", skew)
        receipt = Receipt(cfg, sys_, installed, "apply" if apply else "plan")
        receipt.value["previous"] = installed
        receipt.step("refused", reason, ok=False)
        receipt.finish("refused", reason)
        print(f"self-update: REFUSED {reason}")
        early_alert()
        return EXIT_REFUSED
    _write_json(cfg.state_dir / "skew.json", skew)
    print(f"self-update: installed {installed[:12]} ({source})")
    if selected_source:
        print(f"self-update: fleet source {selected_source['repository']}"
              f"@{selected_source['commit'][:12]} (installed from "
              f"{_source_name(installed_fleet_source_commit(cfg))}; {selected_source['why']})")
    print(f"self-update: {render_skew(skew)}")
    if apply:
        behind_alert_for_apply(cfg, skew, now, scheduled=scheduled)
    if skew.get("explicit"):
        print(f"self-update: selected {skew.get('selected_target') or 'none'} "
              f"(requested {skew.get('requested_target')}; {skew.get('selection_reason', 'same')})")
        if skew["state"] in ("soaking", "unverified"):
            print(f"self-update: REFUSED explicit target {skew.get('requested_target')}: "
                  f"{skew.get('selection_reason')}")
            return EXIT_REFUSED
    if skew["state"] in ("unknown", "diverged"):
        return EXIT_UNKNOWN
    target = skew.get("target")
    refresh = None
    if reinstall:
        # The operator's own request: reinstall the generation this host runs,
        # with the current settings (a removed [fleet_source], say), through the
        # same drain, install, pool-on and verify path as any update. It never
        # takes a NEW private source: that waits for the canary and its soak.
        recorded = installed_fleet_source_record(cfg) or {}
        if selected_source and ((selected_source.get("repository"), selected_source.get("commit"))
                                != (recorded.get("repository"), recorded.get("commit"))):
            reason = (f"--reinstall-current refused: it would install private source "
                      f"{selected_source.get('repository')}@{str(selected_source.get('commit'))[:12]} "
                      f"(installed from "
                      + (f"{recorded['repository']}@{recorded['commit'][:12]}" if recorded
                         else "the public profiles")
                      + "), which only a canary-gated update may do. "
                      "It reinstalls on the installed source, or moves to the public profiles "
                      "when [fleet_source] is removed. Fix: wait for the normal update, or "
                      "remove [fleet_source] to go public")
            print(f"self-update: REFUSED {reason}")
            return EXIT_REFUSED
        target = installed
        refresh = ("operator requested --reinstall-current: reinstall the installed "
                   "generation with the current settings")
        print(f"self-update: same-generation reinstall requested: {installed[:12]}")
    elif not target:
        refresh = refresh_reason(cfg, sys_)
        # A private-source change is a same-generation install. It must not
        # wait for an unrelated TartCI commit to finish its soak: the running
        # code is unchanged, while the selected profile bytes still need to
        # reach the installed generation. The ordinary TartCI target remains
        # gated by its own skew state below.
        source_moved = bool(refresh and refresh.startswith("fleet source moved to "))
        if refresh and (source_moved and skew["state"] in ("current", "soaking", "behind", "unverified")
                        or not source_moved and skew["state"] == "current"):
            target = installed
            print(f"self-update: same-generation reinstall needed: {refresh}")
    if not target:
        clear_waiting(cfg)
        print("self-update: nothing to do" + {
            "soaking": " (undeployed commits are still soaking)",
            "unverified": " (no soaked commit has green checks)"}.get(skew["state"], ""))
        return EXIT_NOTHING
    if apply:
        refusal = fleet_refusal_reason(cfg, sys_, target)
        if refusal:
            print(f"self-update: REFUSED: {refusal}", file=sys.stderr)
            return EXIT_REFUSED
    receipt = Receipt(cfg, sys_, target, "apply" if apply else "plan")
    receipt.value.update(requested_target=skew.get("requested_target"),
                         selected_target=skew.get("selected_target"),
                         explicit=bool(skew.get("explicit")),
                         soak_until=skew.get("soak_until"))
    receipt.value["previous"] = installed
    receipt.value["refresh"] = refresh
    receipt.value["fleet_source"] = selected_source
    try:
        if apply and launch_helper(cfg) is not None:
            _checkout(cfg, sys_, target)
        if handoff_target_orchestrator(cfg, target, apply=apply, scheduled=scheduled,
                                       refresh=bool(refresh)):
            return EXIT_OK
    except (FileNotFoundError, PermissionError) as exc:
        reason = f"target dispatcher unavailable: {type(exc).__name__}: {exc}"
        receipt.step("refused", reason, ok=False)
        receipt.finish("refused", reason)
        print(f"self-update: REFUSED {reason}", file=sys.stderr)
        return EXIT_REFUSED
    try:
        me = self_host_id(cfg)
        # Observe peers before any later gate can defer this run.  In
        # particular, capacity-floor and installer checks may refuse before
        # the queue decision below; skipping the survey there meant a dead
        # peer never accumulated its unreadable-read streak and every host
        # could wait forever for a fresh report.  Plans remain read-only.
        survey = survey_peers(cfg, sys_, me, record=apply)
        if apply:
            paused = active_pause(cfg.state_dir, now)
            if paused:
                raise Refused(paused)
            halted = halt_reason(cfg.state_dir)
            if halted:
                raise Refused(halted)
            tart_held = tart_hold_refusal(cfg, sys_)
            if tart_held:
                raise Refused(tart_held)
            # An operator's --reinstall-current is not a retry of an automatic
            # attempt, so the attempt rate does not hold it back.
            # A private-source move is a same-generation refresh. Its target
            # commit is unchanged, so the normal commit rate limiter would
            # mistake the earlier generation update for a repeated refresh
            # and strand the new profile source for the full backoff window.
            source_refresh = bool(refresh and refresh.startswith("fleet source moved to "))
            prior = (None if reinstall
                     else recent_attempt(cfg, target, now, selected_source))
            # A successful generation update is the harmless prior attempt
            # that must not block a private-source refresh. Failed or rolled
            # back refreshes retain the normal backoff so a broken source
            # cannot churn the fleet.
            if source_refresh and prior and prior.endswith("(succeeded)"):
                prior = None
            if prior:
                raise Refused(f"already attempted {target[:12]} within {cfg.rate_hours}h: {prior}")
        pool_prior = prior_pool(cfg, sys_)
        receipt.value["pool_prior"] = pool_prior
        receipt.step("pool-prior", describe_prior(pool_prior))
        if pool_prior["held"] and pool_prior["state"] != "off":
            # Only an off host can be updated without changing its pool: the
            # installer needs it off, and putting a drained or opted-out host
            # back as it was would open admission on the way. Left exactly as
            # the operator set it until they turn it on or off.
            raise HostFault(f"pool is {describe_prior(pool_prior)}; an update would have to "
                            "change it, so this host is not updated until the operator turns "
                            "the pool on or off")
        layout = planned_layout(cfg)
        consent = (launcher_change_refusal(cfg, target, installed, bool(refresh))
                   if layout != "v2" else None)
        auto_ack = False
        live_team = None
        if consent is not None:
            live_bundle = launch_helper(cfg)["path"]
            auto_ack = auto_acknowledge(cfg, sys_, receipt, target, refresh, key=target,
                                        team=None, live_bundle=live_bundle)
            if auto_ack:
                consent = None
                live_team = receipt.value["launcher_ack"]["installed_team_id"]
        if apply:
            launcher_consent_alert(cfg, me, target, installed, consent, now)
        if consent is not None:
            raise Refused(consent)
        if apply and scheduled:
            sys_.sleep(stagger_seconds(me))
        _checkout(cfg, sys_, target)
        receipt.step("checkout", f"{cfg.checkout} detached at {target}")
        profile = checked_in_profile(cfg)
        removed = undeclared_lane_removal_refusal(cfg, profile)
        if removed:
            raise Refused(removed)
        canary_refusal = anchor_canary_reason(cfg, sys_, me, target, profile,
                                              override=anchor_override)
        if canary_refusal:
            raise Refused(canary_refusal)
        for name, args in (
                ("support-manifest", ["support-manifest", "write", "--root", ".",
                                      "--output", ".tartci-support-manifest.json"]),
                ("validate", ["fleet-macos", "validate", str(profile), "--check-reserve"])):
            result = tartci(cfg, sys_, *args)
            if result.rc != 0:
                raise Refused(f"{name} failed: {result.text}")
            receipt.step(name)
        helper = launch_helper(cfg)
        bundle = approval = None
        identity = None
        change = None
        if helper is not None and (not refresh or layout == "v2"):
            with tempfile.TemporaryDirectory() as scratch:
                live_identity = extract_signing_identity(sys_, Path(helper["path"]), Path(scratch))
                receipt.step("signing-keychain", unlock_signing_keychain(sys_, cfg.home))
                identity = (choose_signer(sys_, cfg.home, live_identity) if layout == "v2"
                            else live_identity)
                signing_probe(sys_, identity, Path(scratch), keychain_args(cfg.home))
            if layout == "v2":
                change = v2_launcher_change(cfg, sys_, helper, profile, identity, live_identity)
                receipt.step("launcher", change.describe())
                ack = v2_ack_refusal(cfg, change)
                if ack is not None:
                    auto_ack = auto_acknowledge(
                        cfg, sys_, receipt, target, refresh, key=change.ack, team=change.team,
                        live_bundle=helper["path"], live_team=change.live_team,
                        why_not=("a move from launcher v1 to v2 is acknowledged by a person"
                                 if change.live_layout != "v2" else None))
                    if auto_ack:
                        ack = None
                        live_team = change.live_team
                if apply:
                    launcher_consent_alert(cfg, me, target, installed, ack, now)
                if ack is not None:
                    raise Refused(ack)
            receipt.step("signing", f"{'would sign' if not apply else 'will sign'} "
                         + ("a sealed launcher" if layout != "v2" else
                            "the launch set" + (" and a new launcher" if change.changed else ""))
                         + f" with {identity} (a timestamped signing probe with it succeeded)")
        install_args = ["fleet-macos", "install", str(profile), "--support-source", ".",
                        "--support-manifest", ".tartci-support-manifest.json"]
        if helper is not None and layout == "v2":
            keychain = signing_keychain(cfg.home)
            if not keychain:
                raise Refused("launcher v2 signs every launch set through the dedicated signing "
                              "keychain, and keychain.env names none; run `pulp ship doctor`")
            install_args += ["--launch-set-identity", str(identity),
                             "--launch-set-keychain", keychain]
            check_support_agent_templates(cfg, sys_, profile, target)
        repository = configured_repository(cfg, sys_)
        print(f"self-update: repository={repository}")
        if helper is None:
            dry = tartci(cfg, sys_, *install_args, repository=repository)
            if dry.rc != 0:
                raise Refused(f"install dry-run failed: {dry.text}")
            receipt.step("install-dry-run", "ok")
        else:
            # Authenticate the repository and exact support commit while the
            # host is still serving. Only approval-pin dependent validation is
            # allowed to wait until after drain and the pin move.
            preflight = tartci(cfg, sys_, *install_args, "--preflight", repository=repository)
            if preflight.rc != 0:
                raise Refused(f"sealed-launcher installer preflight refused before drain: {preflight.text}")
            receipt.step("installer-preflight", "repository and exact source commit authenticated before drain")
            install_args += ["--skip-preflight"]
        # A plan evaluates every gate and reports all refusals; an apply stops
        # at the first.
        refusals = []
        busy, waiting, off = survey.busy, survey.waiting, survey.off
        ticket = waiting_ticket(cfg)
        my_since = (float(ticket["since"]) if ticket and isinstance(ticket.get("since"), (int, float))
                    else sys_.now())
        ahead = queue_ahead(me, my_since, waiting)
        # Urgent deploys (urgent_deploy), from the target's own manifest: read
        # once, so the turn decision and the queue-light gate below agree.
        urgent = urgency(cfg, sys_, installed, target, sys_.now())
        if urgent.matched or urgent.notes:
            receipt.step("urgent-deploy", "; ".join(
                ([f"matches {urgent.names()}"] if urgent.matched else [])
                + ([f"this host already drained for an urgent deploy at "
                    f"{_iso(urgent.spent_at)}, one per "
                    f"{cfg.queue_heavy_max_defer_seconds // 3600} h"] if urgent.matched
                   and urgent.spent_at else [])
                + urgent.notes))
        # The floor is read before deferring: a host it refuses cannot take a
        # turn, so it steps aside rather than publish a ticket peers yield to.
        allow = False
        floor_refusal: Refused | None = None
        try:
            allow, rule = floor_decision(cfg, sys_, me)
        except Refused as exc:
            floor_refusal = exc
        if busy or ahead:
            refusal = ("another fleet host is not serving normally: " + "; ".join(busy) if busy
                       else "yielding the update turn to a host that has waited longer: "
                       + ", ".join(ahead))
            # A host that cannot read a peer cannot take a turn, so it must not
            # hold one: it steps aside and keeps its place privately. On
            # 2026-11-18 only m1's route to m5studio was dark; m1 deferred with
            # the oldest ticket for 3.5 h while m5 and m3, which read every
            # peer, yielded to it at every attempt and no host updated. Each
            # peer still refuses on its own reads, so this frees the turn
            # without letting two hosts go out at once.
            if apply and floor_refusal is None and survey.unread:
                raise Deferred(f"{refusal}; stepped aside: this host cannot read "
                               f"{', '.join(survey.unread)}, so it cannot take a turn and "
                               "peers do not yield to it", aside=True)
            if apply and floor_refusal is None:
                # A host whose gate queue is heavy would not take the turn
                # when it came, so it publishes no ticket for peers to yield
                # to (m1 held m5's fleet-handbook-ci lane off for hours on
                # 2026-12-14 with a ticket it could not use).
                heavy = heavy_queue_reason(cfg, sys_, me, target, installed, skew, my_since,
                                           urgent)
                if heavy:
                    raise SteppedAside(f"{refusal}; gate queue is heavy: {heavy}; stepped aside "
                                       "until the queue is light", quiet=True)
                raise Deferred(refusal)
            if apply and survey.unread:
                # The floor reads peers over the same routes, so a dark route
                # often refuses both ways. The starvation bound still runs on
                # the kept place: a quiet step-aside here never alerted.
                # The peer reason leads, so the starvation issue names the peer.
                raise Deferred(f"{refusal}; stepped aside: this host cannot read "
                               f"{', '.join(survey.unread)}, so it cannot take a turn and "
                               f"peers do not yield to it (also: {floor_refusal})", aside=True)
            if apply:
                raise SteppedAside(f"{floor_refusal}; stepped aside so peers do not "
                                   f"yield to it (also: {refusal})", quiet=bool(busy))
            refusals.append(refusal)
            receipt.step("peers", refusal, ok=False)
        else:
            receipt.step("peers", "every other published host is on and not updating"
                         + (f"; off and not updating, so counted as serving nothing by the "
                            f"capacity floor: {', '.join(off)}" if off else "")
                         + (f"; unreachable, so no longer holding the turn and counted as "
                            f"serving nothing by the capacity floor: {'; '.join(survey.notes)}"
                            if survey.excluded else "")
                         + (f"; declared away and unreachable, so counted as serving nothing "
                            f"by the capacity floor: {'; '.join(survey.away_notes)}"
                            if survey.away else ""))
        if survey.stale_away:
            print(f"self-update: WARNING {', '.join(survey.stale_away)} declared away but readable, "
                  "so surveyed normally; clear it with --peer-back <host>", file=sys.stderr)
        if floor_refusal is None:
            receipt.step("capacity-floor", rule)
        elif apply:
            raise SteppedAside(f"{floor_refusal}; stepped aside so peers do not yield to it")
        else:
            refusals.append(str(floor_refusal))
            receipt.step("capacity-floor", str(floor_refusal), ok=False)
        # Rollback target: every apply snapshots the live launcher and refuses
        # unless that copy verifies against the current pin and profile. A
        # standing mismatch (m3, 2026-11-15..17: "launcher profile policy digest
        # does not match the installed profile", 11 attempts) is known now, so
        # refuse here, before the heavy-queue wait and the signing build.
        if helper is not None and helper.get("path") and helper.get("approval_sha256_path") \
                and Path(helper["approval_sha256_path"]).is_file():
            error = rollback_target_error(cfg, sys_, helper, Path(helper["path"]),
                                          cfg.installed_profile,
                                          Path(helper["approval_sha256_path"]).read_text().strip())
            if error:
                refusal = ("the live launcher does not verify against the current approval pin "
                           "and installed profile, so an update could not roll back to it; "
                           f"refused before drain and before any build: {error}")
                if apply:
                    raise HostFault(refusal)
                refusals.append(refusal)
                receipt.step("live-launcher-verify", refusal, ok=False)
            else:
                receipt.step("live-launcher-verify", "the live launcher verifies against the current "
                             "pin and installed profile")
        # Queue-light: only reached when this host would take its turn. A
        # heavy queue steps aside (place kept privately, nothing published),
        # so a peer with a lighter queue can take the turn meanwhile.
        light, why_light = queue_light(cfg, me, sys_.now())
        # The bound runs on the longer of this host's place in the queue and
        # how long it has been behind main since its last turn. Being behind
        # for any reason counts (a red main, a pause, a backoff): the fleet
        # must not stay on old code, and turns stay one host at a time.
        # The place alone restarts whenever
        # a pre-drain host fault releases the ticket: m3 on 2026-11-17 lost it
        # to seven store-volume refusals, and each heavy queue after one began
        # a fresh 3 h wait while m3 stayed ten hours behind.
        waited = max(0.0, sys_.now() - my_since)
        # A same-generation reinstall does not move the host along main.
        behind = (0.0 if target == installed else
                  behind_seconds(skew, cfg.soak_seconds, sys_.now(), last_turn_at(cfg.state_dir)))
        # A capacity-class change (deploy_class: this host's profile or the
        # slot scheduler, nothing else) waits a shorter bound when the
        # installed profile sets one. It fixes the backlog the wait protects:
        # on 2026-12-06 the Pulp slot reserve (#1536) waited for the queue it
        # was merged to drain. Soak, green checks, the turn, the drain and
        # the wait for in-flight jobs are unchanged.
        # The bound is read from the INSTALLED profile, so no commit turns
        # the fast path on for itself; one below the soak is off. At most one
        # fast-path drain per heavy-queue window, so a stream of profile
        # commits cannot keep the host draining.
        capacity_cap = deploy_class.max_defer_seconds(_toml(cfg.installed_profile))
        if capacity_cap < cfg.soak_seconds:
            capacity_cap = 0
        capacity_waited, capacity_sha = 0.0, None
        capacity_used = last_capacity_drain_at(cfg.state_dir)
        capacity_spent = (capacity_used > 0
                          and sys_.now() - capacity_used < cfg.queue_heavy_max_defer_seconds)
        if not light and capacity_cap > 0 and target != installed:
            capacity_waited, capacity_sha = capacity_behind(
                cfg, sys_, installed, target, profile, sys_.now(), last_turn_at(cfg.state_dir))
        elif (not light and capacity_cap > 0 and refresh
                and refresh.startswith("fleet source moved to ")):
            selected_root = (Path(selected_source["root"])
                             if isinstance(selected_source, dict)
                             and isinstance(selected_source.get("root"), str)
                             else cfg.checkout)
            previous_root = (Path(previous_fleet_source["root"])
                             if isinstance(previous_fleet_source, dict)
                             and isinstance(previous_fleet_source.get("root"), str)
                             else cfg.checkout)
            if source_change_is_capacity(previous_root, selected_root, profile):
                # A move of the private fleet source reinstalls the running
                # generation: no TartCI commit separates installed from target.
                # The clock is the time this host has queued for the move (first
                # seen on its first poll after it), so a capacity-class source
                # refresh waits the capacity bound and not the full 3 h.
                capacity_waited, capacity_sha = waited, refresh.split()[4]
        if failed_update_left_off(cfg):
            # A failed update left this host off (last.json host_off), so it
            # serves nothing now, a drain idles no gate slot, and stepping
            # aside only keeps it off longer. m5studio 2026-12-06:
            # --reinstall-current refused for 17 queued jobs it could not
            # serve anyway. An operator's off (m5 away, a quiet-window drain)
            # is not this case: the gate still applies there.
            receipt.step("queue-light", f"skipped: a failed update left this host off "
                         f"(pool off, participation 0), so a drain idles no gate slot "
                         f"({why_light})")
        elif light:
            receipt.step("queue-light", why_light)
        elif max(waited, behind) >= cfg.queue_heavy_max_defer_seconds:
            clock = (f"deferred {waited / 3600:.1f} h for a heavy queue" if waited >= behind
                     else f"{behind / 3600:.1f} h behind main since its last turn")
            receipt.step("queue-light", f"{why_light}; {clock}, the most allowed "
                         f"({cfg.queue_heavy_max_defer_seconds // 3600} h), so it drains anyway")
        elif urgent.applies:
            receipt.step("queue-light", f"{why_light}; {URGENT_DEPLOY_MARK}: {urgent.names()} "
                         f"is listed in {urgent_deploy.MANIFEST}, so it drains anyway")
            print(f"self-update: urgent deploy: {urgent.names()}")
            # The event is written when the turn starts (Run._update), so a
            # pass refused after this point logs none.
            receipt.value["urgent_deploy"] = {
                **urgent_deploy.event_fields(urgent.matched, target),
                "host_id": me, "queue": why_light[:200]}
        elif capacity_sha is not None and capacity_waited >= capacity_cap and not capacity_spent:
            receipt.step("queue-light", f"{why_light}; {capacity_sha[:12]} changes this host's "
                         f"capacity or priority ({CAPACITY_FAST_PATH_MARK}) and has waited "
                         f"{capacity_waited / 60:.0f} min past its soak, the most allowed for "
                         f"that class ({capacity_cap // 60} min), so it drains anyway")
        else:
            refusal = (f"gate queue is heavy: {why_light}; draining now would idle this host's "
                       "gate slots while jobs wait")
            if urgent.matched and urgent.spent_at:
                refusal += (f"; urgent deploy {urgent.names()} waits: this host already "
                            f"drained for an urgent deploy at {_iso(urgent.spent_at)}")
            if capacity_sha is not None and capacity_spent:
                refusal += (f"; capacity change {capacity_sha[:12]} waits the "
                            f"{cfg.queue_heavy_max_defer_seconds // 3600} h bound: this host "
                            f"already drained on the capacity fast path at "
                            f"{_iso(capacity_used)}")
            elif capacity_sha is not None:
                refusal += (f"; capacity change {capacity_sha[:12]} drains after "
                            f"{capacity_cap // 60} min past its soak "
                            f"({capacity_waited / 60:.0f} min so far)")
            if apply:
                raise SteppedAside(f"{refusal}; stepped aside until the queue is light",
                                   quiet=True)
            refusals.append(refusal)
            receipt.step("queue-light", refusal, ok=False)
        if (helper is not None and (not refresh or layout == "v2")
                and (layout != "v2" or change.changed)):
            # A new launcher must pass its volume probe after the install, and
            # a failed probe leaves the host OFF; check the volume first.
            slow = store_volume_slow(cfg, sys_, write=apply, receipt=receipt if apply else None)
            if slow:
                refusal = (f"Tart store volume slow before a launcher change: {slow}; "
                           "refused before drain, the host keeps serving; retried on the "
                           "next attempt")
                if apply:
                    raise HostFault(refusal)
                refusals.append(refusal)
                receipt.step("store-volume", refusal, ok=False)
            elif apply:
                receipt.step("store-volume", "fast enough for the new launcher's volume probe")
            else:
                receipt.step("store-volume", "storage health is healthy; an apply also times a "
                             "small write before drain (a plan writes nothing)")
        if refusals:
            raise Refused(" | ".join(refusals))
        # A v2 refresh (a [fleet_source] move) builds too when the app's
        # inputs changed: the installer verifies the live app against the
        # moved profile.
        if (helper is not None and apply and (not refresh or layout == "v2")
                and (layout != "v2" or change.changed)):
            # Built only once every cheap gate passed: a refused run must not
            # have spent a signing build, and a rebuild must always be possible.
            builds = cfg.state_dir / "builds"
            out_dir = builds / target
            clear_dir(out_dir)
            out_dir.mkdir(parents=True)
            try:
                bundle, approval = build_launcher(cfg, sys_, helper, profile, target, out_dir,
                                                  layout=layout, identity=identity,
                                                  expected_inputs=change.target_inputs
                                                  if change else None)
            except Refused as exc:
                raise HostFault(str(exc)) from exc
            prune_dirs(builds, KEEP_BUILDS)
            if auto_ack:
                verify_auto_ack_team(cfg, sys_, receipt, bundle, live_team)
            install_args += ["--launch-helper-source", str(bundle)]
            receipt.step("launcher-build", f"{bundle} verified for {target[:12]}")
        if apply and pool_prior["held"] and "--launch-helper-source" in install_args:
            # A new launcher's Removable Volumes probe and its automatic
            # rollback run in `pool on`, which a held host never gets: the
            # failure would surface at the operator's own pool on, with no
            # rollback. Taken once the host serves again.
            raise HostFault(f"pool is {describe_prior(pool_prior)} and this update installs a "
                            "new TartCI Launcher, whose volume probe needs pool on; not updated "
                            "until the operator turns the pool on")
        if not apply:
            tart_plan = tart_decision(cfg, sys_)
            if pool_prior["held"]:
                receipt.step("plan", "pool held off by " + str(pool_prior["set_by"])
                             + ": would snapshot the running generation, install --apply with "
                             "the pool off, verify the installed generation offline, and leave "
                             "the pool off (no drain, no pool on); on any failure after install, "
                             f"roll back to {installed[:12]} with the pool still off")
                receipt.finish("planned")
                return EXIT_OK
            receipt.step("plan", "would snapshot the running generation, drain, wait for no "
                         "mid-job lane, pool off, " + ("pin approval, " if helper else "")
                         + (tart_plan.describe() + ", " if tart_plan else "")
                         + "install --apply, " + ("relay reconcile, " if relay_enabled(cfg) else "")
                         + "pool on, verify; on any failure after install, roll back to "
                         f"{installed[:12]} and verify it")
            receipt.finish("planned")
            return EXIT_OK
        run = Run(cfg, sys_, receipt, me=me, target=target, previous=installed,
                  profile=profile, install_args=install_args, allow=allow,
                  repository=repository,
                  helper=helper, approval=approval, excluded=survey.excluded + survey.away,
                  previous_fleet_source=previous_fleet_source, auto_ack=auto_ack,
                  scheduled=scheduled, pool_prior=pool_prior)
        rc = run.execute()
        if rc == EXIT_OK and receipt.value.get("status") == "succeeded":
            publish_fleet_source_verified(cfg, sys_, selected_source)
            publish_lane_class_canary(cfg, target, profile, sys_.now())
            try:
                kick_waiting_peers(cfg, sys_, me, receipt)
            except Exception as exc:  # noqa: BLE001 - best effort; the turn already succeeded
                print(f"self-update: handoff-kick skipped: {type(exc).__name__}: {exc}")
        return rc
    except Deferred as exc:
        held_a_ticket = (cfg.state_dir / "waiting.json").exists()
        receipt.step("refused", str(exc), ok=False)
        receipt.value["deferred"] = True
        if exc.aside:
            receipt.value["stepped_aside"] = True
        me_id = me if "me" in locals() else ""
        try:
            result = defer(cfg, me_id, target, str(exc), now, aside=exc.aside)
        except BaseException:
            receipt.finish("refused", str(exc))  # never leave a running receipt
            raise
        if exc.aside and held_a_ticket and apply and me_id:
            hand_off_after_withdrawal(cfg, sys_, me_id, receipt)
        receipt.finish("refused", str(exc))
        return result
    except SteppedAside as exc:
        # A host that held a published ticket gives its turn up here, and the
        # peers that yielded to it would wait for their next scheduled tick
        # (up to 32 min: m5studio waited 78 min after m3 stepped aside on
        # 2026-12-14). Start their attempt now, once, when the ticket goes.
        held_a_ticket = (cfg.state_dir / "waiting.json").exists()
        step_aside(cfg, me, target, str(exc), now)
        receipt.step("refused", str(exc), ok=False)
        receipt.value["stepped_aside"] = True
        if held_a_ticket and apply and me:
            hand_off_after_withdrawal(cfg, sys_, me, receipt)
        receipt.finish("refused", str(exc))
        print(f"self-update: STEPPED ASIDE {exc}", file=sys.stderr)
        return EXIT_DEFERRED if exc.quiet else EXIT_REFUSED
    except HostFault as exc:
        # A pre-drain refusal must not retain an old queue ticket forever.
        # Leave the turn available to peers; the next scheduled attempt gets
        # a fresh ticket and naturally backs off behind any active holder.
        if apply:
            clear_waiting(cfg)
        receipt.step("refused", str(exc), ok=False)
        receipt.finish("refused", str(exc))
        return EXIT_REFUSED
    except Refused as exc:
        receipt.step("refused", str(exc), ok=False)
        receipt.finish("refused", str(exc))
        return EXIT_REFUSED
    except Exception as exc:  # noqa: BLE001 - nothing was mutated yet; never leave "running"
        message = f"unexpected {type(exc).__name__} before any change: {exc}"
        receipt.step("refused", message, ok=False)
        receipt.finish("refused", message)
        return EXIT_REFUSED


# The pool is on but its lanes did not start: a launchd stall refused them and
# demand spawns did not bring them back within LANE_SPAWN_TIMEOUT_SECONDS.
LANES_DOWN = "on-lanes-not-running"
# The pool is on and its lanes run, but no supervisor runs the interval guard,
# so in the stall nothing would restart a lane or a timer that stops.
GUARD_DOWN = "on-guard-not-running"


def _state_words(state: str) -> str:
    return {"on": "on", "undrained": "serving again (undrained)",
            LANES_DOWN: "ON but its lanes are NOT RUNNING",
            GUARD_DOWN: "ON but its interval guard is NOT RUNNING"}.get(state, state.upper())


def _same_source_bytes(cfg: Config) -> bool:
    """Whether the selected source's tree digest is the installed receipt's."""
    recorded = (_read_json(cfg.install_receipt) or {}).get("fleet_source")
    digest = recorded.get("tree_sha256") if isinstance(recorded, dict) else None
    if not isinstance(digest, str) or not digest:
        return False
    try:
        return fleet_source.resolve(cfg.checkout).tree_sha256 == digest
    except (ValueError, OSError):
        return False


# ── Tart ──────────────────────────────────────────────────────────────────

@dataclasses.dataclass
class TartDecision:
    """This host's Tart against the pin: move it now, or why not yet."""
    installed: str
    pin: tart_pin.Pin
    refusal: str | None = None       # set: Tart stays as it is this turn
    prove_only: bool = False         # the canary already runs the pin; boot it once

    def describe(self) -> str:
        if self.refusal:
            return f"Tart {self.installed} stays ({self.refusal})"
        if self.prove_only:
            return f"boot-check Tart {self.installed} as the canary"
        return f"upgrade Tart {self.installed} -> {self.pin.version} (boot-checked)"


def _pin_run(sys_: System) -> tart_pin.Run:
    def run(argv: list[str], timeout: float = 60, env: dict[str, str] | None = None
            ) -> tuple[int, str]:
        result = sys_.run(argv, env=env, timeout=timeout)
        return result.rc, result.text
    return run


TART_VERIFIED_SCRIPT = ('date +%s; cat "${TARTCI_HOME:-$HOME/.tartci}/state/self-update/'
                        + tart_pin.VERIFIED + '" 2>/dev/null || true')


def read_tart_verified(cfg: Config, sys_: System, canary: str) -> dict | None:
    """The canary's verified Tart, aged on the canary's clock; {"unreachable":
    reason} when the canary could not be read; None when it published none."""
    if canary == self_host_id(cfg):
        return tart_pin.read_verified(_read_json(cfg.state_dir / tart_pin.VERIFIED), sys_.now())
    target = published_peers(cfg, sys_).get(canary)
    if not target:
        return {"unreachable": f"{canary} is not a published host"}
    ssh = peer_ssh(target)
    if ssh is None:
        return {"unreachable": refused_destination(canary, target)}
    result = sys_.run([*ssh, TART_VERIFIED_SCRIPT], timeout=60)
    first, _, rest = result.out.partition("\n")
    if result.rc != 0 or not first.strip().isdigit():
        return {"unreachable": f"ssh {target} exit {result.rc}"}
    try:
        value = json.loads(rest) if rest.strip() else None
    except json.JSONDecodeError:
        return {"unreachable": f"{canary}'s {tart_pin.VERIFIED} is not JSON"}
    return tart_pin.read_verified(value, float(first.strip()))


# Refusals that only mean "not this host's turn yet": Tart behind its pin is
# information, not a problem, while one of these holds.
_NOT_DUE = ("waiting for canary", "soaking for", "no canary")


TART_RECOVERY = "to bring back the previous Tart: `ls /opt/homebrew/Cellar/tart` (and .../softnet); while it lists the failed version and /opt/homebrew/opt/tart points at it, `brew uninstall --ignore-dependencies openai/tools/tart`, then `brew link --overwrite openai/tools/tart` and `tart --version` (the same for openai/tools/softnet); then remove ~/.tartci/state/self-update/tart-broken.json and run `tartci pool on`"


def tart_decision(cfg: Config, sys_: System, root: Path | None = None,
                  fresh: bool = False) -> TartDecision | None:
    """What this turn does to Tart, against the pin under `root`: by default
    cfg.checkout, the commit this turn installs; refresh_reason passes the
    installed generation (tart_pin.REPO_ROOT), which is checked out before
    the drain on a same-generation turn. `fresh` reads the tap itself instead
    of the hour-long cache: for a decision to drain and right before brew.

    None when this host does not upgrade Tart, Tart is absent or already the
    pin (and, on the canary, already proven), so an unknown never starts a
    drain. Records whether the host is due (tart-gate.json). Read-only apart
    from that record and the tap cache.
    """
    decision = _tart_decision(cfg, sys_, cfg.checkout if root is None else root, fresh)
    due = bool(cfg.tart_upgrade and decision is not None
               and not (decision.refusal and decision.refusal.startswith(_NOT_DUE)))
    try:
        tart_pin.write_gate(cfg.state_dir, {
            "upgrade": cfg.tart_upgrade, "due": due, "at": sys_.now(),
            "pin": decision.pin.version if decision else None,
            "refusal": decision.refusal if decision else None})
    except OSError:
        pass
    return decision


def _tart_decision(cfg: Config, sys_: System, root: Path, fresh: bool = False
                   ) -> TartDecision | None:
    if not cfg.tart_upgrade:
        return None
    run = _pin_run(sys_)
    installed = tart_pin.installed_tart(run)
    if installed is None:
        return None
    try:
        pin = tart_pin.load_pin(root)
    except tart_pin.PinError as exc:
        return TartDecision(installed, tart_pin.Pin("?", "", "?", ""), f"pin unreadable: {exc}")
    if tart_pin.vkey(installed) > tart_pin.vkey(pin.version):
        return TartDecision(installed, pin, f"Tart {installed} is newer than the pin "
                            f"{pin.version}; never downgraded here, move the pin or the host")
    failed = tart_pin.failure_for(cfg.state_dir, pin)
    if failed:
        return TartDecision(installed, pin, f"Tart {pin.version} failed here at "
                            f"{_iso(float(failed.get('at') or 0))}: "
                            f"{str(failed.get('reason'))[:200]}; not retried until the pin moves "
                            f"or {cfg.state_dir / tart_pin.FAILED} is removed")
    deferred = tart_pin.deferral_for(cfg.state_dir, pin, sys_.now())
    if deferred:
        return TartDecision(installed, pin, f"Tart {pin.version} deferred until "
                            f"{_iso(float(deferred['until']))}: {str(deferred.get('reason'))[:200]}")
    softnet = tart_pin.installed_softnet()
    if installed != pin.version and tart_boot_target(cfg) is None:
        # Checked before the drain: a turn that could only refuse after it
        # would drain the host for nothing every attempt.
        return TartDecision(installed, pin, "the installed profile names no golden and "
                            "tart_home to boot-check Tart with")
    me = self_host_id(cfg)
    if cfg.tart_canary is None:
        refusal = "no canary: set [tart] canary in self-update.toml"
        return None if installed == pin.version else TartDecision(installed, pin, refusal)
    if installed == pin.version:
        local_softnet_current = softnet == pin.softnet_version
        if local_softnet_current and me != cfg.tart_canary:
            return None
        if local_softnet_current:
            proven = tart_pin.read_verified(_read_json(cfg.state_dir / tart_pin.VERIFIED),
                                            sys_.now())
            if (proven and (proven["version"], proven["sha256"],
                            proven["softnet_version"], proven["softnet_sha256"])
                    == (pin.version, pin.sha256, pin.softnet_version, pin.softnet_sha256)):
                return None
            return TartDecision(installed, pin, prove_only=True)
        # Tart is already current, but its dependency is not. The canary must
        # upgrade and prove the complete pair before peers move Softnet.
        if me != cfg.tart_canary:
            verified = read_tart_verified(cfg, sys_, cfg.tart_canary)
            if verified and "unreachable" in verified:
                return TartDecision(installed, pin, f"waiting for canary {cfg.tart_canary}: "
                                    f"unreachable or unknown ({verified['unreachable']})")
            if (not verified or
                    (verified["version"], verified["sha256"],
                     verified["softnet_version"], verified["softnet_sha256"])
                    != (pin.version, pin.sha256, pin.softnet_version, pin.softnet_sha256)):
                return TartDecision(installed, pin, f"waiting for canary {cfg.tart_canary} to "
                                    f"boot and serve Tart {pin.version} with Softnet "
                                    f"{pin.softnet_version}")
            if verified["age"] < cfg.tart_soak_seconds:
                return TartDecision(installed, pin, f"soaking for {cfg.tart_soak_seconds // 60} min: "
                                    f"canary {cfg.tart_canary} verified Tart {pin.version} "
                                    f"and Softnet {pin.softnet_version} "
                                    f"{int(verified['age'] // 60)} min ago")
        try:
            refusal = tart_pin.tap_refusal(pin, tart_pin.tap_offer(run, pin, cfg.state_dir,
                                                                   sys_.now(), fresh=fresh))
        except tart_pin.PinError as exc:
            refusal = f"tap unreadable: {exc}"
        return TartDecision(installed, pin, refusal)
    if me != cfg.tart_canary:
        verified = read_tart_verified(cfg, sys_, cfg.tart_canary)
        if verified and "unreachable" in verified:
            return TartDecision(installed, pin, f"waiting for canary {cfg.tart_canary}: "
                                f"unreachable or unknown ({verified['unreachable']})")
        if (not verified or
                (verified["version"], verified["sha256"],
                 verified["softnet_version"], verified["softnet_sha256"])
                != (pin.version, pin.sha256, pin.softnet_version, pin.softnet_sha256)):
            return TartDecision(installed, pin, f"waiting for canary {cfg.tart_canary} to boot "
                                f"and serve Tart {pin.version} with Softnet {pin.softnet_version}")
        if verified["age"] < cfg.tart_soak_seconds:
            return TartDecision(installed, pin, f"soaking for {cfg.tart_soak_seconds // 60} min: "
                                f"canary {cfg.tart_canary} verified Tart {pin.version} and Softnet "
                                f"{pin.softnet_version} "
                                f"{int(verified['age'] // 60)} min ago")
    try:
        refusal = tart_pin.tap_refusal(pin, tart_pin.tap_offer(run, pin, cfg.state_dir,
                                                               sys_.now(), fresh=fresh))
    except tart_pin.PinError as exc:
        refusal = f"tap unreadable: {exc}"
    return TartDecision(installed, pin, refusal)


def tart_hold_refusal(cfg: Config, sys_: System) -> str | None:
    """Why no update may run while this host is held OFF for Tart, or None.

    An update would drain, install, `pool on` and verify on a Tart that may
    not run, and its success would clear host_off. A hold from an earlier
    episode is removed. A hold whose host is on again with a Tart that answers
    and is not the failed pin was fixed by hand: it is removed too.
    """
    import host_off  # noqa: PLC0415 - sibling module; owns the hold's validity
    path = cfg.state_dir / tart_pin.HOLD
    if not path.exists():
        return None
    if host_off.held(cfg.state_dir) is None:
        path.unlink(missing_ok=True)
        print("self-update: removed a Tart hold left from an earlier episode")
        return None
    status = installed_tartci(cfg, sys_, "pool", "status", "--json")
    try:
        pool_state = str(json.loads(status.out).get("state") or "unknown")
    except (json.JSONDecodeError, AttributeError):
        pool_state = "unknown"
    version = tart_pin.installed_tart(_pin_run(sys_))
    failed = (_read_json(cfg.state_dir / tart_pin.FAILED) or {}).get("version")
    if pool_state == "on" and version is not None and version != failed:
        path.unlink(missing_ok=True)
        print(f"self-update: Tart hold cleared: the pool is on and Tart {version} answers")
        return None
    return (f"host HELD OFF for Tart ({path}); no update runs until Tart is fixed: "
            f"{TART_RECOVERY}")


def tart_boot_target(cfg: Config) -> tuple[str, str] | None:
    """(golden, tart_home) to boot-check Tart with: the first lane's golden."""
    try:
        profile = _toml(cfg.installed_profile)
    except (OSError, ValueError):
        return None
    home = (profile.get("host") or {}).get("tart_home")
    goldens = [lane.get("golden") for lane in profile.get("lane") or [] if isinstance(lane, dict)]
    golden = next((g for g in goldens if isinstance(g, str) and g), None)
    return (golden, home) if golden and isinstance(home, str) and home else None


def refresh_reason(cfg: Config, sys_: System) -> str | None:
    """Why a current host must reinstall its own generation, or None.

    Today: its receipt no longer matches the OS-managed interpreter because
    macOS was updated (interpreter_changed_by_os_update), or the configured
    private fleet source moved to a commit it was not installed from.
    Read-only.
    """
    if cfg.fleet_source_repository is not None:
        selected = os.environ.get("TARTCI_FLEET_SOURCE_COMMIT", "").strip()
        installed = installed_fleet_source_commit(cfg)
        if selected and selected != installed:
            if installed and _same_source_bytes(cfg):
                # A commit that changed only other files in the private repo
                # (a backup, a README): the installed bytes are the selected
                # ones, so a reinstall would drain the host for nothing.
                print(f"self-update: fleet source moved to {selected[:12]} with the "
                      f"installed profiles and supply unchanged; no reinstall")
            else:
                return (f"fleet source moved to {selected[:12]} "
                        f"(installed from {_source_name(installed)})")
    status = installed_tartci(cfg, sys_, "pool", "status", "--json")
    try:
        problems = (json.loads(status.out).get("fleet") or {}).get("problems") or []
    except (json.JSONDecodeError, AttributeError):
        return None
    for problem in problems:
        if isinstance(problem, dict) and problem.get("code") == "interpreter_changed_by_os_update":
            return str(problem.get("detail") or problem["code"])
    # Tart is replaced only while the pool is off, so a host whose TartCI is
    # current takes a drained turn of its own for the pinned Tart, once its
    # gates (canary, soak, tap) let it. The installed generation's pin counts.
    decision = tart_decision(cfg, sys_, tart_pin.REPO_ROOT, fresh=True)
    if decision and decision.refusal:
        print(f"self-update: {decision.describe()}")
    elif decision:
        return f"{decision.describe()} while the pool is off"
    return None


def _checkout(cfg: Config, sys_: System, commit: str) -> None:
    result = sys_.run(["git", "-C", str(cfg.checkout), "checkout", "--quiet",
                       "--detach", "--force", commit])
    if result.rc != 0:
        raise Refused(f"cannot check out {commit[:12]}: {result.text}")


class Run:
    """One --apply after every precondition passed: take the host out, update,
    verify, and on any failure put the previous generation back and verify it.
    """

    POOL_ON_ATTEMPTS = 3
    # Defaults for a Run built without __init__ (early recovery's adapter).
    held = False
    pool_prior: dict = {"state": "on", "participating": True, "set_by": None, "held": False}

    def __init__(self, cfg: Config, sys_: System, receipt: Receipt, *, me: str, target: str,
                 previous: str, profile: Path, install_args: list[str], allow: bool,
                 helper: dict | None, approval: Path | None,
                 repository: str | None = None,
                 excluded: list[str] | None = None,
                 previous_fleet_source: dict[str, Any] | None = None,
                 auto_ack: bool = False, scheduled: bool = False,
                 pool_prior: dict | None = None) -> None:
        self.cfg, self.sys, self.receipt = cfg, sys_, receipt
        # The pool as the update found it. A held host (an operator's off) is
        # updated with the pool off and is never turned on by any path below.
        self.pool_prior = dict(pool_prior or {"state": "on", "participating": True,
                                              "set_by": None, "held": False})
        self.held = bool(self.pool_prior.get("held"))
        # The launcher change was acknowledged automatically, not by a person
        # waiting to grant Removable Volumes: a lost grant rolls back.
        self.auto_ack = auto_ack
        self.scheduled = scheduled
        self.excluded = list(excluded or [])
        self.me, self.target, self.previous = me, target, previous
        self.profile, self.install_args, self.helper, self.approval = (
            profile, install_args, helper, approval)
        self.repository = repository
        self.previous_fleet_source = previous_fleet_source
        self.flag = ["--allow-last-serving-host"] if allow else []
        self.floor_rereads = 0
        self.pin_path = Path(helper["approval_sha256_path"]) if helper else None
        self.pin_moved = False
        self.tart_before: tuple[TartDecision, dict[str, str | None]] | None = None
        self.tart_proven: tart_pin.Pin | None = None
        self.snapshot: Path | None = None
        self.phase = "announce"
        # Latched: once a launchd timer stall is seen, every pool on in this
        # run (forward, rollback, recovery) demand-spawns its lanes. The guard
        # stops writing at pool off, so a later read would find no stall.
        self.stall: str | None = stall_since(cfg.state_dir, sys_.now())
        self.guard_owner_before: int | None = None
        self.stopped_lanes: list[str] = []
        # Why the last pool on's lanes or guard did not come back, and which
        # pool state that leaves (LANES_DOWN or GUARD_DOWN).
        self.spawn_failure: str | None = None
        self.spawn_state: str | None = None
        self.spawn_failures: list[str] = []
        # Set once launchd's SIGKILL is pending: demand spawns kick once and
        # never wait.
        self.terminating = False
        receipt.value.update(approval=str(approval) if approval else None,
                             pin_path=str(self.pin_path) if self.pin_path else None)

    def launch_set_args(self) -> list[str]:
        """The forward install's launch-set signing options, for a v2 rollback."""
        args = self.install_args
        try:
            return ["--launch-set-identity", args[args.index("--launch-set-identity") + 1],
                    "--launch-set-keychain", args[args.index("--launch-set-keychain") + 1]]
        except (ValueError, IndexError) as exc:
            raise Failed("a launcher v2 rollback has no launch-set signing options") from exc

    # ── entry ───────────────────────────────────────────────────────────
    def _record_skew_after_apply(self) -> None:
        """Rewrite skew.json for the generation this run just verified.

        skew.json is otherwise written only before the run, so a successful
        update left status reading the PRE-update skew until the watchdog's
        next refresh, which is never when the watchdog is not running. Checks
        are not re-queried: verification already proved this generation runs.
        Best effort: the update has succeeded whatever this does.
        """
        try:
            skew = measure_skew(self.cfg, self.sys, self.target, self.sys.now(),
                                verify_checks=False)
            skew["recorded_by"] = "verified_apply"
            _write_json(self.cfg.state_dir / "skew.json", skew)
            self.receipt.step("skew", render_skew(skew))
            # Caught up: close a STARVED issue now, not at the next attempt.
            behind_alert_for_apply(self.cfg, skew, self.sys.now(), scheduled=self.scheduled)
        except Exception as exc:  # noqa: BLE001 - never turn a success into a failure
            self.receipt.step("skew", f"not recorded: {type(exc).__name__}: {exc}", ok=False)

    def execute(self) -> int:
        import signal
        previous_handler = signal.signal(signal.SIGTERM, _raise_terminated)
        try:
            _announce(self.cfg, self.sys, self.me, self.target, self.excluded)
            self.receipt.step("announce", str(self.cfg.state_dir / "active.json"))
            # This host has its turn: whatever the update's outcome, it no
            # longer holds a place in the queue.
            clear_waiting(self.cfg, self.sys.now())
            self._snapshot()
            try:
                self._update()
            except LauncherConsent as exc:
                if self.auto_ack and not probe_slow_volume(str(exc)):
                    return self._roll_back_lost_consent(str(exc))
                return self._stop_for_consent(str(exc))
            except TartBroken as exc:
                return self._stop_tart_broken(str(exc))
            except Refused as exc:
                return self._safe_recover(f"refused after drain: {exc}", refused=True)
            except Failed as exc:
                return self._safe_recover(str(exc))
            except Terminated as exc:
                return self._safe_recover(f"terminated ({exc}) during {self.phase}",
                                          terminated=True)
            except Exception as exc:  # noqa: BLE001 - never leave the host out
                return self._safe_recover(f"{type(exc).__name__} during {self.phase}: {exc}")
            restored = "off" if self.held else "on"
            self.receipt.value["pool_state"] = restored
            self._record_restored(restored)
            self.receipt.step("pool-restore", f"pool {restored}: restored the prior "
                              f"{describe_prior(self.pool_prior)}")
            self._record_skew_after_apply()
            close_launcher_probe_alert(self.cfg)
            close_lane_spawn_alert(self.cfg)
            (self.cfg.state_dir / LAUNCHER_AUTO_APPLY_NAME).unlink(missing_ok=True)
            self.receipt.finish("succeeded")
            prune_dirs(self.cfg.state_dir / "rollback", KEEP_SNAPSHOTS)
            return EXIT_OK
        except Refused as exc:  # announce lost the race: nothing was touched
            self.receipt.step("refused", str(exc), ok=False)
            if isinstance(exc, Deferred):
                # The announce re-read raises before this host's queue place
                # is cleared, so a published ticket is still on disk here.
                held_a_ticket = (self.cfg.state_dir / "waiting.json").exists()
                self.receipt.value["deferred"] = True
                if exc.aside:
                    self.receipt.value["stepped_aside"] = True
                try:
                    result = defer(self.cfg, self.me, self.target, str(exc), self.sys.now(),
                                   aside=exc.aside)
                except BaseException:
                    self.receipt.finish("refused", str(exc))  # never leave a running receipt
                    raise
                if exc.aside and held_a_ticket:
                    hand_off_after_withdrawal(self.cfg, self.sys, self.me, self.receipt)
                self.receipt.finish("refused", str(exc))
                return result
            self.receipt.finish("refused", str(exc))
            return EXIT_REFUSED
        finally:
            (self.cfg.state_dir / "active.json").unlink(missing_ok=True)
            signal.signal(signal.SIGTERM, previous_handler)

    # ── the update ──────────────────────────────────────────────────────
    def _snapshot(self) -> None:
        """What rollback reinstalls: the running profile, pin and sealed bundle."""
        stamp = dt.datetime.fromtimestamp(self.sys.now(), dt.timezone.utc).strftime(
            "%Y%m%dT%H%M%SZ")
        snap = self.cfg.state_dir / "rollback" / f"{stamp}-{self.previous[:12]}"
        snap.mkdir(parents=True)
        shutil.copy2(self.cfg.installed_profile, snap / "profile.toml")
        if self.helper is not None:
            shutil.copy2(self.pin_path, snap / "approved.sha256")
            result = self.sys.run(["/usr/bin/ditto", "--noqtn", self.helper["path"],
                                   str(snap / "TartCILauncher.app")])
            if result.rc != 0:
                raise Refused(f"cannot snapshot the live launcher: {result.text}")
            self._verify_snapshot_bundle(snap)
        # The interpreter the running generation's lanes use, and its pin:
        # a rollback reinstalls with these, never with the new generation's.
        # m5s, 2026-10-15: the rollback rendered the old launcher against the
        # new pin and refused ("launch helper lanes are missing pinned
        # interpreter"), leaving the host off.
        pin = python_pin_path(self.cfg.home)
        previous_pin = pin.read_text().strip() if pin.is_file() else None
        _write_json(snap / "snapshot.json", {
            "previous": self.previous, "at": _iso(self.sys.now()),
            # What the previous generation had installed, for diagnosing a
            # failed install that re-rendered them (m5studio, 2026-12-06).
            "plists": installed_plist_digests(self.cfg.home),
            "profile_sha256": _file_sha256(self.cfg.installed_profile),
            "python": installed_lane_python(self.cfg.home), "python_pin": previous_pin,
            "launcher_layout": installed_layout(self.cfg) if self.helper is not None else None})
        self.snapshot = snap
        self.receipt.value["snapshot"] = str(snap)
        self.receipt.step("snapshot", f"{snap} (previous generation {self.previous[:12]})")

    def _verify_snapshot_bundle(self, snap: Path) -> None:
        """The copy rollback would reinstall must verify against the current pin NOW."""
        error = rollback_target_error(self.cfg, self.sys, self.helper, snap / "TartCILauncher.app",
                                      snap / "profile.toml",
                                      (snap / "approved.sha256").read_text().strip())
        if error:
            raise Refused("the snapshot of the live launcher does not verify against the current "
                          f"approval pin, so it could not be rolled back to: {error}")
        self.receipt.step("snapshot-verify", "snapshot launcher verifies against the current pin")

    def _floor_reread(self) -> bool:
        """True when `pool off` should be tried again after a capacity refusal.

        The floor is decided again with the rules the update started with
        (published peers that can mint on demand, idle-by-design labels, the
        tie-break). Only an allowed decision adds the flag; a refusal leaves
        the run to refuse as before.
        """
        if self.floor_rereads >= FLOOR_REREAD_LIMIT or not self.me:
            return False
        self.floor_rereads += 1
        try:
            allow, rule = floor_decision(self.cfg, self.sys, self.me)
        except Refused:
            return False
        if allow and "--allow-last-serving-host" not in self.flag:
            self.flag = [*self.flag, "--allow-last-serving-host"]
        self.receipt.step("capacity-floor", f"read again after pool off refused it: {rule}")
        return True

    def _update(self) -> None:
        urgent = self.receipt.value.get("urgent_deploy")
        if isinstance(urgent, dict):
            import host_off  # noqa: PLC0415 - sibling module; owns the event log format
            names = ", ".join(f"{urgent_deploy.describe(entry)} ({entry.get('reason')})"
                              for entry in urgent.get("entries") or ())
            host_off.event(self.cfg.state_dir, "urgent_deploy",
                           f"taking the update turn past a heavy queue for {names}"[:300],
                           urgent, self.sys.now())
        if self.held:
            self._update_held()
            return
        cfg, sys_ = self.cfg, self.sys
        self.phase = "drain"
        drain = tartci(cfg, sys_, "pool", "drain", *self.flag)
        if drain.rc not in (0, 3):  # 3 = drain pending on a persistent runner
            raise Refused(f"pool drain refused: {drain.text}")
        self.receipt.step("drain", drain.text[:300])
        self.phase = "wait-idle"
        # Only this update's own drain may open the Linux hold: a drain set by
        # the runner breaker or an operator is not the update's to relax.
        self._wait_idle(hold_linux=True)
        if "--launch-helper-source" in self.install_args:
            # The drain can take an hour; check the store again right before
            # anything stops. A Refused here undoes the drain with nothing
            # installed.
            slow = store_volume_slow(cfg, sys_, receipt=self.receipt)
            if slow:
                raise Refused(f"Tart store volume slow after the drain, before pool off: {slow}")
            self.receipt.step("store-volume", "still fast enough after the drain")
        self.phase = "off"
        self._latch_stall()
        off = tartci(cfg, sys_, "pool", "off", *self.flag)
        if off.rc == POOL_OFF_CAPACITY and self._floor_reread():
            off = tartci(cfg, sys_, "pool", "off", *self.flag)
        self._record_stopped(off.out)
        if off.rc in POOL_OFF_REFUSALS:
            # pool off checked a precondition and stopped nothing (on m3 the
            # capacity census timed out). The drain is undone by the recovery,
            # so this is a refusal: it must not spend the 6 h attempt or count
            # toward the halt the way a failed install does.
            raise Refused(f"pool off refused (exit {off.rc}), nothing stopped: {off.text}")
        if off.rc != 0:
            raise Failed(f"pool off failed: {off.text}")
        self.receipt.step("off")
        self.phase = "tart-upgrade"
        self._tart_upgrade()
        if self.pin_path is not None and self.approval is not None:
            self.phase = "pin"
            self._write_pin(self.approval.read_text())
            self.pin_moved = True
            self.receipt.step("pin", "new launcher approval pinned (previous in the snapshot)")
            self.receipt.step("install-dry-run", "checking installer staging after the pin move; dry-run does not perform pin validation")
            dry = tartci(cfg, sys_, *self.install_args, repository=self.repository)
            if dry.rc != 0:
                self.receipt.step("install-dry-run", f"refused: {dry.text[:300]}", ok=False)
                raise Refused(f"sealed-launcher post-pin installer staging refused: {dry.text}")
            self.receipt.step("install-dry-run", "staging checks ok; pin validation runs in install --apply")
        self.phase = "install"
        self.install_started = sys_.now()
        self._install(self.install_args)
        self.receipt.step("install", f"applied {self.target[:12]}")
        self.phase = "relay"
        self._relay()
        self.phase = "pool-on"
        if not self._pool_on():
            if self.spawn_failure:
                what = ("the interval guard did not come back" if self.spawn_state == GUARD_DOWN
                        else "lanes did not start")
                raise Failed(f"{what} after pool on: {self.spawn_failure}")
            if self.approval is not None and LAUNCH_PROBE_FAILED.search(
                    getattr(self, "pool_on_text", "") or ""):
                raise LauncherConsent(self.pool_on_text)
            raise Failed("pool on failed after install")
        self.phase = "verify"
        verify(cfg, sys_, self.target, self.receipt,
               lane_start_since=getattr(self, "install_started", None))
        self._publish_tart()
        self.phase = "support-agents"
        self._support_agents()
        self._vm_dhcp_verify()

    def _update_held(self) -> None:
        """Update a host an operator holds OFF without changing its pool.

        No drain, no `pool off` (it is off; a transition would also make this
        update the last recorded pool change and so un-hold the host on the
        next run), no Tart upgrade (it boots a probe VM and needs the pool
        verified on), no `pool on`, and no VM network probe. The installer
        requires the pool off and leaves it off; verification is the part
        that needs no lane: the generation executed and the launchd guard.
        """
        cfg, sys_ = self.cfg, self.sys
        self.phase = "held-off"
        state = self._pool_state()
        if state != "off":
            raise Refused(f"pool is {state}, not the operator's off it was a moment ago; "
                          "not updated")
        self.receipt.step("held-off", f"pool {describe_prior(self.pool_prior)}: installing "
                          "with the pool off; it stays off")
        if self.pin_path is not None and self.approval is not None:
            self.phase = "pin"
            self._write_pin(self.approval.read_text())
            self.pin_moved = True
            self.receipt.step("pin", "new launcher approval pinned (previous in the snapshot)")
            dry = tartci(cfg, sys_, *self.install_args, repository=self.repository)
            if dry.rc != 0:
                self.receipt.step("install-dry-run", f"refused: {dry.text[:300]}", ok=False)
                raise Refused(f"sealed-launcher post-pin installer staging refused: {dry.text}")
            self.receipt.step("install-dry-run", "staging checks ok; pin validation runs in install --apply")
        self.phase = "install"
        self._install(self.install_args)
        self.receipt.step("install", f"applied {self.target[:12]}")
        self.phase = "relay"
        self._relay()
        self.phase = "verify"
        verify_held(cfg, sys_, self.target, self.receipt)
        self.phase = "support-agents"
        self._support_agents()

    def _hold_off(self) -> str:
        """A held host's recovery: the pool stays as the operator left it.

        Never `pool on` or `undrain`. Returns the pool state it is in."""
        state = self._pool_state_quiet()
        self.receipt.step("pool-restore", f"held by {self.pool_prior.get('set_by')}: left "
                          f"{state} (no pool on)", ok=state == "off")
        return state

    def _support_agents(self) -> None:
        """Converge the declared support agents with the installed generation.

        Non-fatal by design: the lanes are verified and serving by now, and a
        janitor's plist must not be able to take the serving generation back.
        A failure is a receipt step with ok=False, an event in the support
        agents' own log, and a tartci doctor fleet finding.
        """
        try:
            result = installed_tartci(self.cfg, self.sys, "fleet-macos", "support-agents",
                                      "auto", timeout=300)
        except Exception as exc:  # noqa: BLE001 - never fails the lane update
            self.receipt.step("support-agents", f"{type(exc).__name__}: {exc}", ok=False)
            return
        self.receipt.step("support-agents", result.text.strip()[-1500:], ok=result.rc == 0)

    def _vm_dhcp_verify(self) -> None:
        """Prove the VM network with one probe before the lanes clone freely.

        Non-fatal: the lanes are already verified and serving, and the
        breaker fails open if this cannot be written.
        """
        try:
            result = installed_tartci(self.cfg, self.sys, "vm-dhcp", "verify",
                                      "--reason", "self_update", timeout=60)
        except Exception as exc:  # noqa: BLE001 - never fails the lane update
            self.receipt.step("vm-dhcp-verify", f"{type(exc).__name__}: {exc}", ok=False)
            return
        self.receipt.step("vm-dhcp-verify", result.text.strip()[-500:], ok=result.rc == 0)

    def _tart_upgrade(self) -> None:
        """Move Tart to the pin while the pool is off, proven by a VM boot.

        Tart must not be replaced while a VM runs; after `pool off` none can,
        and a leftover Tart VM process refuses. The previous kegs stay
        installed: if the upgrade, its version, its Softnet or the boot check
        fails, the new kegs are removed so the previous ones are linked again,
        the failure is recorded so this pin is not retried here, and the
        TartCI update goes on. When the previous Tart does not come back the
        host stays OFF (TartBroken).
        """
        # The tap read uncached: the plan's answer may be an hour old.
        decision = tart_decision(self.cfg, self.sys, fresh=True)
        if decision is None:
            return
        if decision.refusal:
            self.receipt.step("tart-upgrade", decision.describe(), ok=False)
            return
        run, pin = _pin_run(self.sys), decision.pin
        running = self.sys.run(["pgrep", "-f", tart_pin.TART_RUN_PATTERN], timeout=10)
        if running.rc == 0:
            reason = (f"a Tart VM process was still running after pool off: "
                      f"{running.out.strip()[:200]}")
            # Found only after the drain: without a record the next turn
            # would drain again for the same refusal.
            tart_pin.record_deferral(self.cfg.state_dir, pin, self.sys.now(), reason)
            self.receipt.step("tart-upgrade", f"Tart {decision.installed} stays: {reason}; "
                              f"deferred for {tart_pin.DEFER_SECONDS // 3600} h", ok=False)
            return
        boot = tart_boot_target(self.cfg)
        if boot is None:
            self.receipt.step("tart-upgrade", f"Tart {decision.installed} stays: the installed "
                              "profile names no golden and tart_home to boot-check it with",
                              ok=False)
            return
        records = self.cfg.state_dir.parent / "scratch-vms"
        if decision.prove_only:
            failure, cleanup = tart_pin.boot_check(run, boot[0], boot[1], os.getpid(),
                                                   self.sys.now(), records, self.sys.sleep)
            self._tart_cleanup_step(cleanup)
            self.receipt.step("tart-upgrade", f"canary boot check of Tart {decision.installed}: "
                              + (failure or "booted"), ok=failure is None)
            if failure:
                tart_pin.record_failure(self.cfg.state_dir, pin, self.sys.now(), failure)
            else:
                self.tart_proven = pin
            return
        names = (pin.formula.rsplit("/", 1)[-1], pin.softnet_formula.rsplit("/", 1)[-1])
        self.tart_before = (decision, tart_pin.opt_links(names))
        # On disk first: a SIGKILL from here on leaves a record that
        # recover_interrupted holds the host OFF for, instead of pool on.
        _write_json(self.cfg.state_dir / tart_pin.PENDING,
                    {"installed": decision.installed, "pin": pin.version,
                     "before": self.tart_before[1], "at": self.sys.now()})
        upgrade = self.sys.run([tart_pin.BREW, "upgrade", pin.formula, pin.softnet_formula],
                               env=tart_pin.BREW_ENV, timeout=tart_pin.UPGRADE_TIMEOUT_S)
        after = tart_pin.installed_tart(run)
        softnet = tart_pin.opt_links(names[1:])[names[1]] or ""
        if upgrade.rc != 0:
            failure = f"brew upgrade exit {upgrade.rc}: {upgrade.text.strip()[-200:]}"
        elif after != pin.version:
            failure = f"brew installed Tart {after}, not {pin.version}"
        elif not softnet.endswith("/" + pin.softnet_version):
            failure = f"Softnet links {softnet or 'nothing'}, not {pin.softnet_version}"
        else:
            failure = self._tart_archive_failure(pin, softnet_moved=(
                self.tart_before[1][names[1]] != softnet))
        if failure is None:
            failure, cleanup = tart_pin.boot_check(run, boot[0], boot[1], os.getpid(),
                                                   self.sys.now(), records, self.sys.sleep)
            self._tart_cleanup_step(cleanup)
        if failure is None:
            self._tart_settled()
            self.receipt.step("tart-upgrade", f"Tart {decision.installed} -> {pin.version}, "
                              f"Softnet {pin.softnet_version}; a clone of {boot[0]} booted")
            self.tart_proven = pin
            return
        self.receipt.step("tart-upgrade", f"Tart {decision.installed} -> {pin.version} failed: "
                          f"{failure}", ok=False)
        tart_pin.record_failure(self.cfg.state_dir, pin, self.sys.now(), failure)
        self._tart_roll_back()

    def _tart_archive_failure(self, pin: tart_pin.Pin, softnet_moved: bool) -> str | None:
        """The archives brew downloaded must be the pinned bytes: a re-cut
        release under the same version has another sha256."""
        run = _pin_run(self.sys)
        checks = [(pin.formula, pin.sha256)]
        if softnet_moved:
            checks.append((pin.softnet_formula, pin.softnet_sha256))
        for formula, want in checks:
            digest, where = tart_pin.archive_sha256(run, formula)
            if digest is None:
                return f"could not hash the downloaded {formula} archive: {where}"
            if digest != want:
                return (f"the downloaded {formula} archive {where} has sha256 {digest[:12]}, "
                        f"the pin is {want[:12]}")
        return None

    def _tart_settled(self) -> None:
        self.tart_before = None
        (self.cfg.state_dir / tart_pin.PENDING).unlink(missing_ok=True)

    def _tart_cleanup_step(self, cleanup: str | None) -> None:
        if cleanup:
            self.receipt.step("tart-check-cleanup", cleanup, ok=False)

    def _tart_roll_back(self) -> None:
        """Bring back the Tart and Softnet linked before the upgrade, or raise
        TartBroken. Tart first, then Softnet."""
        decision, before = self.tart_before
        pin = decision.pin
        run = _pin_run(self.sys)
        problems, restored = [], []
        now = tart_pin.opt_links(tuple(before))
        for formula in (pin.formula, pin.softnet_formula):
            name = formula.rsplit("/", 1)[-1]
            if before[name] and now[name] != before[name]:
                problem = tart_pin.roll_back(run, formula)
                if problem:
                    problems.append(problem)
                elif tart_pin.opt_links((name,))[name] != before[name]:
                    problems.append(f"{name} links {tart_pin.opt_links((name,))[name]} after the "
                                    f"rollback, not {before[name]}")
                else:
                    restored.append(f"{name} {before[name]}")
        back = tart_pin.installed_tart(run)
        self._tart_settled()
        if problems or back != decision.installed:
            detail = (f"Tart is {back or 'NOT runnable'} now, expected {decision.installed}"
                      + (f": {'; '.join(problems)}" if problems else ""))
            self.receipt.step("tart-rollback", detail, ok=False)
            raise TartBroken(f"Tart rollback failed: {detail}")
        self.receipt.step("tart-rollback",
                          (f"restored {', '.join(restored)}; " if restored else
                           "nothing was relinked; ") + f"Tart {back} answers")

    def _publish_tart(self) -> None:
        """On the canary, once the pool is verified on the proven Tart: tell
        the fleet, which adopts it after the soak."""
        pin = self.tart_proven
        if pin and self.cfg.tart_canary == self.me:
            tart_pin.published_verified(self.cfg.state_dir, pin, self.sys.now())
            self.receipt.step("tart-verified", f"Tart {pin.version} published for the fleet")

    def _linux_hold_path(self) -> Path:
        return Path(os.environ.get("TARTCI_POOL_LINUX_HOLD_FILE")
                    or self.cfg.home / ".config" / "tartci" / "pool-update-linux-open")

    def _linux_hold(self, open_: bool) -> None:
        """Keep Linux lanes admitting while the drain waits only on macOS lanes.

        The drain closes admission on every lane at once, so a macOS gate job
        that runs for an hour also stalls an idle Linux lane that has nothing
        to do with it. The hold file carries the current epoch, which the Linux
        runner reads with a short TTL: refreshed on every poll while a macOS lane
        is busy, removed the moment none is, and left to expire if this process
        dies. The wait ends only on a plan taken with the hold removed, so
        nothing is stopped while a Linux job it let in is running.
        """
        path = self._linux_hold_path()
        try:
            if open_:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
                tmp.write_text(f"{int(self.sys.now())} {os.getpid()}\n")
                os.replace(tmp, path)
            else:
                path.unlink(missing_ok=True)
        except OSError:
            # Best effort: a hold that cannot be written leaves Linux drained,
            # exactly as before.
            pass

    def _wait_idle(self, *, allow_now: bool = False, hold_linux: bool = False) -> None:
        # A hold left by an update that died is not this wait's to honour.
        self._linux_hold(False)
        try:
            self._wait_idle_held(allow_now=allow_now, hold_linux=hold_linux)
        finally:
            self._linux_hold(False)

    def _wait_idle_held(self, *, allow_now: bool = False, hold_linux: bool = False) -> None:
        started = self.sys.now()
        deadline = started + self.cfg.wait_seconds
        waiting_on: list[str] | None = None
        noted = started
        unknown_started: dict[str, float] = {}
        holding = False
        while True:
            plan = tartci(self.cfg, self.sys, "pool", "off", "--plan", *self.flag)
            if holding and not self._linux_hold_path().exists():
                # Someone wrote the pool state since the last poll (any write
                # removes the hold): it is no longer this update's drain.
                hold_linux = False
            if plan.rc == 0:
                if not holding:
                    break
                # This plan was taken with Linux admitting. Close the hold and
                # plan again: only an idle pool with admission closed counts.
                holding = False
                self._linux_hold(False)
                continue
            if plan.rc == POOL_OFF_CAPACITY and self._floor_reread():
                continue
            if plan.rc in POOL_OFF_REFUSALS and plan.rc != 12:
                # A capacity refusal stops nothing: the drain is undone by the
                # recovery, so it must not spend the attempt or count toward
                # the halt. m1 on 2026-10-03 drained, waited 28 min, got exit
                # 11 here, and recorded a failed attempt.
                raise Refused(f"pool off --plan refused (exit {plan.rc}), nothing stopped: "
                              f"{clip_refusal(plan.text)}")
            if plan.rc != 12:
                raise Failed(f"pool off --plan refused (exit {plan.rc}): {plan.text[:300]}")
            # Say what the drain waits on, once per change: a receipt that
            # reads only "drain" for half an hour looks stuck (m1, 2026-10-16,
            # waiting on one Forge gate job).
            rows = mid_job_lanes(f"{plan.out}\n{plan.err}")
            busy_rows, unknown_phases = wait_idle_rows(rows)
            # An exit-12 plan without its lane section is still an unknown
            # refusal; retain the historical bounded wait instead of treating
            # malformed output as proof that the pool is idle.
            if not rows:
                busy_rows = ["an owned lane (not named)"]
            now = self.sys.now()
            unknown_started = {phase: unknown_started.get(phase, now)
                               for phase in unknown_phases}
            expired = [phase for phase, since in unknown_started.items()
                       if now - since >= self.cfg.wait_idle_unknown_phase_seconds]
            if expired:
                phase = expired[0]
                self.receipt.step("wait-idle", f"wait_idle_unknown_phase:{phase}", ok=False)
                raise Refused(f"wait-idle unknown heartbeat phase {phase!r} exceeded "
                              f"{self.cfg.wait_idle_unknown_phase_seconds}s")
            # Stop admitting Linux work for the last third of the budget, so a
            # job the hold let in cannot outlast the deadline the macOS lane
            # was still inside.
            holding = (hold_linux and now < deadline - self.cfg.wait_seconds // 3
                       and any("tart-runner-macos" in row.split(":", 1)[0] for row in busy_rows))
            self._linux_hold(holding)
            busy = busy_rows + [f"unknown heartbeat phase {phase!r}" for phase in unknown_phases]
            if not busy:
                break
            lanes = "; ".join(busy) or "an owned lane (not named)"
            if busy != waiting_on:
                waiting_on = busy
                noted = now
                self.receipt.step("wait-idle", "waiting on " + lanes)
            elif now - noted >= WAIT_IDLE_NOTE_SECONDS:
                # Unchanged, but say so: m1 on 2026-10-22 waited on one job
                # with steps at 08:00 and 08:55 and nothing between, which
                # reads as a hung update.
                noted = now
                self.receipt.step("wait-idle", f"still waiting on {lanes}, "
                                  f"{int((noted - started) // 60)} min")
            if now >= deadline:
                drain_timeout_alert(self.cfg, self.me, busy, self.sys.now() - started,
                                    self.sys.now())
                raise Failed(f"a lane was still mid-job after {self.cfg.wait_seconds}s: "
                             + ("; ".join(busy) or "(not named)"))
            self.sys.sleep(self.cfg.poll_seconds)
        drain_timeout_alert(self.cfg, self.me, None, self.sys.now() - started, self.sys.now())
        self.receipt.step("wait-idle", "no owned lane mid-job")

    def _writer_fence(self) -> list[str]:
        """The `shipyard writer-domain-exec` prefix for a write to ~/.local/bin.

        The install writes ~/.local/bin/tartci, inside Shipyard's protected
        writer domain. On 2026-10-02 m3's install landed in the middle of a
        Shipyard Sandbox E2E audit on the same host, which attributed the
        write to the sandbox and failed. Shipyard's own command takes the
        writer domain SHARED around the child (the audit holds it EXCLUSIVE),
        so the protocol is not copied here to drift. A host without Shipyard,
        or with one too old to have the command, has no audit to fence.
        """
        shipyard = self.cfg.home / ".local" / "bin" / "shipyard"
        if not shipyard.is_file():
            return []
        probe = self.sys.run([str(shipyard), "writer-domain-exec", "--help"], timeout=30)
        if probe.rc != 0:
            return []
        return [str(shipyard), "writer-domain-exec", "--path", str(self.cfg.shim), "--"]

    def _repair_orphaned_lock(self, *, installed: bool) -> None:
        """Recover a pool transition lock this run's own failed child orphaned.

        The installer and `pool on` both take the lock. An installer that dies
        holding it (its restore trap aborted on m5studio, 2026-12-06) made the
        rollback's own install and every pool on fail "pool transition busy"
        for the rest of the run. Only a lock whose recorded holder is dead is
        touched, and only through `pool repair-lock`, which itself refuses
        while admission is open, while a Runner.Worker or a Tart VM runs, or
        when the lock changes under it.
        """
        holder = orphaned_lock_holder(self.cfg.home, self.sys)
        if holder is None:
            return
        run = installed_tartci if installed else tartci
        repaired = run(self.cfg, self.sys, "pool", "repair-lock")
        self.receipt.step("lock-repair",
                          (f"recovered the pool transition lock of dead pid {holder}"
                           if repaired.rc == 0 else
                           f"lock of dead pid {holder} not repaired (exit {repaired.rc}): "
                           f"{repaired.text[:200]}"),
                          ok=repaired.rc == 0)

    def _install(self, args: list[str], python: str | None = None) -> None:
        fence = self._writer_fence()
        env = census_env(self.repository)
        if python:
            # Only a rollback names one. TARTCI_ROLLBACK_PYTHON outranks the
            # snapshot profile's host.python, which may name the switch the
            # preflight refused; an older installer reads TARTCI_PYTHON only.
            env["TARTCI_PYTHON"] = python
            if python.startswith("/"):
                env["TARTCI_ROLLBACK_PYTHON"] = python
        for attempt in range(1, INSTALL_ATTEMPTS + 1):
            self._repair_orphaned_lock(installed=False)
            result = self.sys.run_critical([*fence, "./tartci", *args, "--apply"],
                                           cwd=str(self.cfg.checkout), env=env,
                                           timeout=INSTALL_TIMEOUT,
                                           record=self.cfg.state_dir / "installer.json")
            if result.rc == 0:
                return
            if fence and result.rc == WRITER_DOMAIN_OVERLAP_EXIT and WRITER_DOMAIN_OVERLAP in result.text:
                # Nothing was written: the child never started. Defer to a
                # later cycle rather than spend the attempt.
                self.receipt.step("writer-lease", result.text[:300], ok=False)
                raise WriterDomainBusy(f"{WRITER_DOMAIN_OVERLAP}: a Shipyard sandbox audit owns "
                                       f"the writer domain; install deferred: {result.text[:200]}")
            self.receipt.step("install", f"attempt {attempt} failed: {failure_excerpt(result.text)}",
                              ok=False)
            if result.rc == EXIT_TIMED_OUT:
                # Never install on top of an interrupted install: recovery reads
                # what the installer's restore trap left and decides.
                raise Failed(f"install --apply timed out: {result.text[:300]}")
            if attempt == INSTALL_ATTEMPTS:
                raise Failed(f"install --apply failed {INSTALL_ATTEMPTS} times: {result.text}")
            self.sys.sleep(INSTALL_RETRY_SECONDS)

    def _relay(self) -> None:
        if not relay_enabled(self.cfg):
            return
        relay = self.sys.run(["python3", "scripts/network_profile.py", "reconcile", "--json"],
                             cwd=str(self.cfg.checkout))
        value = {}
        try:
            value = json.loads(relay.out)
        except json.JSONDecodeError:
            pass
        if relay.rc != 0 or value.get("ok") is not True or not value.get("probe"):
            raise Failed(f"relay reconcile/probe failed: {relay.text[:300]}")
        self.receipt.step("relay", f"reconciled; probe: {value.get('probe')}")

    def _write_pin(self, text: str) -> None:
        tmp = self.pin_path.with_name(f".{self.pin_path.name}.new")
        tmp.write_text(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.pin_path)

    POOL_ON_BACKOFF = (15, 45, 90)

    def _pool_on(self, *, restore_receipt: bool = False) -> bool:
        """`pool on`, and during a launchd stall the lanes demand-spawned and
        seen running. False when pool on failed, or when it succeeded and the
        lanes did not start: then `spawn_failure` says why and pool on is not
        retried (the pool is on; reinstalling would not start a lane).
        Never on a held host: an operator's off is not this update's to undo."""
        self.spawn_failure = self.spawn_state = None
        if self.held:
            self.receipt.step("pool-on", "skipped: the pool is held off by "
                              f"{self.pool_prior.get('set_by')}", ok=False)
            return False
        for attempt in range(1, self.POOL_ON_ATTEMPTS + 1):
            self._repair_orphaned_lock(installed=True)
            args = ["pool", "on"]
            if restore_receipt:
                args.append("--restore-receipt")
            on = installed_tartci(self.cfg, self.sys, *args)
            self.pool_on_text = on.text
            if on.rc == 0:
                self.receipt.step("pool-on", "installed shim" +
                                  ("; restored prior receipted serving set without fresh relay proof"
                                   if restore_receipt else ""))
                # Every pool on demand-spawns and verifies its lanes, stall or
                # not: a launchd timer stall can open while the pool is off
                # (Tart upgrade, install, relay, rollback), after the last
                # latch, and a kickstart of a lane that is already running is
                # harmless. stdout: Result.text is stderr whenever stderr is
                # not empty, and the lane lines are on stdout.
                failure = self._demand_spawn(on.out)
                if failure:
                    self.spawn_failure, self.spawn_state = failure
                    self.spawn_failures.append(self.spawn_failure)
                    return False
                return True
            self.receipt.step("pool-on", f"attempt {attempt} failed (exit {on.rc}): {on.text[:300]}",
                              ok=False)
            if attempt < self.POOL_ON_ATTEMPTS:
                self.sys.sleep(self.POOL_ON_BACKOFF[attempt - 1])
        return False

    # ── launchd timer stall ─────────────────────────────────────────────
    def _latch_stall(self) -> None:
        """Read the stall again right before a pool off, while the guard runs."""
        self.guard_owner_before = fresh_guard_owner(self.cfg.state_dir, self.sys.now())
        self.receipt.value["guard_owner_before"] = self.guard_owner_before
        if not self.stall:
            self.stall = stall_since(self.cfg.state_dir, self.sys.now())
        if self.stall and not self.receipt.value.get("launchd_stall"):
            self.receipt.value["launchd_stall"] = self.stall
            state = ("launchd timer state unknown" if self.stall == "unknown" else
                     f"launchd timer stall open since {self.stall}")
            self.receipt.step("launchd-stall", f"{state}: every lane this update stops "
                              "is demand-spawned back and verified running")

    def _record_stopped(self, text: str) -> None:
        for label in _BOOTED_OUT.findall(text or ""):
            if label not in self.stopped_lanes:
                self.stopped_lanes.append(label)
        self.receipt.value["stopped_lanes"] = list(self.stopped_lanes)

    def _lane_state(self, label: str) -> tuple[bool, int | None, int | None]:
        """(running, runs, pid) for one lane from `launchctl print`."""
        import launchd_interval_guard as guard  # noqa: PLC0415 - sibling module
        result = self.sys.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], timeout=10)
        if result.rc != 0:
            return False, None, None
        fields = guard.parse_print(result.out)  # top-level fields only
        # Running means launchd reports a live pid; "state = running" alone
        # is not proof the supervisor process exists.
        running = fields.get("pid", "").isdigit()
        runs = fields.get("runs", "")
        pid = fields.get("pid", "")
        return running, int(runs) if runs.isdigit() else None, int(pid) if pid.isdigit() else None

    def _demand_spawn(self, on_out: str) -> tuple[str, str] | None:
        """Start every lane `pool on` enabled with `launchctl kickstart` and
        wait until each is running, then until the interval guard, which lives
        in the lane supervisors, writes a pass again. None on success, else
        (why not, the pool state that leaves: LANES_DOWN or GUARD_DOWN).

        A lane counts only while it runs (a pid): a supervisor that started
        and exited serves nothing, and in the stall its respawn pends, so it
        is kicked again on every poll. Plain `kickstart`, never `-k`: it is a
        no-op on a lane already running and never kills one mid-job. Once
        launchd's SIGKILL is pending (`terminating`) each lane is kicked once
        and nothing is waited for.
        """
        enabled = list(dict.fromkeys(_ENABLED.findall(on_out or "")))
        if not enabled:
            if self.stopped_lanes:
                failure = (f"pool on named no lane it enabled, but this update stopped "
                           f"{len(self.stopped_lanes)}: {', '.join(self.stopped_lanes)}")
                self.receipt.step("demand-spawn", failure, ok=False)
                return failure, LANES_DOWN
            self.receipt.step("demand-spawn", "pool on enabled no lane and none was stopped")
            return None
        unknown_stopped = any(label.startswith("<unknown ") for label in self.stopped_lanes)
        expected = installed_lane_labels(self.cfg) if unknown_stopped else set(self.stopped_lanes)
        if unknown_stopped and not expected:
            failure = "pool on could not verify lanes from a legacy receipt without stopped_lanes"
            self.receipt.step("demand-spawn", failure, ok=False)
            return failure, LANES_DOWN
        skipped = [label for label in expected if label not in enabled]
        if skipped:
            retired = set()
            installed = _read_json(self.cfg.install_receipt)
            if isinstance(installed, dict):
                labels = installed.get("retired_launchd_labels")
                if isinstance(labels, list):
                    retired = {label for label in labels if isinstance(label, str)}
            unexpected = [label for label in skipped if label not in retired]
            if unexpected:
                failure = ("pool on omitted lanes stopped by this update and they are not "
                           f"listed as intentional generation removals: {', '.join(unexpected)}")
                self.receipt.step("demand-spawn", failure, ok=False)
                return failure, LANES_DOWN
            self.receipt.step("demand-spawn", "stopped but not enabled by this generation's "
                              f"pool on (retired by this generation): {', '.join(skipped)}")
        started = self.sys.now()
        kicks: dict[str, int] = {}
        kick_errors: dict[str, str] = {}

        def kick(label: str) -> None:
            result = self.sys.run(["launchctl", "kickstart", f"gui/{os.getuid()}/{label}"],
                                  timeout=15)
            kicks[label] = kicks.get(label, 0) + 1
            if result.rc != 0:
                kick_errors[label] = f"exit {result.rc}: {result.text.strip()[:120]}"

        if self.terminating:
            for label in enabled:
                kick(label)
            self.receipt.step("demand-spawn", f"kicked {len(enabled)} lanes once; not verified "
                              "(terminated, launchd's SIGKILL is pending)",
                              ok=not kick_errors)
            if kick_errors:
                failure = "terminated recovery kickstart failed: " + "; ".join(
                    f"{label} ({error})" for label, error in sorted(kick_errors.items()))
                self.receipt.step("demand-spawn", failure, ok=False)
                return failure, LANES_DOWN
            return None
        pending = list(enabled)
        exited: dict[str, int] = {}
        deadline = started + LANE_SPAWN_TIMEOUT_SECONDS
        while True:
            still = []
            for label in enabled:
                running, runs, _ = self._lane_state(label)
                if running:
                    continue
                if runs is not None:
                    exited[label] = runs
                still.append(label)
            pending = still
            if not pending or self.sys.now() >= deadline:
                break
            for label in pending:
                kick(label)
            self.sys.sleep(LANE_SPAWN_POLL_SECONDS)
        if pending:
            detail = "; ".join(f"{label} ({kicks.get(label, 0)} kicks"
                               + (f", runs {exited[label]}" if label in exited else "")
                               + (f", last {kick_errors[label]}" if label in kick_errors else "")
                               + ")" for label in pending)
            failure = (f"{len(pending)} of {len(enabled)} lanes not running "
                       f"{LANE_SPAWN_TIMEOUT_SECONDS} s after demand spawns: {detail}")
            self.receipt.step("demand-spawn", failure, ok=False)
            return failure, LANES_DOWN
        self.receipt.step("demand-spawn", f"{len(enabled)} lanes running after pool on "
                          f"({sum(kicks.values())} kickstarts)")
        if self.guard_owner_before is None:
            # No guard pass from a live supervisor before pool off (guard
            # disabled with TARTCI_INTERVAL_GUARD=0, or never deployed): there is
            # no guard to prove came back, so do not fail the update on it.
            self.receipt.step("demand-spawn", "no interval guard receipt before pool off; "
                              "guard check skipped")
            return None
        deadline = self.sys.now() + GUARD_BACK_TIMEOUT_SECONDS
        while True:
            ts, owner = guard_receipt(self.cfg.state_dir)
            live_pids = set()
            down = []
            for label in enabled:
                running, _, pid = self._lane_state(label)
                if running and pid is not None:
                    live_pids.add(pid)
                else:
                    down.append(label)
            for label in down:
                kick(label)
            if (not down and ts is not None and ts >= started and owner is not None
                    and any(owner_belongs_to_lane(self.sys, owner, pid)
                            for pid in live_pids)):
                self.receipt.step("demand-spawn", "interval guard running again "
                                  f"(pass at {_iso(ts)}, supervisor pid {owner})")
                return None
            if self.sys.now() >= deadline:
                if down:
                    failure = (f"{len(down)} of {len(enabled)} lanes stopped while waiting for "
                               f"the interval guard: {', '.join(down)}")
                    self.receipt.step("demand-spawn", failure, ok=False)
                    return failure, LANES_DOWN
                failure = (f"no interval guard pass from a new live lane supervisor within "
                           f"{GUARD_BACK_TIMEOUT_SECONDS} s of the lanes starting (last pass "
                           f"{_iso(ts) if ts else 'never'}, owner pid "
                           f"{owner if owner is not None else 'unknown'}): no new lane supervisor "
                           "proved it is running")
                self.receipt.step("demand-spawn", failure, ok=False)
                return failure, GUARD_DOWN
            self.sys.sleep(GUARD_BACK_POLL_SECONDS)

    def _reinstall_previous(self, *, failed_source_env: dict[str, str | None] | None = None) -> None:
        """Reinstall the snapshot generation from its own commit (pin + bundle)."""
        cfg, sys_ = self.cfg, self.sys
        current_env = fleet_source_env_snapshot()
        try:
            restore_fleet_source_env(current_env |
                                     {name: fleet_source_env(self.previous_fleet_source).get(name)
                                      for name in FLEET_SOURCE_ENV})
            _checkout(cfg, sys_, self.previous)
            result = tartci(cfg, sys_, "support-manifest", "write", "--root", ".",
                            "--output", ".tartci-support-manifest.json")
            if result.rc != 0:
                raise Failed(f"support-manifest for {self.previous[:12]}: {result.text}")
            args = ["fleet-macos", "install", str(self.snapshot / "profile.toml"),
                    "--support-source", ".", "--support-manifest", ".tartci-support-manifest.json"]
            if self.helper is not None:
                self._write_pin((self.snapshot / "approved.sha256").read_text())
                self.receipt.step("pin-restore", "previous approval restored from the snapshot")
                args += ["--launch-helper-source", str(self.snapshot / "TartCILauncher.app")]
                # The layout the snapshot ran, explicitly: a v1 -> v2 move rolls
                # back to v1 with the opt-in still present. A v2 rollback names
                # the signing keychain, which the installer uses only when the
                # previous generation's signed set cannot simply be pointed at
                # again.
                snap = _read_json(self.snapshot / "snapshot.json") or {}
                layout = (snap.get("launcher_layout")
                          if snap.get("launcher_layout") in ("v1", "v2") else "v1")
                args += ["--launcher-layout", layout]
                if layout == "v2":
                    args += self.launch_set_args()
            self._install(args, python=self._restore_previous_python())
        except BaseException:
            # The failed target may still be live. Keep its source selected so
            # recovery helpers cannot reinstall the old code with the new
            # generation's profile source.
            restore_fleet_source_env(failed_source_env or current_env)
            raise

    def _restore_previous_python(self) -> str | None:
        """Pin the interpreter the previous generation's lanes ran (else its
        old pin) and return it, for the rollback install."""
        snap = (_read_json(self.snapshot / "snapshot.json") if self.snapshot else None) or {}
        previous = snap.get("python") if isinstance(snap.get("python"), str) else None
        pin_value = snap.get("python_pin") if isinstance(snap.get("python_pin"), str) else None
        pin = python_pin_path(self.cfg.home)
        # The pin names what the rollback installs: the installer honours
        # TARTCI_ROLLBACK_PYTHON only when it equals the pin or a lane's.
        restore = previous if previous and previous.startswith("/") else pin_value
        if restore:
            pin.parent.mkdir(parents=True, exist_ok=True)
            tmp = pin.with_name(f".{pin.name}.rollback")
            tmp.write_text(restore + "\n")
            os.replace(tmp, pin)
        if restore or previous:
            self.receipt.step("python-restore",
                              f"rollback runs the previous interpreter {restore or previous}")
        return restore or previous

    def _pool_state(self) -> str:
        status = installed_tartci(self.cfg, self.sys, "pool", "status", "--json")
        try:
            return str(json.loads(status.out).get("state") or "unknown")
        except (json.JSONDecodeError, AttributeError):
            return "unknown"

    def _ensure_on(self, *, allow_reinstall: bool = True,
                   restore_receipt: bool = False,
                   failed_previous_source_env: dict[str, str | None] | None = None) -> str:
        """Put the host back in service, whatever else failed. Returns the
        resulting pool state: "on", "undrained", or what the host is left in.

        `pool on` first. If it refuses (e.g. a receipt it rejects after a
        macOS update), the running generation is reinstalled from its own
        commit, which rewrites that receipt, and `pool on` is tried again. A
        reinstall needs the pool off, so a draining host is first waited idle
        and taken off; if it never goes idle, it is UNDRAINED instead (admission
        reopened, agents re-enabled), which restores exactly the service it had
        and never strands it drained. `allow_reinstall=False` (a terminated
        run, with launchd's SIGKILL pending) tries `pool on` only.

        A held host (an operator's off) is left off: see _hold_off.
        """
        if self.held:
            return self._hold_off()
        if self._pool_on(restore_receipt=restore_receipt):
            return "on"
        if self.spawn_failure:
            # The pool is on; its lanes or guard did not come back. A reinstall
            # would not start them either, so the host is reported as it is
            # and alerted.
            return self.spawn_state or LANES_DOWN
        state = self._pool_state()
        if not allow_reinstall:
            return self._undrain_or(state)
        running = self._running()
        if running not in (self.previous, self.target):
            return self._undrain_or(state)
        if state == "draining":
            try:
                self._wait_idle()
                off = tartci(self.cfg, self.sys, "pool", "off", *self.flag)
                if off.rc != 0:
                    raise Failed(f"pool off before reinstall failed: {off.text[:200]}")
            except Failed as exc:
                self.receipt.step("reinstall-for-pool-on", f"not reinstalled: {exc}", ok=False)
                return self._undrain_or(self._pool_state())
        try:
            if running == self.previous and self.snapshot is not None:
                self.receipt.step("reinstall-for-pool-on",
                                  f"pool on refused; reinstalling {self.previous[:12]}")
                self._reinstall_previous(failed_source_env=failed_previous_source_env)
            else:
                self.receipt.step(
                    "reinstall-for-pool-on",
                    f"pool on refused; reinstalling {self.target[:12]}, the generation that "
                    "FAILED verification, only because it is what this host runs now and "
                    "serving on it beats leaving the host off")
                _checkout(self.cfg, self.sys, self.target)
                manifest = tartci(self.cfg, self.sys, "support-manifest", "write", "--root", ".",
                                  "--output", ".tartci-support-manifest.json")
                if manifest.rc != 0:
                    raise Failed(f"support-manifest for {self.target[:12]}: {manifest.text[:200]}")
                self._install(self.install_args)
        except Exception as exc:  # noqa: BLE001 - recorded; the host stays as it is
            self.receipt.step("reinstall-for-pool-on", f"{type(exc).__name__}: {exc}", ok=False)
            return self._pool_state()
        if self._pool_on(restore_receipt=restore_receipt):
            return "on"
        return (self.spawn_state or LANES_DOWN) if self.spawn_failure else self._pool_state()

    def _undrain_or(self, state: str) -> str:
        if state != "draining" or self.held:
            return state
        result = tartci(self.cfg, self.sys, "pool", "undrain")
        if result.rc == 0:
            self.receipt.step("undrain", "pool on refused; undrained back to serving")
            return "undrained"
        self.receipt.step("undrain", f"failed (exit {result.rc}): {result.text[:200]}", ok=False)
        return self._pool_state()

    # ── recovery ────────────────────────────────────────────────────────
    def _safe_recover(self, reason: str, **kwargs) -> int:
        """Recovery that always ends with a finished receipt and a counted attempt.

        A second SIGTERM (or anything else) during recovery must not leave the
        receipt `running` with no last.json: that hides the host's state and
        does not count toward the halt.
        """
        try:
            return self._recover(reason, **kwargs)
        except BaseException as exc:  # noqa: BLE001
            on = False
            self.terminating = True
            try:
                self._repin_to_live()
                if self._running() == self.previous:
                    self._restore_previous_source_env()
                on = not self.held and self._pool_on()
            except BaseException:  # noqa: BLE001
                pass
            state = ("on" if on else (self.spawn_state or LANES_DOWN) if self.spawn_failure
                     else self._pool_state_quiet())
            if self.held:
                self.receipt.step("pool-restore", f"held by {self.pool_prior.get('set_by')}: "
                                  f"left {state} (no pool on)", ok=state == "off")
            return self._terminal("failed", pool_state=state, message=f"{reason}; RECOVERY INTERRUPTED "
                                  f"({type(exc).__name__}: {exc}); host is "
                                  f"{'on' if on else 'possibly OFF'} running "
                                  f"{str(self._running())[:12]}; run tartci fleet-macos "
                                  "self-update --verify`")

    def _pool_state_quiet(self) -> str:
        try:
            return self._pool_state()
        except BaseException:  # noqa: BLE001
            return "unknown"

    def _repin_to_live(self) -> None:
        """Make the approval pin match whichever launcher bundle is actually live."""
        if self.pin_path is None or self.snapshot is None:
            return
        running = self._running()
        if running == self.target and self.approval is not None:
            self._write_pin(self.approval.read_text())
        elif running == self.previous:
            self._write_pin((self.snapshot / "approved.sha256").read_text())

    def _restore_previous_source_env(self) -> None:
        """Make recovery helpers use the source recorded for the live rollback."""
        restore_fleet_source_env({
            name: fleet_source_env(self.previous_fleet_source).get(name)
            for name in FLEET_SOURCE_ENV
        })
        self.receipt.step("source-restore", "previous installed source selected for recovery")

    def _running(self) -> str | None:
        try:
            return installed_commit(self.cfg)[0]
        except Refused:
            return None

    def _stop_for_consent(self, probe: str) -> int:
        """Stop with the new launcher installed and the host OFF; never roll back
        (a person acknowledged this change, or the store volume was slow).

        Rolling back replaces TartCILauncher.app a second time, which can reset
        its Removable Volumes consent again; the new bundle stays in place and
        a person grants the consent, then turns the pool on.
        """
        self.receipt.step("failed", f"pool on failed after installing a new launcher: {probe[:500]}",
                          ok=False)
        self._repin_to_live()
        launcher_probe_alert(self.cfg, self.me, self.target, probe, self.sys.now())
        if probe_slow_volume(probe):
            next_step = ("The Tart store volume was slow (the probe's control write was slow "
                         "too); once writes to it are fast again, run `tartci pool on`.")
        else:
            next_step = ("Grant Removable Volumes to TartCI Launcher (System Settings > "
                         "Privacy & Security > Files and Folders), then run `tartci pool on`.")
        return self._terminal(
            "failed",
            f"launch helper volume probe failed after installing a new launcher for "
            f"{self.target[:12]}; STOPPED and NOT rolled back (a rollback replaces the launcher "
            f"again and can reset its consent). {next_step} Probe: {probe[:300]}",
            pool_state=self._pool_state_quiet())

    def _roll_back_lost_consent(self, probe: str) -> int:
        """An automatically acknowledged launcher failed its volume probe: no
        person is standing by to grant Removable Volumes, so put the previous
        generation (its byte-identical launcher, which keeps its grant) back,
        hold this target, and say what the owner does to take it by hand.
        """
        ack = self.receipt.value.get("launcher_ack") or {}
        ack["outcome"] = "probe_failed_rolled_back"
        self.receipt.value["launcher_consent_lost"] = True
        hold_launcher_auto_apply(self.cfg, self.sys, self.target, "probe_failed", probe,
                                 str(ack.get("key") or self.target))
        launcher_probe_alert(self.cfg, self.me, self.target, probe, self.sys.now(),
                             rolled_back=self.previous)
        return self._safe_recover(
            f"launcher consent lost: the automatically applied TartCI Launcher for "
            f"{self.target[:12]} failed its Removable Volumes probe; {REMOVABLE_VOLUMES_GRANT} "
            f"once it installs (tartci pool status prints the command that installs it); "
            f"auto-apply holds this target. Probe: {probe[:200]}")

    def _stop_tart_broken(self, reason: str) -> int:
        """Stop with the pool OFF: the Tart upgrade failed and its rollback did
        not bring the previous Tart back. No pool on, no TartCI rollback (it
        never touches Tart); counted toward the halt, with an incident."""
        self._repin_to_live()
        message = f"{reason}; host HELD OFF: {TART_RECOVERY}"
        rc = self._terminal("failed", message, pool_state=self._pool_state_quiet())
        # After the terminal record, whose time names this episode. Without
        # the hold, host_off's recovery (watchdog, next self-update) and the
        # next update would turn the pool on within minutes on a Tart that
        # may not run.
        tart_pin.hold(self.cfg.state_dir, self.sys.now(), message)
        return rc

    def _recover(self, reason: str, *, refused: bool = False, terminated: bool = False) -> int:
        self.receipt.step("refused" if refused else "failed", reason, ok=False)
        if self.tart_before and terminated:
            # launchd may SIGKILL soon: a brew rollback can outlive that.
            # Hold the host OFF quickly instead; the operator rolls back.
            return self._stop_tart_broken(f"{reason}; interrupted mid Tart upgrade, not rolled "
                                          "back (terminated)")
        if self.tart_before:
            # Interrupted mid Tart upgrade by an error: put the previous Tart
            # back before anything turns the pool on, or stay OFF.
            try:
                self._tart_roll_back()
            except TartBroken as exc:
                return self._stop_tart_broken(f"{reason}; {exc}")
        running = self._running()
        if terminated:
            # launchd will SIGKILL soon: no reinstall, no rollback. Get the
            # host serving and say exactly what it runs.
            self.terminating = True
            self._repin_to_live()
            state = self._ensure_on(allow_reinstall=False)
            return self._terminal("failed", f"{reason}; NOT rolled back (terminated); host is "
                                  f"{_state_words(state)} running {str(running)[:12]}; run "
                                  "tartci fleet-macos self-update --verify to check it",
                                  pool_state=state)
        # A source move reinstalls the same generation, so the generation alone
        # cannot say whether the moved profiles are live.
        source_moved = installed_fleet_source_record(self.cfg) != self.previous_fleet_source
        if running == self.previous and not source_moved:
            # Nothing new is installed (the installer rolls its own failure
            # back), so putting the host back is: pin, then pool on.
            failed_previous_source_env = fleet_source_env_snapshot()
            if self.pin_moved:
                self._write_pin((self.snapshot / "approved.sha256").read_text())
                self.receipt.step("pin-restore", "previous approval restored from the snapshot")
            self._restore_previous_source_env()
            state = self._ensure_on(restore_receipt=True,
                                    failed_previous_source_env=failed_previous_source_env)
            if not self._restored(state):
                return self._terminal("failed", f"{reason}; HOST LEFT {state.upper()}: pool on "
                                      f"failed (generation {self.previous[:12]} is installed)",
                                      pool_state=state)
            if refused:
                self.receipt.value["pool_state"] = state
                self.receipt.finish("refused", reason)
                return EXIT_REFUSED
            return self._terminal("failed", f"{reason}; host {_state_words(state)} on the "
                                  f"previous generation {self.previous[:12]}", pool_state=state)
        return self._rollback(reason)

    def _rollback(self, reason: str) -> int:
        cfg, sys_ = self.cfg, self.sys
        self.receipt.step("rollback", f"reinstalling {self.previous[:12]} from {self.snapshot}")
        # Validate the restored generation against only the lanes it serves;
        # target-only labels must not leak into rollback demand-spawn checks.
        self.stopped_lanes = []
        rollback_install_ok = False
        rollback_pin_ok = self.helper is None
        rollback_pool_on_ok = False
        try:
            if self.held:
                # Still off since the operator set it: no pool transition.
                state = self._pool_state()
                if state != "off":
                    raise Failed(f"held host's pool is {state}, not off, before the rollback")
            else:
                self._wait_idle()
                self._latch_stall()
                off = tartci(cfg, sys_, "pool", "off", *self.flag)
                self._record_stopped(off.out)
                if off.rc != 0:
                    raise Failed(f"pool off for rollback failed: {off.text}")
            self._reinstall_previous()
            # The pool-off output names the target generation. Validate the
            # restored generation against its own serving set instead.
            self.stopped_lanes = sorted(installed_lane_labels(cfg))
            self.receipt.value["stopped_lanes"] = list(self.stopped_lanes)
            rollback_install_ok = True
            rollback_pin_ok = True
            self.receipt.step("rollback-install", f"reinstalled {self.previous[:12]}")
            if self.held:
                verify_held(cfg, sys_, self.previous, self.receipt)
                self._hold_off()
                return self._terminal("rolled_back",
                                      _rollback_terminal_message(reason, self.previous)
                                      + "; pool left OFF as the operator set it",
                                      pool_state="off")
            if not self._pool_on(restore_receipt=True):
                if self.spawn_failure:
                    raise Failed("the rollback's pool on succeeded but its lanes did not come "
                                 f"back: {self.spawn_failure}")
                raise Failed("pool on after rollback failed")
            rollback_pool_on_ok = True
            verify(cfg, sys_, self.previous, self.receipt)
        except BaseException as exc:  # noqa: BLE001 - incl. a second SIGTERM
            # Whatever the rollback's own failure, capacity comes back: a
            # failed verification is never a reason to leave the host out.
            self._repin_to_live()
            if isinstance(exc, Terminated):
                self.terminating = True
            if self.spawn_failure and isinstance(exc, Failed) and rollback_install_ok:
                # The rollback's pool on ran and its demand spawns already
                # waited their full bound: another pool on would wait again.
                state = self.spawn_state or LANES_DOWN
            else:
                state = self._ensure_on(allow_reinstall=not isinstance(exc, Terminated),
                                        restore_receipt=True)
            rollback_verify_timeout = (
                isinstance(exc, Failed)
                and "verification of" in str(exc)
                and "heartbeat_missing" in str(exc)
            )
            if rollback_install_ok and rollback_pin_ok and rollback_pool_on_ok and rollback_verify_timeout:
                message = (f"{reason}; rollback installed and pool on; rollback verification "
                           f"timed out: {type(exc).__name__}: {exc}; host is "
                           f"{_state_words(state)} running {str(self._running())[:12]}")
            else:
                message = (f"{reason}; ROLLBACK FAILED: {type(exc).__name__}: {exc}; host is "
                           f"{_state_words(state)} running {str(self._running())[:12]}")
            return self._terminal("failed", message, pool_state=state)
        return self._terminal("rolled_back", _rollback_terminal_message(reason, self.previous))

    def _restored(self, state: str) -> bool:
        """Whether `state` is the service this host had before the update:
        serving, or for a held host, the operator's off."""
        return state in ("on", "undrained") or (self.held and state == "off")

    def _record_restored(self, state: str) -> None:
        """The receipt's record of which pool state the update put back."""
        self.receipt.value["pool_restored"] = {
            "prior": self.pool_prior.get("state"),
            "prior_participating": bool(self.pool_prior.get("participating")),
            "set_by": self.pool_prior.get("set_by"),
            "held": self.held, "restored": state, "ok": self._restored(state)}

    def _terminal(self, status: str, message: str, *, pool_state: str = "on") -> int:
        self.receipt.value["pool_state"] = pool_state
        self._record_restored(pool_state)
        # A held host left off is the operator's state, not an outage: no
        # host-off alert, and nothing (recover_left_off, the watchdog) turns
        # it on later on the strength of this record.
        self.receipt.value["host_off"] = pool_state not in ("on", "undrained", LANES_DOWN,
                                                            GUARD_DOWN) \
            and not (self.held and pool_state == "off")
        if self.stall and self.stall != "unknown" and self.receipt.value["host_off"]:
            # No supervisor runs with the pool off, so no guard either, and in
            # a stall launchd starts neither the watchdog nor self-update:
            # nothing will retry pool on by itself.
            message = (f"{message}; launchd timers are STALLED (since {self.stall}), so nothing "
                       "retries pool on by itself: run `tartci pool on` on the host")
        # A lane-start failure outside a confirmed launchd stall is a normal
        # update failure, not evidence for the stall-specific incident. The
        # host-off alert below still records that failure for intervention.
        confirmed_stall = self.stall and self.stall != "unknown"
        # A host left OFF outside a stall is covered by the host-off alert below.
        if self.spawn_failures or pool_state in (LANES_DOWN, GUARD_DOWN) \
                or (self.receipt.value["host_off"] and confirmed_stall):
            if self.spawn_failures:
                self.receipt.value["lanes_not_started"] = self.spawn_failures[-1]
            lane_spawn_alert(self.cfg, self.me, self.target, self.spawn_failures or [message],
                             rolled_back=status == "rolled_back", pool_state=pool_state,
                             now=self.sys.now(), during_stall=bool(confirmed_stall))
        self.receipt.step(status, message, ok=False)
        self.receipt.finish(status, message)
        if self.receipt.value["host_off"] or "ROLLBACK FAILED" in message or "HOST LEFT OFF" in message:
            automatic_pause(self.cfg.state_dir, message, self.sys.now())
            publish_fleet_refusal(self.cfg, self.target, message, self.sys.now())
        if self.receipt.value["host_off"]:
            # Do not wait for the watchdog's 15-minute threshold: a roll that
            # leaves a gate host OFF needs an issue immediately, with the
            # failure reason and the recovery command in its body.
            try:
                import host_off  # noqa: PLC0415 - owns the alert/issue format
                try:
                    host = self_host_id(self.cfg)
                except (Refused, OSError, ValueError):
                    host = os.uname().nodename.split(".")[0]
                host_off.alert(host_off.state_dir(self.cfg.home),
                               host_off.pool_state_file(self.cfg.home),
                               host=host, now=self.sys.now(),
                               immediate=True)
            except Exception as exc:  # noqa: BLE001 - preserve the terminal receipt
                print(f"self-update: host-off alert failed: {exc}", file=sys.stderr)
        print(f"self-update: {status.upper().replace('_', ' ')}: {message}", file=sys.stderr)
        return EXIT_FAILED


def _announce(cfg: Config, sys_: System, me: str, target: str,
              excluded: list[str] | None = None) -> None:
    marker = cfg.state_dir / "active.json"
    announced = sys_.now()
    _write_json(marker, {"host_id": me, "target": target, "ts": announced,
                         "pid": os.getpid(), "pid_start": sys_.process_start(os.getpid())})
    # Re-read peers AFTER announcing and after a settle long enough that a peer
    # announcing close behind is visible. Between two self-updating hosts the
    # EARLIER announcement proceeds; only markers within ANNOUNCE_TIE_SECONDS
    # of each other fall back to the lower host id. The id alone was not
    # enough: a lower-id host announcing minutes after a peer had re-checked
    # and moved on also proceeded, and both drained.
    sys_.sleep(ANNOUNCE_SETTLE_SECONDS)
    # A restore-snapshot that started after this run's first check owns the
    # shared checkout and the generation: step aside before any change.
    if live_restore_marker(cfg, sys_) is not None:
        marker.unlink(missing_ok=True)
        raise Refused("a --restore-snapshot is running on this host; retry after it finishes")
    for peer, ssh_target in published_peers(cfg, sys_).items():
        if peer == me:
            continue
        info = read_peer(cfg, sys_, peer, ssh_target)
        if not info["busy"]:
            continue
        # Only a peer this run's survey excluded, and only while it is still
        # unreadable: one that answers now goes through the protocol below.
        if peer in (excluded or ()) and not info["readable"]:
            continue
        theirs = info["active_age"]
        if theirs is None:
            marker.unlink(missing_ok=True)
            # Unreadable from here now: step aside, as at the survey.
            raise Deferred(f"peer changed after announcing: {info['evidence']}",
                           aside=not info["readable"] or info["clock"] is None)
        mine = max(0.0, sys_.now() - announced)
        if theirs > mine + ANNOUNCE_TIE_SECONDS or (
                abs(theirs - mine) <= ANNOUNCE_TIE_SECONDS and peer < me):
            marker.unlink(missing_ok=True)
            raise Deferred(f"peer announced first (or won the tie): {info['evidence']}")


def _verify_once(cfg: Config, sys_: System, target: str) -> tuple[list[str], bool, list[str]]:
    """(problems, settling). settling: every problem is a lane that has not yet
    written its first heartbeat, which a freshly loaded supervisor needs a few
    seconds to do."""
    problems = []
    settling = False
    heartbeat_labels: list[str] = []
    status = installed_tartci(cfg, sys_, "pool", "status", "--json")
    try:
        value = json.loads(status.out)
    except json.JSONDecodeError:
        value = {}
        problems.append(f"pool status unreadable: {status.text[:200]}")
    if value:
        fleet = value.get("fleet") or {}
        if value.get("state") != "on" or value.get("participating") is not True:
            problems.append(f"pool is {value.get('state')} after pool on")
        if fleet.get("managed") and fleet.get("fleet_ready") is not True:
            found = [p for p in fleet.get("problems") or []
                     if not (isinstance(p, dict) and p.get("code") in HOST_CONDITION_CODES)]
            if found or not fleet.get("problems"):
                problems.append(f"fleet not ready: {found}")
            heartbeat_labels = [str(p.get("label")) for p in found
                                if isinstance(p, dict)
                                and p.get("code") == "heartbeat_missing"
                                and p.get("label")]
            settling = bool(found) and all(
                isinstance(p, dict) and p.get("code") in SETTLING_PROBLEM_CODES
                for p in found)
        if (fleet.get("serving") or {}).get("blocked") is True:
            problems.append("serving BLOCKED")
    try:
        running, source = installed_commit(cfg)
        if running != target:
            problems.append(f"{source} runs {running[:12]}, not {target[:12]}")
    except Refused as exc:
        problems.append(str(exc))
    guard = installed_tartci(cfg, sys_, "launchd", "guard", "--command",
                             "launchctl kickstart -k gui/1/com.danielraffel.tartci."
                             "tart-runner-macos-fleet.verify.lane")
    allow = installed_tartci(cfg, sys_, "launchd", "guard", "--command", "launchctl list")
    if guard.rc != 2 or allow.rc != 0:
        problems.append(f"installed tartci launchd guard missing or wrong "
                        f"(block={guard.rc}, allow={allow.rc})")
    return problems, settling and len(problems) == 1, heartbeat_labels


def _heartbeat_failure_diagnostics(sys_: System, labels: list[str]) -> list[str]:
    """Include a failed lane's final log line when launchd reports a crash."""
    details: list[str] = []
    domain = f"gui/{os.getuid()}"
    for label in labels:
        try:
            result = sys_.run(["launchctl", "print", f"{domain}/{label}"], timeout=10)
        except Exception:
            continue
        if result.rc != 0:
            continue
        exit_match = re.search(r"^\s*last exit (?:code|status)\s*=\s*(-?\d+)\s*$",
                               result.out, re.MULTILINE)
        if not exit_match or int(exit_match.group(1)) == 0:
            continue
        path_match = re.search(r"^\s*(?:stderr|stdout) path\s*=\s*(\S+)\s*$",
                               result.out, re.MULTILINE)
        if not path_match:
            continue
        try:
            lines = Path(path_match.group(1)).read_text(errors="replace").splitlines()
        except OSError:
            continue
        if lines:
            details.append(f"lane {label} last exit {exit_match.group(1)}; "
                           f"last log line: {lines[-1]}")
    return details


def _rollback_terminal_message(reason: str, previous: str) -> str:
    if "verification of" in reason and "heartbeat_missing" in reason:
        return (f"rollback installed; verification timed out; rolled back to "
                f"{previous[:12]} and verified")
    return f"{reason}; rolled back to {previous[:12]} and verified"


SCAN_ARGS_TIMEOUT_SECONDS = 60
# What System.run returns when it could not run the command to the end: no
# interpreter (OSError) or the timeout. Neither says the arguments are bad.
SCAN_ARGS_NOT_RUN = frozenset({127, EXIT_TIMED_OUT})


@dataclasses.dataclass
class ScanArgs:
    """scan_arg_problems' reading.

    refused: lanes whose scan refuses its arguments (exit 2, or a crash with a
    traceback), deterministic, so the generation is rolled back. unchecked:
    commands that did not run to an answer twice (spawn failure, 127, or the
    timeout); recorded as a failed receipt step, never a rollback by itself.
    """
    refused: list[str]
    note: str
    unchecked: list[str] = dataclasses.field(default_factory=list)


def _run_twice(sys_: System, argv: list[str], **kwargs: Any) -> Result:
    """Run `argv`, and once more when it did not run to an answer."""
    result = sys_.run(argv, **kwargs)
    if result.rc in SCAN_ARGS_NOT_RUN:
        result = sys_.run(argv, **kwargs)
    return result


def _refuses(result: Result) -> bool:
    """queue_scan.py --check-args exits 2 on a refusal; a crash in parsing is
    a Python traceback (exit 1). Anything else is not an answer."""
    return result.rc == 2 or (result.rc == 1 and "Traceback (most recent call last)" in
                              (result.err or "") + (result.out or ""))


def scan_arg_problems(cfg: Config, sys_: System) -> ScanArgs:
    """Whether every lane's queue scan accepts its own arguments.

    Each lane's scan command, as runner.sh builds it from the lane's rendered
    environment, is run through the installed generation's
    `queue_scan.py --check-args` under exactly that environment (`env -i`):
    argument parsing only, no lock, file or network. A refusal there is
    deterministic, so the lane would be scan-blind on every poll; m3's
    vellum-gate lanes were, for hours on 2026-11-28 (4046 > 4000 calls/hour),
    while pool status and this verify reported the host ready.

    A generation whose queue_scan.py has no --check-args (a rollback to one
    older than the flag) or a receipt without a support root is not checked:
    that is said, and is not a failure. Neither is a command that could not
    be run to an answer (ScanArgs.unchecked).
    """
    import plistlib  # noqa: PLC0415
    import queue_scan  # noqa: PLC0415 - sibling module; mirrors runner.sh's scan arguments
    receipt = _read_json(cfg.install_receipt) or {}
    support = receipt.get("support") if isinstance(receipt.get("support"), dict) else {}
    root = support.get("root")
    if not isinstance(root, str) or not root:
        return ScanArgs([], "not checked: the install receipt names no support root")
    scanner = Path(root) / "scripts" / "queue_scan.py"
    try:
        supported = '"--check-args"' in scanner.read_text(errors="replace")
    except OSError as exc:
        return ScanArgs([f"{scanner} is unreadable: {exc}"], "")
    if not supported:
        return ScanArgs([], f"not checked: {scanner} has no --check-args")
    python = installed_lane_python(cfg.home) or "python3"
    rendered = cfg.state_dir / "verify-scan-render"
    shutil.rmtree(rendered, ignore_errors=True)
    result = _run_twice(sys_, [python, "scripts/macos_fleet_lanes.py", "render",
                               str(cfg.installed_profile), "--output", str(rendered)], cwd=root,
                        env={"TARTCI_RENDER_PYTHON": python} if python.startswith("/") else None,
                        timeout=SCAN_ARGS_TIMEOUT_SECONDS)
    if result.rc in SCAN_ARGS_NOT_RUN:
        return ScanArgs([], "", [f"the profile render did not run (exit {result.rc}): "
                                 f"{result.text.strip()[-300:]}"])
    if result.rc != 0:
        return ScanArgs([f"the installed profile does not render: {result.text.strip()[-300:]}"], "")
    plists = sorted(rendered.glob("*.plist"))
    if not plists:
        return ScanArgs(["the installed profile rendered no lane"], "")
    problems: list[str] = []
    unchecked: list[str] = []
    checked = 0
    for plist in plists:
        try:
            env = plistlib.loads(plist.read_bytes()).get("EnvironmentVariables") or {}
        except (OSError, plistlib.InvalidFileException, ValueError) as exc:
            problems.append(f"{plist.name} is unreadable: {exc}")
            continue
        env = {str(key): str(value) for key, value in env.items()}
        lane = env.get("TARTCI_QUEUE_LANE_ID") or plist.stem
        seen: set[tuple[str, ...]] = set()
        for argv in queue_scan.lane_scan_argvs(env):
            if tuple(argv) in seen:
                continue
            seen.add(tuple(argv))
            check = _run_twice(sys_, ["/usr/bin/env", "-i",
                                      *(f"{k}={v}" for k, v in sorted(env.items())),
                                      env.get("TARTCI_PYTHON") or python, "scripts/queue_scan.py",
                                      "--check-args", *argv],
                               cwd=root, timeout=SCAN_ARGS_TIMEOUT_SECONDS)
            if check.rc == 0:
                checked += 1
            elif _refuses(check):
                problems.append(f"lane {lane}: its queue scan refuses its arguments "
                                f"(exit {check.rc}): {check.text.strip()[-300:]}")
                break
            else:
                unchecked.append(f"lane {lane}: the argument check did not run to an answer "
                                 f"(exit {check.rc}): {check.text.strip()[-200:]}")
                break
    return ScanArgs(problems, f"{checked} queue-scan commands across {len(plists)} lanes parse",
                    unchecked)


def verify_held(cfg: Config, sys_: System, target: str, receipt: Receipt) -> None:
    """verify() for a host held OFF: what needs no running lane. The pool is
    still off, `target` is what the host executes, and the guard is present.
    Lane readiness is proven by the operator's own `pool on`."""
    problems = []
    status = installed_tartci(cfg, sys_, "pool", "status", "--json")
    try:
        state = str(json.loads(status.out).get("state") or "unknown")
    except (json.JSONDecodeError, AttributeError):
        state = "unknown"
    if state != "off":
        problems.append(f"pool is {state}, not off, after a held update")
    try:
        running, source = installed_commit(cfg)
        if running != target:
            problems.append(f"{source} runs {running[:12]}, not {target[:12]}")
    except Refused as exc:
        problems.append(str(exc))
    guard = installed_tartci(cfg, sys_, "launchd", "guard", "--command",
                             "launchctl kickstart -k gui/1/com.danielraffel.tartci."
                             "tart-runner-macos-fleet.verify.lane")
    allow = installed_tartci(cfg, sys_, "launchd", "guard", "--command", "launchctl list")
    if guard.rc != 2 or allow.rc != 0:
        problems.append(f"installed tartci launchd guard missing or wrong "
                        f"(block={guard.rc}, allow={allow.rc})")
    if problems:
        raise Failed(f"verification of {target[:12]}: " + "; ".join(problems))
    receipt.step("verify", f"pool held off, executing {target[:12]}, guard present "
                 "(lanes not started: the operator's pool on proves them)")


def lane_start_problems(cfg: Config, sys_: System, since: float) -> tuple[list[str], str]:
    """(problems, note): each installed lane must write a start-up event to its
    own events.jsonl at or after `since`, within LANE_START_WAIT_SECONDS.

    A lane that crash-looped (m3 vellum-gate-pr, 2026-11-29: about 1,800 exits
    in 8 h; 2026-09-13: 3,684 launches) passed every other check here. Only
    that the loop is alive is proved, not that a job ran. A generation whose
    runner.sh does not write the event, or a receipt without a support root,
    is not checked: said in the note, not a failure.
    """
    import lane_crash_loop  # noqa: PLC0415 - sibling module
    receipt = _read_json(cfg.install_receipt) or {}
    support = receipt.get("support") if isinstance(receipt.get("support"), dict) else {}
    root = support.get("root")
    if not isinstance(root, str) or not root:
        return [], "start-up not checked: the install receipt names no support root"
    runner = Path(root) / "providers" / "tart-macos" / "runner.sh"
    try:
        writes = "supervisor_start" in runner.read_text(errors="replace")
    except OSError:
        writes = False
    if not writes:
        return [], f"start-up not checked: {runner} writes no supervisor_start event"
    import plistlib  # noqa: PLC0415
    python = installed_lane_python(cfg.home) or "python3"
    rendered = cfg.state_dir / "verify-start-render"
    shutil.rmtree(rendered, ignore_errors=True)
    result = _run_twice(sys_, [python, "scripts/macos_fleet_lanes.py", "render",
                               str(cfg.installed_profile), "--output", str(rendered)], cwd=root,
                        env={"TARTCI_RENDER_PYTHON": python} if python.startswith("/") else None,
                        timeout=SCAN_ARGS_TIMEOUT_SECONDS)
    if result.rc != 0:
        # scan-args reports an unrenderable profile; this is not a second verdict.
        return [], f"start-up not checked: the profile render exited {result.rc}"
    logs: dict[str, str] = {}
    for plist in sorted(rendered.glob("*.plist")):
        try:
            env = plistlib.loads(plist.read_bytes()).get("EnvironmentVariables") or {}
        except (OSError, plistlib.InvalidFileException, ValueError):
            continue
        if env.get("TARTCI_EVENT_LOG"):
            logs[str(env.get("TARTCI_QUEUE_LANE_ID") or plist.stem)] = str(env["TARTCI_EVENT_LOG"])
    deadline = sys_.now() + LANE_START_WAIT_SECONDS
    while True:
        waiting = {lane: log for lane, log in logs.items()
                   if not lane_crash_loop.startup_seen(log, since)}
        if not waiting or sys_.now() >= deadline:
            break
        sys_.sleep(LANE_START_POLL_SECONDS)
    problems = [f"lane {lane} wrote no start-up event to {log} after the install "
                f"(waited {LANE_START_WAIT_SECONDS} s); it may be crash-looping"
                for lane, log in sorted(waiting.items())]
    return problems, f"{len(logs) - len(waiting)} of {len(logs)} lanes logged a start-up event"


def verify(cfg: Config, sys_: System, target: str, receipt: Receipt,
           lane_start_since: float | None = None) -> None:
    """Pool on, fleet ready, executing `target`, guard present, and every
    lane's queue scan accepts its arguments.

    Verification runs seconds after `pool on`, before a just-loaded supervisor
    has written its first heartbeat. A result whose only problem is that is
    re-read until VERIFY_SETTLE_SECONDS elapse; anything else fails at once.
    """
    deadline = sys_.now() + VERIFY_SETTLE_SECONDS
    while True:
        problems, settling, heartbeat_labels = _verify_once(cfg, sys_, target)
        if not problems:
            break
        if not settling or sys_.now() >= deadline:
            problems.extend(_heartbeat_failure_diagnostics(sys_, heartbeat_labels))
            raise Failed(f"verification of {target[:12]}: " + "; ".join(problems))
        sys_.sleep(VERIFY_SETTLE_POLL_SECONDS)
    scan = scan_arg_problems(cfg, sys_)
    if scan.refused:
        receipt.step("scan-args", "; ".join(scan.refused)[:1500], ok=False)
        raise Failed(f"verification of {target[:12]}: queue scans refused: "
                     + "; ".join(scan.refused))
    if scan.unchecked:
        # Not evidence against the generation: said, and verify goes on.
        receipt.step("scan-args", "; ".join(scan.unchecked)[:1500]
                     + (f"; {scan.note}" if scan.note else ""), ok=False)
    else:
        receipt.step("scan-args", scan.note)
    if lane_start_since is not None:
        started, note = lane_start_problems(cfg, sys_, lane_start_since)
        if started:
            receipt.step("lane-start", "; ".join(started)[:1500], ok=False)
            raise Failed(f"verification of {target[:12]}: " + "; ".join(started))
        receipt.step("lane-start", note)
    receipt.step("verify", f"pool on and ready, executing {target[:12]}, guard present")


def tart_status_line(state_dir: Path) -> str | None:
    """Tart differing from its pin, from tool-freshness's cached measurement."""
    tools = (_read_json(state_dir.parent / "tool-freshness" / "state.json") or {}).get("tools") or {}
    row = tools.get("tart") if isinstance(tools, dict) else None
    if not isinstance(row, dict) or row.get("state") != "behind":
        return None
    return (f"self-update: Tart {row.get('installed')} is behind its pin {row.get('latest_tag')} "
            "(fleet/tart.toml); with [tart] upgrade = true a drained self-update moves it"
            + (" (STALE)" if row.get("stale") else ""))


def running_line(state_dir: Path, sys_: System | None = None) -> str | None:
    """The self-update running on this host now, with its latest step.

    m1, 2026-10-22: an apply sat 20 min waiting for its VMs to drain, and
    neither --status nor pool status said one was running; it was found
    only by searching the process list.
    """
    sys_ = sys_ or System()
    for path, value in reversed(_attempts(state_dir)):
        if value.get("mode") != "apply" or value.get("status") != "running":
            continue
        steps = value.get("steps") or []
        last = steps[-1] if steps and isinstance(steps[-1], dict) else {}
        where = (f"; last step {last.get('step')} at {last.get('at')}"
                 + (f": {str(last.get('detail'))[:160]}" if last.get("detail") else "")
                 if last else "")
        if _alive(sys_, value.get("pid"), value.get("pid_start")):
            return (f"self-update: IN PROGRESS to {str(value.get('target'))[:12]} since "
                    f"{value.get('started_at')} (pid {value.get('pid')}){where}")
        return (f"self-update: INTERRUPTED to {str(value.get('target'))[:12]} (started "
                f"{value.get('started_at')}, pid {value.get('pid')} gone){where}; the next "
                f"attempt recovers it (receipt {path.name})")
    return None


def status_lines(state_dir: Path, sys_: System | None = None) -> list[str]:
    """For pool status / doctor / watchdog: skew, a running update, and the
    last attempt."""
    skew = _read_json(state_dir / "skew.json")
    aged = skew_stale_note(skew)
    lines = [render_skew(skew) + (f" {aged}" if aged else "")]
    running = running_line(state_dir, sys_)
    if running:
        lines.append(running)
    tart = tart_status_line(state_dir)
    if tart:
        lines.append(tart)
    scheduled = scheduled_pause(state_dir, sys_.now() if sys_ else None)
    if scheduled:
        lines.append(scheduled)
    halted = halt_reason(state_dir)
    if halted:
        try:
            import lead_relay
            host = os.environ.get("TARTCI_HOST_ID") or os.uname().nodename.split(".")[0]
            lead_relay.page(state_dir / "self-update-halt-lead-relay.json", host,
                            "self_update_halt", halted)
        except Exception:
            pass
    consent_lost = launcher_auto_apply_line(state_dir)
    if consent_lost:
        lines.append(consent_lost)
    last = _read_json(state_dir / "last.json")
    if last and last.get("status") in ("failed", "rolled_back"):
        word = "FAILED" if last["status"] == "failed" else "ROLLED BACK"
        lines.append(f"self-update: LAST ATTEMPT {word} at {last.get('at')} for "
                     f"{str(last.get('target'))[:12]}: {last.get('error')}")
    if last and last.get("host_off"):
        lines.append(f"self-update: THIS HOST WAS LEFT {str(last.get('pool_state') or 'off').upper()} "
                     "(pool on failed after a failed update); check tartci pool status, "
                     "then tartci pool on")
    progress = progress_line(state_dir)
    if progress:
        lines.append(progress)
    waiting = waiting_line(state_dir)
    if waiting:
        lines.append(waiting)
    signing = signing_blocked(state_dir)
    if signing:
        lines.append(signing)
    halted = halt_reason(state_dir)
    if halted:
        lines.append(halted)
    deferred = deferred_alarm_line(state_dir, sys_.now() if sys_ else None)
    if deferred:
        recurring = recurring_refusal_line(state_dir)
        lines.append(deferred)
        try:
            import lead_relay
            host = os.environ.get("TARTCI_HOST_ID") or os.uname().nodename.split(".")[0]
            lead_relay.page(state_dir / "self-update-deferred-lead-relay.json", host,
                            "self_update_deferred",
                            f"{deferred}" + (f"; {recurring}" if recurring else ""))
        except Exception:
            pass
    recurring = recurring_refusal_line(state_dir)
    if recurring:
        lines.append(recurring)
    return lines


# Recurring refusal: the same refusal this many times among the last
# RECURRING_WINDOW apply attempts. Interleaved designed waits (a heavy gate
# queue, which QUEUE_HEAVY_MAX_DEFER_SECONDS bounds, and yielding the turn to
# a host that waited longer) are skipped, not counted: on m5studio 2026-12-13
# "pool off refused ... unrecognised heartbeat phase 'pool-off'" recurred 7
# times between heavy-queue step-asides, so no run of identical refusals ever
# formed and nothing named the cause.
RECURRING_WINDOW = 10
RECURRING_MIN = 3
_DESIGNED_WAITS = ("gate queue is heavy", "yielding the update turn")
# Deferred this long behind main pages the lead once a day while it lasts.
DEFERRED_ALARM_HOURS = 24.0


def _refusal_key(error: str) -> str:
    """A refusal's identity: its first line with numbers, times and SHAs folded."""
    first = error.strip().splitlines()[0] if error.strip() else ""
    first = re.sub(r"\b[0-9a-f]{12,40}\b", "<sha>", first)
    first = re.sub(r"\d+(\.\d+)?", "N", first)
    return first[:160]


def recurring_refusal(state_dir: Path) -> dict | None:
    """The refusal that keeps recurring across recent attempts, or None.

    {"count", "window", "reason", "last"}: the most frequent refusal among the
    last RECURRING_WINDOW apply attempts that were not a designed wait, when it
    recurs at least RECURRING_MIN times. A successful update ends the window.
    """
    recent: list[dict] = []
    for _, value in reversed(_attempts(state_dir)):
        if value.get("mode") != "apply":
            continue
        status = value.get("status")
        if status in ("updated", "current", "ok", "success", "succeeded"):
            break
        error = str(value.get("error") or "")
        if status not in ("refused", "failed", "rolled_back") or not error:
            continue
        if any(wait in error for wait in _DESIGNED_WAITS):
            continue
        recent.append(value)
        if len(recent) >= RECURRING_WINDOW:
            break
    counts: dict[str, list[dict]] = {}
    for value in recent:
        counts.setdefault(_refusal_key(str(value.get("error"))), []).append(value)
    if not counts:
        return None
    key, rows = max(counts.items(), key=lambda item: len(item[1]))
    if len(rows) < RECURRING_MIN:
        return None
    return {"count": len(rows), "window": len(recent), "reason": key,
            "last": str(rows[0].get("error"))[:400]}


def recurring_refusal_line(state_dir: Path) -> str | None:
    found = recurring_refusal(state_dir)
    if not found:
        return None
    return (f"self-update: RECURRING REFUSAL {found['count']} of the last {found['window']} "
            f"attempts (designed waits not counted); fix this cause: {found['last'][:240]}")


def deferred_hours(skew: dict | None, now: float | None = None) -> float | None:
    """Hours a soaked main commit has waited for this host (None if unmeasured)."""
    if not isinstance(skew, dict):
        return None
    now = time.time() if now is None else now
    behind = behind_main_seconds(skew, int(skew.get("soak_seconds") or 0), now)
    return None if behind is None else round(behind / 3600, 1)


def deferred_alarm_line(state_dir: Path, now: float | None = None) -> str | None:
    hours = deferred_hours(_read_json(state_dir / "skew.json"), now)
    if hours is None or hours <= DEFERRED_ALARM_HOURS:
        return None
    return (f"self-update: DEFERRED {hours:.1f} h behind main, past the "
            f"{DEFERRED_ALARM_HOURS:g} h alarm")



# A host whose self-update is halted, paused or behind main for this long pages
# the lead, then once a day while it lasts (lead_relay's own daily fuse). m5
# sat halted 169.9 h and m5s paused 159.4 h in December 2026 with only
# hundreds of refusals in the log.
STUCK_ALARM_SECONDS = 6 * 3600
STUCK_KINDS = ("halted", "paused", "behind")
# A saved skew older than this was not measured by the run that is asking.
STUCK_SKEW_MAX_AGE_SECONDS = 3 * SKEW_REFRESH_S
STUCK_COMMANDS = {
    "halted": "tartci fleet-macos self-update --clear-halt",
    "paused": "tartci fleet-macos self-update --resume",
    "behind": "tartci fleet-macos self-update --plan",
}
RELAY_UNSET = ("self-update: STUCK ALARM NOT DELIVERED: TARTCI_LEAD_RELAY_COMMAND is not set "
               "in this environment, so nobody was paged")


def _stuck_state(state_dir: Path, kind: str) -> Path:
    return state_dir / f"self-update-stuck-{kind}-lead-relay.json"


def _trusted_skew(cfg: Config, skew: dict, now: float) -> dict:
    """The saved skew when it is recent and was measured against the commit
    this host runs now, else {}. An old behind reading must not page a host
    that has since caught up, or whose post-apply skew write failed."""
    measured = _ts(skew.get("measured_at"))
    if not measured or not 0 <= now - measured <= STUCK_SKEW_MAX_AGE_SECONDS:
        return {}
    try:
        running = installed_commit(cfg)[0]
    except Exception:  # noqa: BLE001 - without proof of provenance, do not page
        return {}
    return skew if skew.get("installed") and skew["installed"] == running else {}


def stuck_condition(cfg: Config, now: float) -> tuple[str, float, str] | None:
    """(kind, since epoch, reason) for what holds this host's self-update, or None.

    One condition at a time, the most direct cause first: a halt, then a
    pause, then plain lag behind main (the last refusal is its reason).
    """
    state_dir = cfg.state_dir
    halted = halt_reason(state_dir)
    if halted:
        cleared = _ts((_read_json(state_dir / "halt-cleared.json") or {}).get("at"))
        failed = [_ts(v.get("started_at")) for _, v in _attempts(state_dir)
                  if v.get("mode") == "apply" and v.get("status") in TERMINAL_STATUSES
                  and v.get("status") != "succeeded" and _ts(v.get("started_at")) >= cleared]
        return "halted", max(failed) if failed else now, halted
    value = _pause_value(state_dir)
    if value is not None and now < _pause_expiry(value):
        since = _ts(value.get("paused_at") or value.get("at")) or now
        return "paused", since, f"paused by operator: {value['reason']}"[:400]
    skew = _trusted_skew(cfg, _read_json(state_dir / "skew.json") or {}, now)
    behind = behind_main_seconds(skew, cfg.soak_seconds, now)
    if behind is None:
        behind = behind_main_seconds(
            _trusted_skew(cfg, _read_json(state_dir / BEHIND_SKEW_NAME) or {}, now),
            cfg.soak_seconds, now)
    if behind is not None and behind > 0:
        refusals = [v for _, v in _attempts(state_dir)
                    if v.get("mode") == "apply" and v.get("status") != "succeeded"]
        why = (str(refusals[-1].get("error") or refusals[-1].get("status") or "no attempt recorded")
               if refusals else "no attempt recorded")
        return "behind", now - behind, f"behind main; last attempt: {why}"[:400]
    return None


def stuck_alarm(cfg: Config, now: float, *, send=None) -> dict:
    """Page the lead once a host has been stuck STUCK_ALARM_SECONDS, then daily.

    Returns {"kind", "hours", "page"} for the open alarm, or {} when nothing is
    stuck. A cleared condition tells the lead it cleared. Best effort: never
    raises, and says so on stdout when no relay is configured.
    """
    try:
        import lead_relay
        host = self_host_id(cfg)
        found = stuck_condition(cfg, now)
        active = found[0] if found and now - found[1] >= STUCK_ALARM_SECONDS else None
        for kind in STUCK_KINDS:
            if kind != active:
                lead_relay.clear(_stuck_state(cfg.state_dir, kind), host,
                                 f"self_update_stuck_{kind}",
                                 f"{host}: self-update is no longer {kind}.", send=send)
        if active is None:
            return {}
        kind, since, reason = found
        hours = (now - since) / 3600
        text = (f"{host}: self-update {kind.upper()} for {hours:.1f} h (since {_iso(since)}). "
                f"Reason: {reason}. Run on {host}: {STUCK_COMMANDS[kind]}")
        page = lead_relay.page(_stuck_state(cfg.state_dir, kind), host,
                               f"self_update_stuck_{kind}", text, now=now, send=send)
        if page.get("skipped") == "disabled":
            print(RELAY_UNSET, flush=True)
        return {"kind": kind, "hours": round(hours, 1), "page": page, "text": text}
    except Exception as exc:  # noqa: BLE001 - an alarm never fails the update
        print(f"self-update: stuck alarm failed: {type(exc).__name__}: {exc}", flush=True)
        return {}


def signing_blocked(state_dir: Path) -> str | None:
    """The run of most recent attempts refused at signing, as one line.

    m5studio refused 17 times in a row at the signing probe, about 9 h, and
    no status surface said so. Any other outcome ends the run.
    """
    run = []
    for _, value in reversed(_attempts(state_dir)):
        if value.get("mode") != "apply":
            continue
        error = str(value.get("error") or "")
        at_signing = "SIGNING KEYCHAIN LOCKED" in error or "cannot sign unattended" in error
        if value.get("status") == "refused" and at_signing:
            run.append(value)
            continue
        break
    if not run:
        return None
    return (f"self-update: SIGNING KEYCHAIN LOCKED: {len(run)} refusal(s) in a row since "
            f"{run[-1].get('started_at')}; run `pulp ship doctor` on this host "
            f"(last: {str(run[0].get('error'))[:160]})")


# The steps of an update after its preflight, in order, as Receipt.step names
# them. A sealed-launcher host adds pin and install-dry-run before install.
UPDATE_PHASES = ("snapshot", "drain", "wait-idle", "off", "install", "relay", "pool-on",
                 "verify", "support-agents")


def progress(state_dir: Path, now: float | None = None) -> dict | None:
    """The update running on this host now, or None.

    {"target", "stale", "started", "minutes", "step", "step_minutes",
    "detail", "next"}. stale means active.json names a process that is gone.
    """
    active = _read_json(state_dir / "active.json")
    if not isinstance(active, dict):
        return None
    now = time.time() if now is None else now
    value: dict[str, Any] = {"target": str(active.get("target") or ""), "stale": False,
                             "started": None, "minutes": 0, "step": None,
                             "step_minutes": 0, "detail": "", "next": []}
    pid = active.get("pid")
    if isinstance(pid, int):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            value["stale"] = True
            value["pid"] = pid
            return value
        except PermissionError:
            pass
    running = next((attempt for _, attempt in reversed(_attempts(state_dir))
                    if attempt.get("mode") == "apply" and attempt.get("status") == "running"),
                   None)
    steps = (running or {}).get("steps") or []
    if not steps:
        return value
    name = str(steps[-1].get("step"))
    since = steps[-1].get("at")
    for step in reversed(steps):  # a repeated step (wait-idle) counts from its first
        if step.get("step") != name:
            break
        since = step.get("at")
    value.update(
        started=(running or {}).get("started_at"),
        minutes=int(max(0.0, now - _ts((running or {}).get("started_at"))) // 60),
        step=name, step_minutes=int(max(0.0, now - _ts(since)) // 60),
        detail=str(steps[-1].get("detail") or ""),
        next=[phase for phase in UPDATE_PHASES[UPDATE_PHASES.index(name) + 1:]
              if phase in ("off", "install", "pool-on", "verify")]
        if name in UPDATE_PHASES else [])
    return value


def progress_line(state_dir: Path, now: float | None = None) -> str | None:
    """progress() as one status line. A drained host with 0 supervisors reads
    as broken; this says which step it is in and what that step waits on.
    """
    value = progress(state_dir, now)
    if value is None:
        return None
    target = value["target"][:12]
    if value["stale"]:
        return (f"self-update: STALE active.json: the update to {target} (pid {value['pid']}) "
                "is not running; the next run recovers it")
    if value["step"] is None:
        return f"self-update: IN PROGRESS to {target}: starting"
    return (f"self-update: IN PROGRESS to {target} (started {value['started']}, "
            f"{value['minutes']} min): {value['step']} for {value['step_minutes']} min"
            + (f": {value['detail'][:200]}" if value["detail"] else "")
            + (f"; then {', '.join(value['next'])}" if value["next"] else ""))


def waiting_line(state_dir: Path, now: float | None = None) -> str | None:
    """This host's place in the update queue, when it has one."""
    ticket = _read_json(state_dir / "waiting.json")
    if not isinstance(ticket, dict):
        aside = _read_json(state_dir / STEPPED_ASIDE_NAME)
        if isinstance(aside, dict) and isinstance(aside.get("since"), (int, float)):
            seen = (f" (as of {_iso(float(aside['ts']))})"
                    if isinstance(aside.get("ts"), (int, float)) else "")
            # The run that crossed the starvation bound records it on the kept
            # place too (defer with aside), so a starved host stays loud.
            word = "STARVED, " if aside.get("starved_evented") else ""
            return (f"self-update: {word}stepped aside, holding no update turn (queued since "
                    f"{_iso(float(aside['since']))}){seen}: {aside.get('reason')}")
    if not isinstance(ticket, dict) or not isinstance(ticket.get("since"), (int, float)):
        return None
    now = time.time() if now is None else now
    waited = max(0.0, now - float(ticket["since"]))
    # The run that crossed the bound records it, so a reader whose clock is
    # behind the run's still says STARVED.
    has_demand = bool(gate_demand_at(_gate_queue_path_in(state_dir),
                                      str(ticket.get("host_id") or ""), now)[0])
    bound = STARVED_AFTER_SECONDS if has_demand else STARVED_FALLBACK_SECONDS
    starved = waited >= bound or bool(ticket.get("starved_evented"))
    word = "STARVED" if starved else "deferred"
    return (f"self-update: {word}, {waited / 3600:.1f} h in the update queue (since "
            f"{_iso(float(ticket['since']))}): {ticket.get('reason')}")


def failed_update_left_off(cfg: Config) -> bool:
    """last.json says a failed update left this host off, it is still off, and
    no Tart hold keeps it off on purpose. An operator's off is never this."""
    import host_off  # noqa: PLC0415 - sibling module; owns the hold and mtime rules
    last = _read_json(cfg.state_dir / "last.json") or {}
    if not (last.get("status") == "failed" and last.get("host_off") is True
            and _pool_admission_closed(cfg.home) and host_off.held(cfg.state_dir) is None):
        return False
    # A manual pool on never clears last.json's host_off, so an operator's
    # later pool off would still read as the failed update's. host_off.status
    # owns that rule: a pool-state file written after the episode is a person's.
    return bool(host_off.status(cfg.state_dir, host_off.pool_state_file(cfg.home)).get("unexpected"))


def pool_was_on_before_failed_update(cfg: Config) -> tuple[bool, str]:
    """Whether the failed update's receipt says the pool was on, and not held,
    before it ran: only then may a recovery turn it on again."""
    last = _read_json(cfg.state_dir / "last.json") or {}
    if not failed_update_left_off(cfg):
        return False, "last.json does not say a failed update left this host off"
    attempt = _read_json(Path(str(last.get("receipt") or ""))) if last.get("receipt") else None
    prior = (attempt or {}).get("pool_prior")
    if not isinstance(prior, dict):
        return False, "the failed update's receipt records no prior pool state"
    # Proof, not absence of disproof: a partial or malformed record (only
    # state "on", a non-boolean participating or held) leaves the pool off.
    if not (prior.get("state") == "on" and prior.get("participating") is True
            and prior.get("held") is False):
        return False, (f"the failed update's receipt does not prove the pool was on, participating "
                       f"and unheld (state {prior.get('state')!r}, participating "
                       f"{prior.get('participating')!r}, held {prior.get('held')!r}"
                       f"{', set_by ' + str(prior.get('set_by')) if prior.get('held') else ''})")
    return True, "the pool was on before the failed update"


RESTORE_SNAPSHOT_FILES = ("TartCILauncher.app", "approved.sha256", "profile.toml", "snapshot.json")


def _pool_admission_closed(home: Path) -> bool:
    config = home / ".config" / "tartci"
    try:
        state = Path(os.environ.get("TARTCI_POOL_STATE_FILE") or config / "pool-state").read_text().strip()
        participation = (config / "native-build-participation").read_text().strip()
    except OSError:
        return False
    return state == "off" and participation == "0"


def newest_rollback_snapshot(cfg: Config) -> Path | None:
    root = cfg.state_dir / "rollback"
    if not root.is_dir():
        return None
    snapshots = sorted((path for path in root.iterdir()
                        if path.is_dir() and all((path / name).exists() for name in RESTORE_SNAPSHOT_FILES)),
                       key=lambda path: path.name)
    return snapshots[-1] if snapshots else None


def restore_snapshot(cfg: Config, sys_: System, snapshot: Path | None, *,
                     verifier=None) -> int:
    """Serialize `_restore_snapshot_body` against every scheduled update.

    The marker is taken before anything is read or selected and kept through
    the swap, the reinstall and pool on. An update refuses while it is live
    (previous_run_state, and again after its own announce), and the restore
    refuses while an update is: checked after the marker exists, so the two
    cannot both pass (tartci#1566 HOLD 1566-r1-f3).
    """
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    marker = cfg.state_dir / RESTORE_MARKER_NAME
    body = json.dumps({"pid": os.getpid(), "pid_start": sys_.process_start(os.getpid()),
                       "at": _iso(sys_.now())})
    for _attempt in range(2):
        try:
            # Exclusive create: two concurrent restores cannot both hold it.
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            held = live_restore_marker(cfg, sys_)
            if held is not None or _attempt:
                print("self-update: restore-snapshot REFUSED: another restore is running "
                      f"(pid {(held or {}).get('pid')})", file=sys.stderr)
                return EXIT_REFUSED
            marker.unlink(missing_ok=True)  # a dead holder's marker
            continue
        with os.fdopen(fd, "w") as handle:
            handle.write(body)
        break
    try:
        blocked, interrupted = previous_run_state(cfg, sys_)
        if blocked:
            print(f"self-update: restore-snapshot REFUSED: {blocked}", file=sys.stderr)
            return EXIT_REFUSED
        if interrupted:
            print("self-update: restore-snapshot REFUSED: an interrupted self-update run "
                  f"({interrupted[0].name}) is not recovered yet; run `tartci fleet-macos "
                  "self-update --apply` first", file=sys.stderr)
            return EXIT_REFUSED
        return _restore_snapshot_body(cfg, sys_, snapshot, verifier=verifier)
    finally:
        current = _read_json(marker) or {}
        if current.get("pid") == os.getpid():
            marker.unlink(missing_ok=True)


def _pin_value(home: Path) -> str | None:
    pin = python_pin_path(home)
    try:
        return pin.read_text().strip() or None
    except OSError:
        return None


def snapshot_binding_error(snap: Path, record: dict, bundle: Path,
                           cfg_home: Path) -> str | None:
    """Why the snapshot.json that selects the code the reinstall executes does
    not agree with the generation the verified launcher bundle proves, or None.

    The bundle is verified against the approval pin; snapshot.json is not. The
    reinstall checks out `previous` and runs its dispatcher, with the recorded
    interpreter, so both are bound to verified data first: the commit to the
    sealed bundle's source_commit, the interpreter to the verified profile's
    host.python and to the recorded pin (tartci#1566 HOLD 1566-r1-f1).
    """
    previous = str(record.get("previous") or "")
    sealed = (_read_json(bundle / "Contents" / "Resources" / "bundle.json") or {}).get("source_commit")
    if sealed != previous:
        return (f"snapshot.json names commit {previous[:12]}, but the verified launcher is sealed "
                f"to {str(sealed)[:12] or 'no commit'}")
    python, pin_value = record.get("python"), record.get("python_pin")
    for name, value in (("python", python), ("python_pin", pin_value)):
        if value is not None and (not isinstance(value, str) or not value.startswith("/")):
            return f"snapshot.json {name} is not an absolute path: {value!r}"
    if python is not None and pin_value is not None and os.path.realpath(python) != os.path.realpath(pin_value):
        return f"snapshot.json python {python} is not its python_pin {pin_value}"
    chosen = python or pin_value
    if chosen is not None:
        real = Path(os.path.realpath(chosen))
        if not (real.is_file() and os.access(real, os.X_OK)):
            return f"the snapshot interpreter {chosen} is not an executable file"
        host = (_toml(snap / "profile.toml").get("host") or {})
        declared = host.get("python") if isinstance(host, dict) else None
        if isinstance(declared, str) and declared.startswith("/"):
            if os.path.realpath(declared) != str(real):
                return (f"the snapshot interpreter {chosen} is not the verified profile's "
                        f"host.python {declared}")
        else:
            # The profile declares none: only an interpreter this host already
            # runs (its pin, or an installed lane) may be named.
            known = {os.path.realpath(v) for v in (installed_lane_python(cfg_home),
                                                    _pin_value(cfg_home)) if v}
            if str(real) not in known:
                return (f"the snapshot interpreter {chosen} is not declared by the verified "
                        "profile's host.python, nor this host's python pin or a lane's")
    return None


def _restore_snapshot_body(cfg: Config, sys_: System, snapshot: Path | None, *,
                           verifier=None) -> int:
    """Put a verified rollback snapshot's launcher back when the live one is broken.

    The sanctioned recovery for a sealed-launcher host a failed self-update
    left with an invalid launcher or an unknown installed commit (m5studio,
    2026-12-06), where every other recovery refuses. It refuses unless:
    the live launcher is invalid or names no installed commit; admission is
    closed (pool off, participation 0); the snapshot holds a whole bundle,
    its approval pin and profile; the current approval pin equals the
    snapshot's; and the snapshot bundle verifies against that pin and the
    installed profile's identifier and team ID (`codesign --verify --deep
    --strict` and the designated requirement, through macos_launcher_identity).
    The broken bundle is moved aside, never deleted; the snapshot is copied,
    never moved; a receipt is written; then `pool on --restore-receipt`.
    """
    import launcher_swap  # noqa: PLC0415 - sibling module
    verifier = verifier or rollback_target_error

    def refuse(message: str) -> int:
        print(f"self-update: restore-snapshot REFUSED: {message}", file=sys.stderr)
        return EXIT_REFUSED

    try:
        helper = launch_helper(cfg)
        if helper is None or not helper.get("path"):
            return refuse("this host's installed profile has no [launch_helper]; there is no launcher to restore")
        if installed_layout(cfg) == "v2":
            return refuse("launcher v2 hosts recover through the launch-set pointer, not a bundle snapshot")
    except (Refused, NotManaged) as exc:
        return refuse(str(exc))
    live = Path(helper["path"])
    try:
        installed, _ = installed_commit(cfg)
    except (Refused, NotManaged):
        installed = None
    if launcher_swap.bundle_valid(live) and installed is not None:
        return refuse(f"the live launcher {live} is valid and names {installed[:12]}; "
                      "use `tartci fleet-macos self-update --apply` instead")
    if not _pool_admission_closed(cfg.home):
        return refuse("admission is open; run `tartci pool off` first")
    snap = snapshot or newest_rollback_snapshot(cfg)
    if snap is None:
        return refuse(f"no rollback snapshot under {cfg.state_dir / 'rollback'}")
    snap = snap.resolve()
    missing = [name for name in RESTORE_SNAPSHOT_FILES if not (snap / name).exists()]
    if missing:
        return refuse(f"{snap} is not a rollback snapshot (missing {', '.join(missing)})")
    snapshot_record = _read_json(snap / "snapshot.json") or {}
    if not is_full_object_id(str(snapshot_record.get("previous") or "")):
        return refuse(f"{snap / 'snapshot.json'} names no previous commit to reinstall")
    if snapshot_record.get("launcher_layout") not in (None, "v1"):
        return refuse(f"the snapshot is a launcher {snapshot_record.get('launcher_layout')} "
                      "generation; --restore-snapshot restores v1 bundles only (a v2 host recovers "
                      "through its launch-set pointer)")
    if not launcher_swap.bundle_valid(snap / "TartCILauncher.app"):
        return refuse(f"the snapshot bundle {snap / 'TartCILauncher.app'} has no executable")
    pin_path = Path(str(helper.get("approval_sha256_path") or ""))
    try:
        current_pin = pin_path.read_text().strip()
        snapshot_pin = (snap / "approved.sha256").read_text().strip()
    except OSError as exc:
        return refuse(f"approval pin unreadable: {exc}")
    if not re.fullmatch(r"[0-9a-f]{64}", snapshot_pin) or current_pin != snapshot_pin:
        return refuse(f"the approval pin {pin_path} ({current_pin[:12] or 'empty'}) is not the "
                      f"snapshot's ({snapshot_pin[:12] or 'empty'}); restore the pin the snapshot "
                      "was approved under first")
    previous = (_read_json(snap / "snapshot.json") or {}).get("previous")
    error = verifier(cfg, sys_, helper, snap / "TartCILauncher.app", snap / "profile.toml", snapshot_pin)
    if error is not None:
        return refuse(f"the snapshot launcher does not verify: {error or 'no diagnostic'}")
    mismatch = snapshot_binding_error(snap, snapshot_record, snap / "TartCILauncher.app", cfg.home)
    if mismatch:
        return refuse(f"the snapshot is not one generation: {mismatch}")
    marker = _read_json(cfg.state_dir / "active.json")
    if marker is not None and _alive(sys_, marker.get("pid"), marker.get("pid_start")):
        return refuse(f"a self-update run (pid {marker.get('pid')}) is active; let it finish "
                      "or stop it first")
    # Hold the pool transition lock across the swap, so no install, pool on
    # or self-update transition runs while the launcher changes under it.
    lock = pool_transition_lock(cfg.home)
    if orphaned_lock_holder(cfg.home, sys_) is not None:
        repaired = installed_tartci(cfg, sys_, "pool", "repair-lock")
        print("self-update: restore-snapshot: orphaned pool transition lock "
              + ("repaired" if repaired.rc == 0 else f"not repaired: {repaired.text[:200]}"))
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        lock.mkdir()
    except FileExistsError:
        return refuse(f"pool transition busy ({lock} is held)")
    (lock / "pid").write_text(f"{os.getpid()}\n")
    try:
        result = _restore_snapshot_locked(cfg, sys_, helper, live, snap, snapshot_pin, verifier,
                                          refuse)
    finally:
        if (lock / "pid").is_file() and (lock / "pid").read_text().strip() == str(os.getpid()):
            (lock / "pid").unlink()
            lock.rmdir()
    if not isinstance(result, dict):
        return result
    record, restore_dir = result["record"], result["dir"]
    previous = record["previous"]
    # The launcher alone is not the generation: a failed install also
    # re-rendered the plists and rewrote the installed profile (m5studio,
    # 2026-12-06: a launcher-only restore then failed live-launcher-verify,
    # and a profile-only one failed pool on on a re-rendered plist). Reinstall
    # the snapshot's generation exactly as an update's rollback does: the
    # snapshot profile, the snapshot commit's support cohort, the restored
    # bundle and the previous interpreter, so profile, plists and receipt
    # come back together.
    run = Run.__new__(Run)
    run.cfg, run.sys = cfg, sys_
    run.receipt = Receipt(cfg, sys_, None, "plan")
    run.previous, run.snapshot, run.helper = previous, snap, helper
    run.pin_path = Path(str(helper["approval_sha256_path"]))
    run.repository = None
    receipt_commit = ((_read_json(cfg.install_receipt) or {}).get("support") or {}).get("source_commit")
    run.previous_fleet_source = (installed_fleet_source_record(cfg)
                                 if receipt_commit == previous else None)
    try:
        run._reinstall_previous()
    except Exception as exc:  # noqa: BLE001 - after the swap, record any failure and stay off
        record["reinstall"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]}
        _write_json(restore_dir / "receipt.json", record)
        print(f"self-update: restore-snapshot: the launcher is restored, but reinstalling "
              f"{previous[:12]} failed: {type(exc).__name__}: {str(exc)[:300]}; the host stays off",
              file=sys.stderr)
        return EXIT_FAILED
    record["reinstall"] = {"ok": True}
    _write_json(restore_dir / "receipt.json", record)
    print(f"self-update: restore-snapshot: reinstalled {previous[:12]} from the snapshot")
    receipt_commit = ((_read_json(cfg.install_receipt) or {}).get("support") or {}).get("source_commit")
    try:
        profile_matches = cfg.installed_profile.read_bytes() == (snap / "profile.toml").read_bytes()
    except OSError:
        profile_matches = False
    if receipt_commit != previous or not profile_matches:
        why = (f"the install receipt names {str(receipt_commit)[:12]}, not {str(previous)[:12]}"
               if receipt_commit != previous else
               "the installed profile is not the snapshot's profile")
        record["pool_on"] = {"skipped": why}
        _write_json(restore_dir / "receipt.json", record)
        print(f"self-update: restore-snapshot: the reinstall did not leave the snapshot's "
              f"generation on disk; pool on NOT run: {why}\n"
              "  next: `tartci fleet-macos self-update --apply --reinstall-current` reinstalls the "
              "restored generation (its plists, profile and receipt), then turns the pool on",
              file=sys.stderr)
        return EXIT_FAILED
    # Never turn on a host an operator turned off: only the service the failed
    # update took away is given back.
    was_on, why_on = pool_was_on_before_failed_update(cfg)
    if not was_on:
        record["pool_on"] = {"skipped": why_on}
        _write_json(restore_dir / "receipt.json", record)
        print(f"self-update: restore-snapshot: restored and reinstalled; the pool stays off: "
              f"{why_on}. Run `tartci pool on` yourself if this host should serve.")
        return 0
    on = installed_tartci(cfg, sys_, "pool", "on", "--restore-receipt")
    record["pool_on"] = {"rc": on.rc, "text": on.text[:500]}
    _write_json(restore_dir / "receipt.json", record)
    if on.rc != 0:
        print(f"self-update: restore-snapshot: the launcher is restored, but pool on refused "
              f"(exit {on.rc}): {on.text[:300]}\n"
              "  next: `tartci fleet-macos self-update --apply --reinstall-current` reinstalls the "
              "restored generation (its plists, profile and receipt), then turns the pool on",
              file=sys.stderr)
        return EXIT_FAILED
    print("self-update: restore-snapshot: pool on")
    return 0


def _restore_snapshot_locked(cfg: Config, sys_: System, helper: dict, live: Path, snap: Path,
                             snapshot_pin: str, verifier, refuse):
    """The copy, verify and swap of restore_snapshot, under the transition lock."""
    import launcher_swap  # noqa: PLC0415 - sibling module
    previous = (_read_json(snap / "snapshot.json") or {}).get("previous")
    stamp = dt.datetime.fromtimestamp(sys_.now(), dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    restore_dir = cfg.state_dir / "restore" / stamp
    restore_dir.mkdir(parents=True, exist_ok=False)
    candidate = live.parent / f".TartCILauncher.app.restore-{stamp}"
    copied = sys_.run(["/usr/bin/ditto", "--noqtn", str(snap / "TartCILauncher.app"), str(candidate)])
    if copied.rc != 0:
        launcher_swap.remove_tree(candidate)  # a failed copy can leave a partial candidate
        return refuse(f"cannot copy the snapshot launcher: {copied.text[:300]}")
    # Verify the bytes that go live, not only the snapshot they came from.
    error = verifier(cfg, sys_, helper, candidate, snap / "profile.toml", snapshot_pin)
    if error is None:
        error = snapshot_binding_error(snap, _read_json(snap / "snapshot.json") or {}, candidate, cfg.home)
    if error is not None:
        launcher_swap.remove_tree(candidate)
        return refuse(f"the copied launcher does not verify: {error or 'no diagnostic'}")
    # Admission again, right before the swap: it was read before the copy.
    if not _pool_admission_closed(cfg.home):
        launcher_swap.remove_tree(candidate)
        return refuse("admission opened while restoring; run `tartci pool off` first")
    aside = restore_dir / "TartCILauncher.broken.app"
    try:
        swapped = launcher_swap.swap(live, candidate, aside)
    except (OSError, SystemExit) as exc:
        launcher_swap.restore(live, aside, restore_dir / "TartCILauncher.failed.app",
                              _exists_path(aside) or launcher_swap.bundle_valid(live), candidate)
        return refuse(f"could not put the snapshot launcher in place: {exc}")
    record = {
        "schema": "tartci.restore-snapshot/v1", "at": _iso(sys_.now()), "snapshot": str(snap),
        "previous": previous, "live": str(live),
        "broken_moved_to": str(aside) if swapped["had_previous"] else None,
        "pin": snapshot_pin, "team_id": helper.get("team_id"), "mode": swapped["mode"],
    }
    _write_json(restore_dir / "receipt.json", record)
    print(f"self-update: restore-snapshot: {live} restored from {snap} "
          f"(generation {str(previous)[:12]}); receipt {restore_dir / 'receipt.json'}")
    return {"record": record, "dir": restore_dir}


def _exists_path(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tartci fleet-macos self-update")
    parser.add_argument("--target", default=None)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="read-only (default)")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--status", action="store_true", help="print cached skew and last attempt")
    mode.add_argument("--verify", action="store_true",
                      help="verify the running generation (pool on and ready, executing what "
                      "the installer says, guard present) without changing anything")
    mode.add_argument("--clear-halt", action="store_true",
                      help="resume automatic attempts after consecutive failures")
    mode.add_argument("--clear-refusal", metavar="TARGET",
                      help="clear a published fleet-wide refusal for TARGET")
    parser.add_argument("--anchor-override", action="store_true",
                        help="operator override for an anchor's untried lane class")
    mode.add_argument("--pause", metavar="REASON",
                      help="pause scheduled self-updates with an operator reason")
    parser.add_argument("--for", dest="pause_for", default=f"{DEFAULT_PAUSE_SECONDS // 3600}h",
                        metavar="DURATION",
                        help="with --pause, how long to pause (default 6h, maximum 24h)")
    mode.add_argument("--resume", action="store_true",
                      help="resume scheduled self-updates")
    mode.add_argument("--peers", action="store_true",
                      help="print each published peer and the SSH target it resolves to")
    mode.add_argument("--peer-away", metavar="HOST",
                      help="declare a peer out of the fleet on this host (with --reason): while "
                      "it is unreachable it no longer blocks this host's update turn")
    mode.add_argument("--peer-back", metavar="HOST",
                      help="clear a peer's away declaration on this host")
    mode.add_argument("--refresh-skew", action="store_true",
                      help="fetch main and record skew only (no other checks)")
    mode.add_argument("--restore-snapshot", nargs="?", const="", default=None, metavar="PATH",
                      help="when the live sealed launcher is invalid or names no installed "
                      "commit: verify a rollback snapshot (default the newest), put its launcher "
                      "back, and turn the pool on (docs/runbook.md)")
    parser.add_argument("--reinstall-current", action="store_true",
                        help="with --plan or --apply: reinstall the installed generation with the "
                        "current settings (to apply a settings change, such as a removed "
                        "[fleet_source], without waiting for a new commit)")
    parser.add_argument("--scheduled", action="store_true",
                        help="apply after this host's stagger offset (the periodic agent)")
    parser.add_argument("--if-older", type=int, default=0,
                        help="with --refresh-skew: skip unless the cache is older (seconds)")
    parser.add_argument("--reason", default=None, help="with --peer-away: why it is away")
    parser.add_argument("--home", default=str(Path.home()))
    parser.add_argument("--settings", type=Path, default=None,
                        help="settings TOML (default ~/.config/tartci/self-update.toml)")
    args = parser.parse_args(argv)
    if args.peer_away and not (args.reason or "").strip():
        parser.error("--peer-away needs --reason")
    try:
        cfg = load_config(Path(args.home), args.settings)
    except ConfigError as exc:
        print(f"self-update: REFUSED: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    sys_ = System()
    if args.peer_away or args.peer_back:
        host = args.peer_away or args.peer_back
        declare_away(cfg, host, args.reason.strip() if args.peer_away else None, sys_.now())
        print(f"self-update: {host} " + (f"declared away on this host: {args.reason.strip()}"
                                         if args.peer_away else "no longer declared away on this host")
              + f" ({cfg.state_dir / PEER_AWAY_NAME})")
        return 0
    if args.status:
        print("\n".join(status_lines(cfg.state_dir)))
        return 0
    if args.restore_snapshot is not None:
        return restore_snapshot(cfg, sys_, Path(args.restore_snapshot) if args.restore_snapshot else None)
    if args.verify:
        try:
            running, source = installed_commit(cfg)
            verify(cfg, sys_, running, Receipt(cfg, sys_, running, "verify"))
        except (Refused, Failed) as exc:
            print(f"self-update: VERIFY FAILED: {exc}", file=sys.stderr)
            return EXIT_FAILED
        return 0
    if args.clear_halt:
        _write_json(cfg.state_dir / "halt-cleared.json", {"at": _iso(sys_.now())})
        try:
            import lead_relay
            lead_relay.clear(cfg.state_dir / "self-update-halt-lead-relay.json", self_host_id(cfg),
                             "self_update_halt", "Self-update halt cleared.",)
        except Exception:
            pass
        print("self-update: halt cleared; automatic attempts resume")
        return 0
    if args.clear_refusal:
        clear_fleet_refusal(cfg, args.clear_refusal)
        print(f"self-update: fleet refusal cleared for {args.clear_refusal}")
        return 0
    if args.pause is not None:
        reason = args.pause.strip()
        if not reason:
            parser.error("--pause requires a non-empty reason")
        try:
            pause_seconds = _pause_seconds(args.pause_for)
        except ValueError as exc:
            parser.error(f"--for {exc}")
        paused_at = sys_.now()
        _write_json(cfg.state_dir / "scheduled-pause.json",
                    {"at": _iso(paused_at), "paused_at": _iso(paused_at),
                     "expires_at": _iso(paused_at + pause_seconds), "reason": reason})
        record_pause_control(cfg.state_dir, "pause", reason)
        try:
            import lead_relay
            lead_relay.page(cfg.state_dir / "operator-pause-lead-relay.json", self_host_id(cfg),
                            "operator_pause", f"Self-update paused by operator: {reason}")
        except Exception:
            pass
        print(f"self-update: scheduled attempts paused until {_iso(paused_at + pause_seconds)}: {reason}")
        return 0
    if args.resume:
        (cfg.state_dir / "scheduled-pause.json").unlink(missing_ok=True)
        record_pause_control(cfg.state_dir, "resume")
        try:
            import lead_relay
            lead_relay.clear(cfg.state_dir / "operator-pause-lead-relay.json", self_host_id(cfg),
                             "operator_pause", "Operator self-update pause cleared.")
        except Exception:
            pass
        print("self-update: scheduled attempts resumed")
        return 0
    if args.peers:
        try:
            refresh_checkout(cfg, sys_)
            me = self_host_id(cfg)
            for peer, target in published_peers(cfg, sys_).items():
                note = ("  (this host)" if peer == me else
                        "" if peer_ssh(target) else "  (refused: not a safe SSH destination)")
                print(f"{peer}\t{target}{note}")
        except Refused as exc:
            print(f"self-update: {exc}", file=sys.stderr)
            return EXIT_REFUSED
        return 0
    if args.refresh_skew:
        cached = _read_json(cfg.state_dir / "skew.json")
        if cached and args.if_older:
            try:
                age = sys_.now() - dt.datetime.strptime(
                    cached["measured_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=dt.timezone.utc).timestamp()
                if age < args.if_older:
                    print(render_skew(cached))
                    return 0
            except (KeyError, ValueError):
                pass
        try:
            installed, _ = installed_commit(cfg)
            refresh_checkout(cfg, sys_)
            target_ref = args.target or "origin/main"
            skew = measure_skew(cfg, sys_, installed, sys_.now(), target_ref,
                               explicit=args.target is not None)
        except NotManaged as exc:
            skew = {"state": "not_applicable", "reason": str(exc), "measured_at": _iso(sys_.now())}
        except Refused as exc:
            skew = {"state": "unknown", "reason": str(exc), "measured_at": _iso(sys_.now())}
        _write_json(cfg.state_dir / "skew.json", skew)
        print(render_skew(skew))
        return 0
    if args.reinstall_current and (args.target or args.scheduled):
        parser.error("--reinstall-current reinstalls the installed generation; it takes no "
                     "--target and is never --scheduled")
    target_ref = args.target or "origin/main"
    return plan_or_apply(cfg, sys_, apply=args.apply, target_ref=target_ref,
                         explicit=args.target is not None, scheduled=args.scheduled,
                         reinstall=args.reinstall_current, anchor_override=args.anchor_override)


if __name__ == "__main__":
    sys.exit(main())
