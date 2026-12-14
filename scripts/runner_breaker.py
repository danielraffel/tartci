#!/usr/bin/env python3
"""Stop a host whose guest runners never reach GitHub from booting VMs.

On a travel network m5's VMs got addresses and SSH, but the JIT runner in the
guest never printed "Connected to GitHub" or "Listening for Jobs"; every VM
ended at the 180 s listener startup cap (`listener_startup_timeout
never_listening=1`, rc=124). Every lane kept cloning: 58 VMs in 24 h and no
job served. Each boot also held a job claim that peers read over SSH
(`assignment_fleet_claim_peers`), so healthy hosts counted m5's doomed VMs
as covering queued jobs and waited for them.

One breaker per host, in BREAKER_DIR/breaker.json, shared by every lane:

* closed: lanes boot as usual. Only the m5 signature is recorded
  `never_connected`: the listener hit its startup cap, the runner shell was
  up in the guest (`TARTCI_DIAG aqua-runner-shell`), and no connect line was
  ever logged. Guest prep failures (the FetchContent rsync, rc=1), idle
  retargets and stale heartbeats record nothing; counting them would have
  drained m5studio on 2026-11-25 while a sibling lane was running a job. Any
  connect, on any lane, clears the streak. Rows closer than COLLAPSE_SECS
  (60) are one event, and rows older than STREAK_MAX_AGE_SECS (1 h) no longer
  count. K (3) events in a row that span at least SPAN_SECS (600) open it.
* open: no lane boots (`check` answers `backoff` before the job claim, so a
  backed-off lane publishes nothing). The lane whose record opened it runs
  `tartci pool drain` (bounded; a refusal, such as the capacity floor's, is
  recorded and the breaker keeps holding on its own). It drains only a pool
  that is `on`: a pool an operator or self-update already drained or turned
  off is never adopted, so the breaker never undrains it. After the cooldown
  (COOLDOWN_SECS, 1800; doubled after each failed probe up to
  MAX_COOLDOWN_SECS, 14400, only on a host that is `away` or renders
  TARTCI_HOST_OVERFLOW=1, so a fleet-wide GitHub incident costs a core host at
  most one cooldown after it ends), a lane waiting at the drained admission gate
  undrains the pool (only a drain the breaker made itself, and only while
  the pool is still draining) and the breaker goes to probing.
  A retired runner version keeps the Linux breaker open until explicit reset.
* probing: exactly one lane is answered `probe` and boots one VM; the rest
  back off. Its connect closes the breaker (`runner_reachable`); its
  never_connected opens it again with a doubled cooldown. A probe that
  reports nothing within PROBE_REPORT_SECS frees the turn for another lane.
  A probe lane that returns before launching a runner (no demand, claim
  covered, admission refused) cancels its turn.

Claims: while the breaker is not closed, or the streak has a row from the last hour,
`job_claim.py status --publish` publishes no claims (`claims_withheld`).
A host has to prove its runners connect before its boots count against
anyone else's. Old consumers simply see fewer claims, the fail-open
direction; a healthy host publishes exactly as before.

Operators: `tartci pool undrain` resets the breaker to closed (and succeeds
even when the breaker's own drain was refused). `tartci pool on` (not
`--restore-receipt`, which self-update uses) moves an open breaker to
probing, so a travelling host turned back on at home proves one VM and then
serves. `tartci pool drain` / `off` take the pool out of the breaker's hands:
it never undrains a drain it did not make.

The connectivity breaker reads unreadable or corrupt state as closed.
Keyed Linux admission requires readable, parseable state when a file exists.
Writes are atomic (tmp + rename) under an exclusive lock.

Python 3.9-safe: lanes call it with a bare `python3`.

TARTCI_RUNNER_BREAKER=0 (profile host `runner_breaker = false`) turns it off:
no reads, no writes, no events. TARTCI_RUNNER_BREAKER_K,
TARTCI_RUNNER_BREAKER_SPAN_SECS and TARTCI_RUNNER_BREAKER_COOLDOWN_SECS
override the defaults.

Usage: runner_breaker.py check --lane L | record --outcome connected|never_connected|runner_version_deprecated|runner_not_deprecated
--lane L [--vm V] [--elapsed S] | cancel --lane L [--reason R] | tick [--pool-state S]
| drained --rc N [--output TEXT] | operator --action on|off|drain|undrain [--self]
| status [--json] | validate. Every command but status and validate prints {"action"?, "events": [...]};
the caller emits the events.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import pathlib
import sys
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - tartci hosts are POSIX.
    fcntl = None  # type: ignore[assignment]

K = 3
SPAN_SECS = 600
COOLDOWN_SECS = 1800
MAX_COOLDOWN_SECS = 4 * 3600
PROBE_REPORT_SECS = 1500
# A streak row older than this no longer counts, for the trip or for
# withholding claims; rows closer together than COLLAPSE_SECS are one event.
STREAK_MAX_AGE_SECS = 3600
COLLAPSE_SECS = 60
# Evidence kept: the newest never-connected VMs and the last few trips.
EVIDENCE_KEEP = 10
TRIPS_KEEP = 20
# Streak rows kept: one hour of failures at the 60 s collapse floor, so the
# span test sees the oldest live failure however fast the host fails.
STREAK_KEEP = 64

Event = Tuple[str, str]


def enabled() -> bool:
    return os.environ.get("TARTCI_RUNNER_BREAKER", "1") != "0"


def _int_env(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name, "")
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def k_value() -> int:
    # Never below 2: one failure must never trip the breaker.
    return min(STREAK_KEEP, max(2, _int_env("TARTCI_RUNNER_BREAKER_K", K, 1)))


def span_secs() -> int:
    return _int_env("TARTCI_RUNNER_BREAKER_SPAN_SECS", SPAN_SECS, 0)


def cooldown_secs() -> int:
    return _int_env("TARTCI_RUNNER_BREAKER_COOLDOWN_SECS", COOLDOWN_SECS, 1)


def breaker_dir() -> pathlib.Path:
    return pathlib.Path(os.environ.get(
        "TARTCI_RUNNER_BREAKER_DIR",
        str(pathlib.Path.home() / ".tartci" / "state" / "runner-breaker"),
    )).expanduser()


def breaker_path() -> pathlib.Path:
    return breaker_dir() / "breaker.json"


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def closed_state() -> Dict[str, Any]:
    return {"state": "closed", "streak": [], "deprecated_streak": [], "deprecated_blocks": {},
            "failed_probes": 0}


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _finite_float(text: str) -> float:
    value = float(text)
    if value in (float("inf"), float("-inf")):
        raise ValueError(f"non-finite JSON number: {text}")
    return value


def _no_duplicate_members(pairs: List[Any]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, member in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object member: {key!r}")
        result[key] = member
    return result


def _finite_number(value: Any) -> bool:
    """A real, finite JSON number: not a bool, NaN, an infinity or an int too big for a float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _timestamp(value: Any) -> bool:
    """A finite number that iso() can render (time.gmtime rejects e.g. 1e20)."""
    if not _finite_number(value):
        return False
    try:
        time.gmtime(float(value))
    except (OverflowError, OSError, ValueError):
        return False
    return True


def validate_state(value: Any) -> List[str]:
    """Return every schema violation in a decoded breaker state."""
    if not isinstance(value, dict):
        return ["top level is not an object"]
    problems = []
    if value.get("state") not in ("closed", "open", "probing"):
        problems.append(f"state is {value.get('state')!r}")
    for name, kind in (("streak", list), ("deprecated_streak", list), ("trips", list),
                       ("deprecated_blocks", dict)):
        if name in value and not isinstance(value[name], kind):
            problems.append(f"{name} is not a {kind.__name__}")
    def string(value: Any, name: str) -> None:
        if not isinstance(value, str):
            problems.append(f"{name} is not a string")

    def number(value: Any, name: str) -> None:
        if not _finite_number(value):
            problems.append(f"{name} is not a finite number")

    def timestamp(value: Any, name: str) -> None:
        if not _timestamp(value):
            problems.append(f"{name} is not a finite, representable timestamp")

    def row_fields(row: Any, name: str, required: Tuple[str, ...], numeric: Tuple[str, ...] = ()) -> None:
        if not isinstance(row, dict):
            problems.append(f"{name} is not an object")
            return
        for field in required:
            if field not in row:
                problems.append(f"{name}.{field} is missing")
            elif field not in numeric:
                string(row[field], f"{name}.{field}")
        for field in numeric:
            if field in row:
                number(row[field], f"{name}.{field}")

    blocks = value.get("deprecated_blocks")
    if isinstance(blocks, dict):
        for golden, row in blocks.items():
            if not isinstance(golden, str):
                problems.append("deprecated_blocks has a non-string key")
            row_fields(row, f"deprecated_blocks[{golden!r}]", ("version", "at"))
            if isinstance(row, dict):
                if "streak" in row and (isinstance(row["streak"], bool) or not isinstance(row["streak"], int)):
                    problems.append(f"deprecated_blocks[{golden!r}].streak is not an integer")
                for field in ("vms", "lane"):
                    if field in row:
                        string(row[field], f"deprecated_blocks[{golden!r}].{field}")
    for name in ("opened_at", "next_probe_at"):
        if name in value:
            timestamp(value[name], name)
    for name in ("cooldown_s",):
        if name in value:
            number(value[name], name)
    probes = value.get("failed_probes")
    if probes is not None and (isinstance(probes, bool) or not isinstance(probes, int) or probes < 0):
        problems.append("failed_probes is not a non-negative integer")
    if "last_connected_at" in value:
        string(value["last_connected_at"], "last_connected_at")
    probe = value.get("probe")
    if probe is not None and not isinstance(probe, dict):
        problems.append("probe is not an object")
    elif isinstance(probe, dict):
        row_fields(probe, "probe", ("lane",))
        if "granted_at" not in probe:
            problems.append("probe.granted_at is missing")
        else:
            timestamp(probe["granted_at"], "probe.granted_at")
    for name, required in (("streak", ("vm", "at")),
                           ("deprecated_streak", ("vm", "lane", "golden", "version", "at")),
                           ("evidence", ("vm", "lane", "at"))):
        rows = value.get(name)
        if isinstance(rows, list):
            for index, row in enumerate(rows):
                numeric_fields = ("at",) if name != "evidence" else ()
                row_fields(row, f"{name}[{index}]", required, numeric_fields)
                if isinstance(row, dict):
                    if name == "streak" and "lane" in row:
                        string(row["lane"], f"{name}[{index}].lane")
                    if name != "evidence" and "at" in row:
                        number(row["at"], f"{name}[{index}].at")
                    if "listener_s" in row:
                        number(row["listener_s"], f"{name}[{index}].listener_s")
    trips = value.get("trips")
    if isinstance(trips, list):
        for index, row in enumerate(trips):
            row_fields(row, f"trips[{index}]", ("at", "cause"))
            if isinstance(row, dict):
                string(row.get("at"), f"trips[{index}].at")
                for field in ("golden", "version", "vms"):
                    if field in row:
                        string(row[field], f"trips[{index}].{field}")
                if "streak" in row and (isinstance(row["streak"], bool) or not isinstance(row["streak"], int)):
                    problems.append(f"trips[{index}].streak is not an integer")
    drain = value.get("drain")
    if drain is not None and not isinstance(drain, dict):
        problems.append("drain is not an object")
    elif isinstance(drain, dict):
        for field in ("requested_at", "undrained_at"):
            if field in drain:
                timestamp(drain[field], f"drain.{field}")
        if "by_breaker" in drain and not isinstance(drain["by_breaker"], bool):
            problems.append("drain.by_breaker is not a boolean")
        if "rc" in drain and drain["rc"] is not None and (isinstance(drain["rc"], bool) or not isinstance(drain["rc"], int)):
            problems.append("drain.rc is not an integer or null")
        if "output" in drain:
            string(drain["output"], "drain.output")
    evidence = value.get("evidence")
    if evidence is not None and not isinstance(evidence, list):
        problems.append("evidence is not a list")
    return problems


def decode_strict(raw: str) -> Dict[str, Any]:
    """The keyed admission decoder: raises ValueError for anything but a
    well-formed state (non-finite constants, parser depth, wrong shapes), so
    admission, `blocked` and `validate` accept exactly the same files."""
    try:
        value = json.loads(raw, parse_constant=_reject_json_constant, parse_float=_finite_float,
                           object_pairs_hook=_no_duplicate_members)
    except RecursionError as exc:
        raise ValueError("JSON nested beyond the parser's depth limit") from exc
    problems = validate_state(value)
    if problems:
        raise ValueError("; ".join(problems))
    return value


def read_state(path: Optional[pathlib.Path] = None, *, strict: bool = False) -> Dict[str, Any]:
    """Read state. Keyed admission propagates I/O and JSON parsing errors."""
    try:
        raw = (path or breaker_path()).read_text(encoding="utf-8")
        if strict:
            return decode_strict(raw)
        value = json.loads(raw)
    except FileNotFoundError:
        return closed_state()
    except (OSError, ValueError):
        if strict:
            raise
        return closed_state()
    if validate_state(value):
        return closed_state()
    return value


@contextlib.contextmanager
def locked(*, strict: bool = True, repair: bool = False) -> Iterator[Dict[str, Any]]:
    """Read-modify-write the breaker under an exclusive lock.

    A malformed file raises when `strict`. Otherwise the caller sees a closed
    state and the file is left untouched, so a lenient reader never destroys
    evidence the strict readers hold; `repair` (the operator reset) overwrites it.
    """
    if fcntl is None:
        raise OSError("runner breaker requires fcntl")
    directory = breaker_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "breaker.lock").open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            held = False
            try:
                state = read_state(strict=True)
            except (OSError, ValueError):
                if strict:
                    raise
                state = closed_state()
                held = not repair
            yield state
            if held:
                return
            tmp = directory / f"breaker.json.{os.getpid()}.tmp"
            tmp.write_text(json.dumps(state, indent=2, sort_keys=True, allow_nan=False) + "\n",
                           encoding="utf-8")
            os.replace(tmp, directory / "breaker.json")
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def mobile_host() -> bool:
    """Away (`tartci host mode away`) or an overflow profile: a host whose
    outage can last a day, so failed probes may back off further."""
    if os.environ.get("TARTCI_HOST_OVERFLOW") == "1":
        return True
    path = pathlib.Path(os.environ.get(
        "TARTCI_HOST_MODE_FILE", str(pathlib.Path.home() / ".tartci" / "state" / "host-mode")
    )).expanduser()
    try:
        return path.read_text(encoding="utf-8").strip() == "away"
    except OSError:
        return False


def live_streak(state: Dict[str, Any], now: float) -> List[Dict[str, Any]]:
    rows = []
    for row in state.get("streak") or []:
        try:
            at = float(row.get("at"))
        except (TypeError, ValueError, AttributeError):
            continue
        if now - at <= STREAK_MAX_AGE_SECS:
            rows.append(row)
    return rows


def claims_withheld(state: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Why this host's boot claims must not count on other hosts, or None.

    None whenever the breaker is off or cannot be read: publish as before.
    """
    if not enabled():
        return None
    try:
        value = state if state is not None else read_state()
    except Exception:  # noqa: BLE001 - fail open: publish as before
        return None
    if value.get("state") != "closed":
        return "runner_unreachable_" + str(value.get("state"))
    if live_streak(value, time.time()):
        return "runner_unconnected_streak"
    return None


def _open(state: Dict[str, Any], now: float, cause: str) -> List[Event]:
    # Doubling only on a mobile host: on a core host a fleet-wide GitHub
    # incident would otherwise leave every host idle for hours after it ends.
    failed = int(state.get("failed_probes") or 0) if mobile_host() else 0
    cooldown = min(cooldown_secs() * (2 ** failed), MAX_COOLDOWN_SECS)
    streak = list(state.get("streak") or [])
    first = streak[0]["at"] if streak else now
    vms = ",".join(str(row.get("vm") or "") for row in streak[-k_value():])
    state.update({
        "state": "open",
        "opened_at": state.get("opened_at") if state.get("state") == "probing" and state.get("opened_at") else now,
        "next_probe_at": now + cooldown,
        "cooldown_s": cooldown,
        "probe": None,
        "drain": {"requested_at": now, "by_breaker": True, "rc": None},
    })
    trips = list(state.get("trips") or [])
    trips.append({"at": iso(now), "cause": cause, "streak": len(streak), "vms": vms})
    state["trips"] = trips[-TRIPS_KEEP:]
    detail = (f"cause={cause} streak={len(streak)} span_s={int(now - first)} k={k_value()} "
              f"cooldown_s={cooldown} vms={vms} signature=never_connected")
    return [("runner_unreachable", detail)]


def deprecated_blocks(state: Dict[str, Any]) -> Dict[str, Any]:
    """Goldens whose retired runner version keeps them from booting, by golden.

    Kept apart from the host-wide connectivity state: a retired runner is a fact
    about one golden, so it must neither be reset by another golden's healthy
    VMs nor stop them.
    """
    blocks = state.get("deprecated_blocks")
    return blocks if isinstance(blocks, dict) else {}


def validate() -> int:
    """Return 0 for missing state or state that passes the strict decoder and
    renders in both status formats. Return 2 on read, decode, or render errors.

    Recovery checks this before taking inventory. `status` and keyed admission
    use the same strict decoder.
    """
    path = breaker_path()
    try:
        decode_strict(path.read_text(encoding="utf-8"))
        problems: List[str] = []
    except FileNotFoundError:
        print("missing: reads as closed")
        return 0
    except OSError as exc:
        print(f"invalid: {path} cannot be read or parsed ({exc.__class__.__name__})")
        return 2
    except ValueError as exc:  # includes UnicodeDecodeError and every shape problem
        problems = [str(exc)]
    if not problems:
        # The recovery inventory is status's own output, so validation passes only
        # when status renders this file in both forms; no second schema can drift.
        try:
            rendered = status()
            json.dumps(rendered, sort_keys=True)
            human(rendered)
        except Exception as exc:  # noqa: BLE001 - any failure means no usable inventory
            problems.append(f"status cannot read it ({exc.__class__.__name__}: {exc})")
    if problems:
        print(f"invalid: {path}: " + "; ".join(problems))
        return 2
    print(f"valid: {path}")
    return 0


def blocked(golden: str) -> int:
    """Read-only: 0 when the golden is blocked, 2 when the state is unreadable,
    and 3 when the golden may boot.

    Takes no lock and writes nothing, so a full disk or an unwritable state
    directory cannot turn a recorded block into a boot.
    """
    try:
        value = decode_strict(breaker_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 3
    except (OSError, ValueError):  # includes UnicodeDecodeError
        return 2
    return 0 if golden and golden in deprecated_blocks(value) else 3


def check(lane: str, now: Optional[float] = None, golden: str = "", floor_key: str = "") -> Dict[str, Any]:
    now = time.time() if now is None else now
    events: List[Event] = []
    with locked(strict=bool(golden or floor_key)) as state:
        if not (golden or floor_key):
            # The lenient view boots on a file the strict readers refuse and
            # leaves it untouched, so say so rather than fail open silently.
            try:
                read_state(strict=True)
            except (OSError, ValueError) as exc:
                events.append(("runner_breaker_state_invalid",
                               "reason=" + " ".join(str(exc).split())[:160]))
        current = state.get("state")
        blocks = deprecated_blocks(state)
        if any(key and key in blocks for key in (golden, floor_key)):
            return {"action": "backoff", "state": "deprecated", "events": events}
        if current == "closed":
            return {"action": "boot", "state": "closed", "events": events}
        probe = state.get("probe") if isinstance(state.get("probe"), dict) else None
        if probe and now - float(probe.get("granted_at") or 0) > PROBE_REPORT_SECS:
            events.append(("runner_unreachable_probe",
                           f"result=unreported lane={probe.get('lane')} after_s={int(now - float(probe.get('granted_at') or 0))}"))
            probe = None
            state["probe"] = None
        if current == "open" and now >= float(state.get("next_probe_at") or 0):
            # Cooldown over without the drain being lifted (it was refused, or
            # an operator turned the pool back on): probe from here.
            state["state"] = current = "probing"
        if current == "probing":
            if probe and probe.get("lane") != lane:
                return {"action": "backoff", "state": current, "probe_lane": probe.get("lane"),
                        "events": events}
            state["probe"] = {"lane": lane, "granted_at": now}
            events.append(("runner_unreachable_probe", f"result=granted lane={lane}"))
            return {"action": "probe", "state": current, "events": events}
        return {"action": "backoff", "state": current,
                "next_probe_in_s": max(0, int(float(state.get("next_probe_at") or 0) - now)),
                "events": events}


def _record_deprecated(state: Dict[str, Any], lane: str, vm: str, golden: str,
                       version: str, now: float, current: Any) -> Dict[str, Any]:
    events: List[Event] = []
    if golden in deprecated_blocks(state):
        return {"tripped": False, "state": current, "events": events}
    rows = [row for row in state.get("deprecated_streak") or [] if row.get("golden") == golden]
    others = [row for row in state.get("deprecated_streak") or [] if row.get("golden") != golden]
    rows.append({"vm": vm, "lane": lane, "golden": golden, "version": version, "at": now})
    rows = rows[-STREAK_KEEP:]
    if len(rows) < k_value():
        state["deprecated_streak"] = others + rows
        return {"tripped": False, "state": current, "events": events}
    vms = ",".join(str(row.get("vm") or "") for row in rows[-k_value():])
    state["deprecated_streak"] = others
    blocks = dict(deprecated_blocks(state))
    blocks[golden] = {"at": iso(now), "version": version, "streak": len(rows), "vms": vms, "lane": lane}
    state["deprecated_blocks"] = blocks
    trips = list(state.get("trips") or [])
    trips.append({"at": iso(now), "cause": "runner_version_deprecated", "golden": golden,
                  "version": version, "streak": len(rows), "vms": vms})
    state["trips"] = trips[-TRIPS_KEEP:]
    events.append(("runner_version_deprecated",
                   f"golden={golden} version={version} streak={len(rows)} vms={vms}"))
    return {"tripped": True, "state": "deprecated", "events": events}


def record(outcome: str, lane: str, vm: str, elapsed: Optional[int],
           now: Optional[float] = None, golden: str = "", version: str = "") -> Dict[str, Any]:
    now = time.time() if now is None else now
    events: List[Event] = []
    tripped = False
    with locked(strict=True) as state:
        current = state.get("state")
        probe = state.get("probe") if isinstance(state.get("probe"), dict) else None
        is_probe = bool(probe and probe.get("lane") == lane)
        if outcome == "runner_not_deprecated":
            # Only this golden's streak: a healthy golden says nothing about a stale one.
            state["deprecated_streak"] = [
                row for row in state.get("deprecated_streak") or []
                if row.get("golden") != golden]
            return {"tripped": False, "state": current, "events": events}
        if outcome == "runner_version_deprecated":
            return _record_deprecated(state, lane, vm, golden, version, now, current)
        if outcome == "connected":
            state["last_connected_at"] = iso(now)
            if current != "closed":
                opened = float(state.get("opened_at") or now)
                events.append(("runner_reachable",
                               f"open_s={int(now - opened)} lane={lane} vm={vm} probe={1 if is_probe else 0}"))
                kept = {key: state[key] for key in ("trips", "last_connected_at") if key in state}
                blocks = deprecated_blocks(state)
                streak_keep = list(state.get("deprecated_streak") or [])
                state.clear()
                state.update(closed_state())
                state.update(kept)
                state["deprecated_blocks"] = blocks
                state["deprecated_streak"] = streak_keep
            else:
                state["streak"] = []
                state["failed_probes"] = 0
            return {"tripped": False, "state": "closed", "events": events}
        row = {"vm": vm, "lane": lane, "at": now}
        if elapsed is not None:
            row["listener_s"] = elapsed
        evidence = list(state.get("evidence") or [])
        evidence.append(dict(row, at=iso(now)))
        state["evidence"] = evidence[-EVIDENCE_KEEP:]
        if current == "closed":
            streak = live_streak(state, now)
            # Lanes that failed in the same blip are one event.
            collapse = _int_env("TARTCI_RUNNER_BREAKER_COLLAPSE_SECS", COLLAPSE_SECS, 0)
            if not streak or now - float(streak[-1]["at"]) >= collapse:
                streak.append(row)
            if len(streak) > STREAK_KEEP:
                # Pin the oldest live row so the span survives any cadence.
                streak = streak[:1] + streak[-(STREAK_KEEP - 1):]
            state["streak"] = streak
            # The span runs from the oldest live failure, not the K-th newest:
            # a host that fails every 2 minutes must still trip.
            if len(streak) >= k_value() and streak[-1]["at"] - streak[0]["at"] >= span_secs():
                events.extend(_open(state, now, "streak"))
                tripped = True
        elif is_probe:
            events.append(("runner_unreachable_probe", f"result=never_connected lane={lane} vm={vm}"))
            state["failed_probes"] = int(state.get("failed_probes") or 0) + 1
            state["streak"] = list(state.get("streak") or [])[-EVIDENCE_KEEP:] + [row]
            events.extend(_open(state, now, "probe_failed"))
            tripped = True
        # A VM that was already running when the breaker opened adds evidence
        # and changes nothing else.
        return {"tripped": tripped, "state": state.get("state"), "events": events}


def cancel(lane: str, reason: str) -> Dict[str, Any]:
    events: List[Event] = []
    # Every Linux exit calls this, so a lane that holds no probe must not touch
    # the state file (or create it): look first, lock only to release a turn.
    held = read_state().get("probe")
    if not (isinstance(held, dict) and held.get("lane") == lane):
        return {"events": events}
    with locked(strict=True) as state:
        probe = state.get("probe") if isinstance(state.get("probe"), dict) else None
        if probe and probe.get("lane") == lane:
            state["probe"] = None
            events.append(("runner_unreachable_probe", f"result=cancelled lane={lane} reason={reason}"))
    return {"events": events}


def tick(pool_state: str, now: Optional[float] = None) -> Dict[str, Any]:
    """Called by a lane held at a closed admission gate. Says when to undrain."""
    now = time.time() if now is None else now
    events: List[Event] = []
    with locked(strict=True) as state:
        drain = state.get("drain") if isinstance(state.get("drain"), dict) else {}
        # Probing with the drain still the breaker's means an earlier undrain
        # did not complete: ask again. `pool undrain` clears by_breaker.
        due = (state.get("state") in ("open", "probing") and drain.get("by_breaker")
               and pool_state == "draining" and now >= float(state.get("next_probe_at") or 0))
        if not due:
            return {"action": "wait", "events": events}
        if state.get("state") == "open":
            state["state"] = "probing"
            state["probe"] = None
        events.append(("runner_unreachable_undrain",
                       f"cooldown_s={state.get('cooldown_s')} probing=1"))
        return {"action": "undrain", "events": events}


def drained(rc: int, output: str) -> Dict[str, Any]:
    with locked(strict=True) as state:
        drain = state.get("drain") if isinstance(state.get("drain"), dict) else {}
        drain["rc"] = rc
        drain["output"] = " ".join(output.split())[:300]
        if rc != 0:
            # Refused (capacity floor, a busy transition lock): the pool is
            # not the breaker's to undrain. The breaker holds lanes itself.
            drain["by_breaker"] = False
        state["drain"] = drain
    detail = f"rc={rc} output={' '.join(output.split())[:160]}"
    return {"events": [("runner_unreachable_drain", detail)]}


def operator(action: str, self_call: bool) -> Dict[str, Any]:
    events: List[Event] = []
    # `pool undrain` is the documented reset: it recovers a malformed file.
    reset = action == "undrain" and not self_call
    with locked(strict=not reset, repair=reset) as state:
        before = state.get("state")
        if action == "undrain" and self_call:
            # The breaker's own undrain at the end of a cooldown: it stays
            # probing, and the pool is no longer its drain.
            drain = state.get("drain") if isinstance(state.get("drain"), dict) else {}
            drain["by_breaker"] = False
            drain["undrained_at"] = time.time()
            state["drain"] = drain
        elif action == "undrain":
            if before != "closed" or state.get("streak"):
                events.append(("runner_breaker_reset", f"by=pool_undrain was={before}"))
            kept = {key: state[key] for key in ("trips", "last_connected_at") if key in state}
            if deprecated_blocks(state):
                events.append(("runner_breaker_reset",
                               "by=pool_undrain golden_blocks=" + ",".join(sorted(deprecated_blocks(state)))))
            state.clear()
            state.update(closed_state())
            state.update(kept)
        elif action == "on" and before == "open":
            state["state"] = "probing"
            state["probe"] = None
            state["next_probe_at"] = time.time()
            events.append(("runner_breaker_reset", "by=pool_on was=open now=probing"))
        elif action in ("drain", "off") and not self_call:
            drain = state.get("drain") if isinstance(state.get("drain"), dict) else {}
            if drain.get("by_breaker"):
                drain["by_breaker"] = False
                state["drain"] = drain
        return {"was": before, "state": state.get("state"), "events": events}


def status() -> Dict[str, Any]:
    if not enabled():
        return {"enabled": False, "state": "closed"}
    state = read_state(strict=True)
    now = time.time()
    out: Dict[str, Any] = {
        "enabled": True,
        "state": state.get("state"),
        "streak": len(live_streak(state, now)),
        "deprecated_streak": len(state.get("deprecated_streak") or []),
        "deprecated_blocks": deprecated_blocks(state),
        "k": k_value(),
        "span_s": span_secs(),
        "claims_withheld": claims_withheld(state),
        "last_connected_at": state.get("last_connected_at"),
        "evidence": list(state.get("evidence") or [])[-k_value():],
    }
    if state.get("state") != "closed":
        out["reason"] = "runner_unreachable"
        out["opened_at"] = iso(float(state.get("opened_at") or now))
        out["cooldown_s"] = state.get("cooldown_s")
        out["next_probe_in_s"] = max(0, int(float(state.get("next_probe_at") or 0) - now))
        out["failed_probes"] = int(state.get("failed_probes") or 0)
        probe = state.get("probe")
        out["probe_lane"] = probe.get("lane") if isinstance(probe, dict) else None
        drain = state.get("drain") if isinstance(state.get("drain"), dict) else {}
        out["drain"] = {"rc": drain.get("rc"), "by_breaker": bool(drain.get("by_breaker")),
                        "output": drain.get("output")}
    if state.get("trips"):
        out["last_trip"] = state["trips"][-1]
    return out


def _blocks_text(value: Dict[str, Any]) -> str:
    return "; ".join(
        f"golden={golden} version={info.get('version')} since {info.get('at')}"
        for golden, info in sorted((value.get("deprecated_blocks") or {}).items()))


def human(value: Dict[str, Any]) -> str:
    if not value.get("enabled"):
        return "runner breaker: off"
    blocks = _blocks_text(value)
    suffix = (f"; runner_version_deprecated, no VM boots for: {blocks}. Explicit reset required"
              if blocks else "")
    if value.get("state") == "closed":
        tail = f" (unconnected streak {value['streak']}/{value['k']}; claims withheld)" \
            if value.get("streak") else ""
        return f"runner breaker: closed{tail}{suffix}"
    vms = ", ".join(str(row.get("vm")) for row in value.get("evidence") or [])
    return (f"runner breaker: {value['state'].upper()} ({value['reason']} since "
            f"{value.get('opened_at')}; next probe in {value.get('next_probe_in_s')}s; "
            f"failed probes {value.get('failed_probes')}; drain rc={value.get('drain', {}).get('rc')}; "
            f"never connected: {vms}). Reset: tartci pool undrain{suffix}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="runner_breaker")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("check")
    p.add_argument("--lane", required=True)
    p.add_argument("--golden", default="")
    p.add_argument("--floor-key", default="")
    p = sub.add_parser("blocked")
    p.add_argument("--golden", required=True)
    p = sub.add_parser("record")
    p.add_argument("--outcome", required=True,
                   choices=("connected", "never_connected", "runner_version_deprecated",
                            "runner_not_deprecated"))
    p.add_argument("--lane", required=True)
    p.add_argument("--vm", default="")
    p.add_argument("--elapsed", type=int, default=None)
    p.add_argument("--golden", default="")
    p.add_argument("--version", default="")
    p = sub.add_parser("cancel")
    p.add_argument("--lane", required=True)
    p.add_argument("--reason", default="pre_launch")
    p = sub.add_parser("tick")
    p.add_argument("--pool-state", required=True)
    p = sub.add_parser("drained")
    p.add_argument("--rc", type=int, required=True)
    p.add_argument("--output", default="")
    p = sub.add_parser("operator")
    p.add_argument("--action", required=True, choices=("on", "off", "drain", "undrain"))
    p.add_argument("--self", dest="self_call", action="store_true")
    p = sub.add_parser("status")
    p.add_argument("--json", action="store_true")
    sub.add_parser("validate")
    args = parser.parse_args(argv)
    if args.command == "validate":
        return validate()
    if args.command == "status":
        try:
            value = status()
        except (OSError, ValueError) as exc:
            print(f"invalid: {breaker_path()} cannot be read ({exc.__class__.__name__})")
            return 2
        print(json.dumps(value, sort_keys=True) if args.json else human(value))
        return 0
    if not enabled():
        if args.command == "blocked":
            return 3  # a disabled breaker never holds a golden
        print(json.dumps({"action": "boot", "events": []}))
        return 0
    if args.command == "blocked":
        return blocked(args.golden)
    if args.command == "check":
        result = check(args.lane, golden=args.golden, floor_key=args.floor_key)
    elif args.command == "record":
        result = record(args.outcome, args.lane, args.vm, args.elapsed,
                        golden=args.golden, version=args.version)
    elif args.command == "cancel":
        result = cancel(args.lane, args.reason)
    elif args.command == "tick":
        result = tick(args.pool_state)
    elif args.command == "drained":
        result = drained(args.rc, args.output)
    else:
        result = operator(args.action, args.self_call)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
