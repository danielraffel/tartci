#!/usr/bin/env python3
"""A host that a failed self-update left OFF: detect it, recover it, say so.

On m3 on 2026-09-29 two self-updates in a row installed, could not `pool on`
(the signed launch helper's volume probe timed out on the Workshop volume),
rolled back, could not `pool on` again, and left the host OFF. It stayed OFF
from 08:40Z to 17:16Z. The next scheduled runs were refused by the 6 h
same-target guard before they looked at the pool at all, and the only signal
was a WARN line in the watchdog log. The cause was the volume, not the code:
the rollback failed identically, and the first run after the volume recovered
succeeded.

Three pieces, all reading the self-update agent's own records:

  status()   Is this host OFF because a self-update left it that way, and not
             because someone ran `pool off` since? `last.json` says the update
             left the host off; the pool-state file's mtime says whether the
             pool was changed after that. Unexpected OFF past
             LOUD_AFTER_SECONDS (15 min) is `loud`.
  recover()  Try `pool on` for the generation that is installed now, no more
             often than RECOVERY_BACKOFF_SECONDS. It changes no code and
             installs nothing, so the same-target guard does not apply to it.
             On success `last.json` records the recovery.
  alert()    Once per episode: a `host_off_unexpected` event and, best effort,
             a GitHub issue; on recovery a `host_off_recovered` event and the
             issue is closed.

The self-update run (before any update logic) and the launchd watchdog's
5-minute heal pass both call recover(); `pool status` and `doctor fleet`
show status() as problem `host_off_unexpected`.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

LOUD_AFTER_SECONDS = 15 * 60
RECOVERY_BACKOFF_SECONDS = 5 * 60
# `pool on` after `last.json` moves the pool-state file too; a change later
# than this after the update finished is a person's decision.
DELIBERATE_SLACK_SECONDS = 120
ISSUE_REPO = "danielraffel/tartci"


def state_dir(home: Path | None = None) -> Path:
    home = home or Path.home()
    root = os.environ.get("TARTCI_HOME") or str(home / ".tartci")
    return Path(root) / "state" / "self-update"


def pool_state_file(home: Path | None = None) -> Path:
    home = home or Path.home()
    return Path(os.environ.get("TARTCI_POOL_STATE_FILE")
                or str(home / ".config" / "tartci" / "pool-state"))


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def _ts(text: Any) -> float | None:
    try:
        return dt.datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return None


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_pool_state(path: Path) -> str:
    try:
        value = path.read_text().strip()
    except OSError:
        return "unknown"
    return value if value in ("on", "draining", "off") else "unknown"


# A host deliberately held OFF because its Tart may not run (written by
# fleet_self_update when a Tart rollback did not bring the previous Tart
# back). It still alerts every pass, but nothing turns its pool on
# automatically: an operator fixes Tart, removes this file, runs pool on.
HOLD = "tart-broken.json"


def held(sdir: Path) -> dict | None:
    """The Tart hold, when it belongs to the episode last.json records now (the
    same OFF). A hold left from an earlier episode is ignored: it must never
    suppress recovery of an unrelated OFF months later."""
    hold = _read_json(sdir / HOLD)
    last = _read_json(sdir / "last.json") or {}
    if hold is None or not last.get("host_off") or hold.get("episode") != last.get("at"):
        return None
    return hold


def status(sdir: Path, pool_file: Path, now: float | None = None,
           pool_state: str | None = None) -> dict:
    """Whether a self-update left this host OFF and nobody has touched it since."""
    now = time.time() if now is None else now
    last = _read_json(sdir / "last.json") or {}
    pool_state = pool_state or read_pool_state(pool_file)
    out: dict[str, Any] = {"unexpected": False, "loud": False, "pool_state": pool_state}
    if not last.get("host_off"):
        return out
    since = _ts(last.get("at"))
    if since is None:
        return out
    try:
        changed = pool_file.stat().st_mtime
    except OSError:
        changed = None
    if pool_state == "on":
        out["reason"] = "pool is on again"
        return out
    # A failed `pool on` of our own can rewrite the pool-state file; only a
    # change after the last write we made (or the update's own) is a person's.
    baseline = since
    record = _read_json(sdir / "recovery.json") or {}
    if record.get("since") == _iso(since) and isinstance(record.get("pool_mtime"), (int, float)):
        baseline = max(baseline, float(record["pool_mtime"]))
    if changed is not None and changed > baseline + DELIBERATE_SLACK_SECONDS:
        out["reason"] = f"pool set {pool_state} deliberately at {_iso(changed)}"
        return out
    seconds = max(0.0, now - since)
    hold = held(sdir)
    if hold is not None:
        out["held"] = str(hold.get("reason") or "Tart may not run")[:300]
    out.update(unexpected=True, loud=seconds >= LOUD_AFTER_SECONDS, since=_iso(since),
               minutes=int(seconds // 60),
               cause=str(last.get("error") or "")[:300],
               target=str(last.get("target") or "")[:12],
               detail=(("HELD OFF on purpose (Tart may not run; never turned on "
                        "automatically; see docs/runbook.md, Tart): " if hold is not None else "")
                       + f"a failed self-update left this host {pool_state.upper()} for "
                       f"{int(seconds // 60)} min (since {_iso(since)}): "
                       f"{str(last.get('error') or '')[:200]}"))
    return out


def event(sdir: Path, name: str, detail: str, fields: dict | None = None,
          now: float | None = None) -> None:
    """Append one event to the self-update event log. Never raises."""
    row = {"ts": _iso(time.time() if now is None else now), "event": name, "detail": detail}
    if fields:
        row["fields"] = fields
    try:
        sdir.mkdir(parents=True, exist_ok=True)
        with (sdir / "events.jsonl").open("a") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass


def _active_update(sdir: Path) -> bool:
    """A self-update is running right now (its marker names a live pid)."""
    marker = _read_json(sdir / "active.json")
    if not marker:
        return False
    try:
        os.kill(int(marker.get("pid")), 0)
    except (TypeError, ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    return True


def recover(sdir: Path, pool_file: Path, pool_on: Callable[[], tuple[int, str]],
            now: float | None = None, backoff: float = RECOVERY_BACKOFF_SECONDS,
            who: str = "", pool_state: str | None = None) -> dict:
    """Try `pool on` for the installed generation when the host was left OFF.

    Returns {"attempted": bool, "ok": bool | None, "reason": str}.
    """
    now = time.time() if now is None else now
    current = status(sdir, pool_file, now, pool_state=pool_state)
    if not current["unexpected"]:
        return {"attempted": False, "ok": None, "reason": current.get("reason") or "not left off"}
    if current.get("held"):
        return {"attempted": False, "ok": None,
                "reason": f"held OFF on purpose, never turned on automatically: {current['held']}"}
    if _active_update(sdir):
        return {"attempted": False, "ok": None, "reason": "a self-update is running"}
    record = _read_json(sdir / "recovery.json") or {}
    last_try = _ts(record.get("attempted_at"))
    if last_try is not None and record.get("since") == current["since"] \
            and now - last_try < backoff:
        return {"attempted": False, "ok": None,
                "reason": f"backing off: last recovery attempt {int(now - last_try)}s ago"}
    rc, text = pool_on()
    ok = rc == 0
    attempts = int(record.get("attempts", 0)) + 1 if record.get("since") == current["since"] else 1
    try:
        pool_mtime: float | None = pool_file.stat().st_mtime
    except OSError:
        pool_mtime = None
    _write_json(sdir / "recovery.json", {
        "since": current["since"], "attempted_at": _iso(now), "attempts": attempts,
        "ok": ok, "rc": rc, "detail": text[:400], "by": who, "pool_mtime": pool_mtime})
    if ok:
        last = _read_json(sdir / "last.json") or {}
        last.update(host_off=False, pool_state="on", recovered_at=_iso(now),
                    recovered_by=who or "recovery")
        _write_json(sdir / "last.json", last)
        event(sdir, "host_off_recovered",
              f"pool on succeeded after {current['minutes']} min OFF ({attempts} attempt(s), by {who})",
              {"since": current["since"], "minutes": current["minutes"], "attempts": attempts},
              now)
    else:
        event(sdir, "host_off_recovery_failed",
              f"pool on exit {rc} after {current['minutes']} min OFF: {text[:200]}",
              {"since": current["since"], "minutes": current["minutes"], "rc": rc}, now)
    return {"attempted": True, "ok": ok, "reason": text[:200], "attempts": attempts}


_WRITE_FLAGS = {"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input"}


def _is_write(args: list[str]) -> bool:
    """True for any ghapp call that could change GitHub state: anything but a
    plain `api` read, and any `api` call carrying a method or body flag."""
    if not args or args[0] != "api":
        return True
    return any(a in _WRITE_FLAGS or a.startswith(("--method=", "--field=", "--raw-field="))
               for a in args[1:])


def _under_test() -> bool:
    import sys  # noqa: PLC0415
    return _scratch_home() or "unittest" in sys.modules or "pytest" in sys.modules


def _ghapp(args: list[str], cwd: str | None) -> tuple[int, str]:
    """The one door to GitHub for every alert module. A write is refused under a
    test run or a scratch TARTCI_HOME, so a path a test forgot to stub can never
    comment on or edit a real issue (tartci #5 collected several)."""
    if _is_write(args) and _under_test():
        return 1, "refused: GitHub writes from a test run never reach GitHub"
    try:
        proc = subprocess.run(["ghapp", *args], cwd=cwd, capture_output=True, text=True,
                              timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return proc.returncode, (proc.stdout or proc.stderr).strip()


def episode_alert(path: Path, *, active: bool, resolved: bool, since: str | None,
                  raise_event: Callable[[], None], render: Callable[[], tuple[str, str]],
                  issue: Callable[[str, str], tuple[int, str]] | None = None,
                  close: Callable[[str], tuple[int, str]] | None = None,
                  issues_enabled: bool = True) -> dict:
    """Once per episode: an event and a GitHub issue while `active`; the issue
    closes and the state goes once `resolved`.

    A different `since` is a new episode, and the previous episode's issue is
    closed rather than forgotten. A failed issue open is kept as
    `issue_error` in the state at `path` and retried on the next pass; a
    failed close is kept in `stale_issues` and retried every pass, and the
    state is not removed while one remains, so no issue is ever orphaned.
    `render()` builds the issue's (title, body) only when one is opened.
    `issue(title, body)` and `close(number)` default to ghapp.
    """
    state = _read_json(path) or {}
    out = {"evented": False, "issue": state.get("issue")}
    closer = close or _close_issue

    def close_all(numbers: list[str]) -> list[str]:
        """Close each; return the ones that failed, to retry next pass."""
        failed = []
        for n in numbers:
            if close is None and not _scratch_home():
                _comment_issue(n, "Condition cleared; this incident is being closed.")
            if closer(n)[0] != 0:
                failed.append(n)
        return failed

    stale = close_all([str(n) for n in state.get("stale_issues") or []])
    if active:
        if state.get("since") != since:
            # A new episode: the previous one's issue is closed, never orphaned.
            if state.get("issue"):
                stale += close_all([str(state["issue"])])
            state = {"since": since}
        if stale:
            state["stale_issues"] = stale
        else:
            state.pop("stale_issues", None)
        if not state.get("evented"):
            raise_event()
            state["evented"] = True
            out["evented"] = True
        if not state.get("issue") and issues_enabled:
            rc, text = (issue or _open_issue)(*render())
            if rc == 0 and text.strip().isdigit():
                state["issue"] = text.strip()
                state.pop("issue_error", None)
                out["issue"] = state["issue"]
            else:
                state["issue_error"] = text[:300]
        _write_json(path, state)
    elif state.get("since") and resolved:
        if state.get("issue"):
            stale += close_all([str(state["issue"])])
        if stale:
            # The episode is over; only the closes are left to retry.
            _write_json(path, {"stale_issues": stale})
        else:
            path.unlink(missing_ok=True)
        out["closed"] = True
    elif state.get("stale_issues") is not None and stale != state.get("stale_issues"):
        if stale:
            state["stale_issues"] = stale
            _write_json(path, state)
        else:
            path.unlink(missing_ok=True)
    return out


def alert(sdir: Path, pool_file: Path, host: str, now: float | None = None,
          issue: Callable[[str, str], tuple[int, str]] | None = None,
          close: Callable[[str], tuple[int, str]] | None = None,
          immediate: bool = False) -> dict:
    """Once per episode: event + GitHub issue when loud; close it on recovery.

    `issue(title, body)` and `close(number)` default to ghapp; a failure is
    recorded in the alert state and retried on the next pass.
    """
    now = time.time() if now is None else now
    current = status(sdir, pool_file, now)
    def close_with_comment(number: str) -> tuple[int, str]:
        if close is not None:
            return close(number)
        comment = (f"Condition cleared on {host}. The self-update left the pool OFF, "
                   "and the pool is serving again.")
        rc, detail = _comment_issue(number, comment)
        if rc != 0:
            return rc, detail  # keep the issue open; the close is retried next pass
        return (close or _close_issue)(number)

    out = episode_alert(
        sdir / "host-off-alert.json", active=current["loud"] or immediate,
        resolved=not current["unexpected"], since=current.get("since"),
        raise_event=lambda: event(sdir, "host_off_unexpected", current["detail"],
                                  {"since": current["since"], "minutes": current["minutes"],
                                   "target": current.get("target")}, now),
        render=lambda: (
            f"[tartci] {host} left {'DRAINING' if current['pool_state'] == 'draining' else 'OFF'} "
            f"by a failed self-update since {current['since']}",
            f"{current['detail']}\n\nReason: the self-update could not restore pool service. "
            "Remedy: inspect the named failure, then run `tartci pool status` and "
            "`tartci pool on` after the underlying issue is repaired.\n\nThe host's launchd watchdog and self-update agent "
            "retry `pool on` every 5 min; this issue closes itself when the pool is on "
            "again. Check tartci pool status and "
            "~/.tartci/state/self-update/last.json on the host."),
        issue=issue, close=close_with_comment,
        issues_enabled=os.environ.get("TARTCI_HOST_OFF_ISSUE", "1") != "0")
    try:
        import lead_relay
        relay_state = sdir / "host-off-lead-relay.json"
        if current["loud"] or immediate:
            relay = lead_relay.page(
                relay_state, host, "self_update_halt", current["detail"], now=now)
        elif not current["unexpected"]:
            relay = lead_relay.clear(
                relay_state, host, "self_update_halt",
                f"Condition cleared on {host}. The pool is serving again.")
        else:
            relay = {"sent": False, "skipped": "below alert threshold"}
        out["lead_relay"] = relay
    except Exception as exc:  # noqa: BLE001 - relay must not affect recovery
        out["lead_relay"] = {"sent": False, "skipped": type(exc).__name__}
    out.pop("closed", None)
    return {"loud": current["loud"], **out}


# A `pool on` that failed after it had begun to load lanes leaves the pool off,
# or draining when a lane was mid-job. A self-update that ran it is covered by
# status() above; one run by a person or a script was reported nowhere, and a
# draining pool reads like a drain somebody asked for.
FAILED_ON = "pool-on-failed.json"


def record_failed_on(sdir: Path, pool_file: Path, now: float | None = None,
                     since: str = "") -> None:
    """Note that `pool on` just failed. The pool-state mtime ties the note to
    the state it left: any later transition, by anyone, ends the episode.
    `since` is the episode this `pool on` tried to end, read before it wrote
    the pool state: retries must not keep the host from ever being reported."""
    now = time.time() if now is None else now
    _write_json(sdir / FAILED_ON, {
        "since": since if _ts(since) is not None else _iso(now),
        "pool_state": read_pool_state(pool_file), "pool_mtime": pool_file.stat().st_mtime})


def failed_on(sdir: Path, pool_file: Path) -> dict | None:
    """The failed `pool on` this host's pool state still comes from, or None."""
    record = _read_json(sdir / FAILED_ON)
    if record is None or _ts(record.get("since")) is None:
        return None
    try:
        changed = pool_file.stat().st_mtime
    except OSError:
        return None
    state = read_pool_state(pool_file)
    if state == "on" or changed != record.get("pool_mtime"):
        return None
    return {"since": str(record["since"]), "pool_state": state}


def failed_on_alert(sdir: Path, pool_file: Path, host: str, now: float | None = None,
                    issue: Callable[[str, str], tuple[int, str]] | None = None,
                    close: Callable[[str], tuple[int, str]] | None = None) -> str | None:
    """Once per episode, an event and an issue for a host that a failed `pool on`
    left out of service for LOUD_AFTER_SECONDS. Returns the watchdog's WARN
    line while that lasts. It never changes the pool. A host a self-update left
    out, or one updating now, belongs to status() and the update.
    """
    now = time.time() if now is None else now
    record = failed_on(sdir, pool_file)
    elsewhere = bool(status(sdir, pool_file, now)["unexpected"])
    seconds = max(0.0, now - (_ts(record["since"]) or now)) if record else 0.0
    # A running update keeps this quiet but resolves nothing: the host is still
    # out, and an update that changes the pool ends the episode by itself.
    active = record is not None and not elsewhere and not _active_update(sdir) \
        and seconds >= LOUD_AFTER_SECONDS
    since = record["since"] if record else None
    detail = "" if record is None else (
        f"`tartci pool on` failed on {host} and left the pool {record['pool_state']} for "
        f"{int(seconds // 60)} min (since {since}); the host takes no new jobs")
    episode_alert(
        sdir / "pool-on-failed-alert.json", active=active,
        resolved=record is None or elsewhere, since=since,
        raise_event=lambda: event(sdir, "pool_on_failed_left_out", detail,
                                  {"since": since, "minutes": int(seconds // 60)}, now),
        render=lambda: (
            f"[tartci] {host} out of service since a failed pool on at {since}",
            f"{detail}.\n\nNothing turns it on by itself. On the host, `tartci pool status` "
            "shows the pool and `tartci pool on` names the runner that does not load. If the "
            "pool is draining, `tartci pool undrain` puts back the lanes that stayed loaded. "
            "The issue closes itself when the pool changes state again."),
        issue=issue, close=close,
        issues_enabled=os.environ.get("TARTCI_HOST_OFF_ISSUE", "1") != "0")
    return detail if active else None


def _update_checkout() -> str | None:
    checkout = Path.home() / ".local" / "share" / "tartci" / "update-checkout"
    return str(checkout) if (checkout / ".git").exists() else None


def _scratch_home() -> bool:
    """True when TARTCI_HOME is under the temp dir, which is how every test runs.

    A starvation test once reached the real API from a developer machine and
    opened tartci issue #326. Issues are only ever written for a real host's
    state, whatever a test forgets to stub.
    """
    home = os.environ.get("TARTCI_HOME") or str(Path.home() / ".tartci")
    scratch = os.path.realpath(tempfile.gettempdir())
    return os.path.realpath(home).startswith(scratch + os.sep)


def _open_issue(title: str, body: str) -> tuple[int, str]:
    if _scratch_home():
        return 1, "refused: issue writes from a scratch TARTCI_HOME (a test run) never reach GitHub"
    # ghapp derives repository provenance from the working directory, so it
    # runs inside the tartci checkout the self-update agent keeps.
    return _ghapp(["api", "-X", "POST", f"repos/{ISSUE_REPO}/issues", "-f", f"title={title}",
                   "-f", f"body={body}", "--jq", ".number"], _update_checkout())


def _patch_issue_body(number: str, body: str) -> tuple[int, str]:
    """Rewrite an issue's body, as when its incident marker gains fixed_at."""
    if _scratch_home():
        return 1, "refused: issue writes from a scratch TARTCI_HOME (a test run) never reach GitHub"
    return _ghapp(["api", "-X", "PATCH", f"repos/{ISSUE_REPO}/issues/{number}",
                   "-f", f"body={body}", "--jq", ".number"], _update_checkout())


def _comment_issue(number: str, body: str) -> tuple[int, str]:
    if _scratch_home():
        return 1, "refused: issue writes from a scratch TARTCI_HOME (a test run) never reach GitHub"
    return _ghapp(["api", "-X", "POST", f"repos/{ISSUE_REPO}/issues/{number}/comments",
                   "-f", f"body={body}", "--jq", ".id"], _update_checkout())


def _close_issue(number: str) -> tuple[int, str]:
    if _scratch_home():
        return 1, "refused: issue writes from a scratch TARTCI_HOME (a test run) never reach GitHub"
    return _ghapp(["api", "-X", "PATCH", f"repos/{ISSUE_REPO}/issues/{number}",
                   "-f", "state=closed", "--jq", ".state"], _update_checkout())


if __name__ == "__main__":
    if sys.argv[1:] == ["failed-on-since"]:
        print((failed_on(state_dir(), pool_state_file()) or {}).get("since", ""))
    elif sys.argv[1:2] == ["record-failed-on"] and len(sys.argv) <= 3:
        record_failed_on(state_dir(), pool_state_file(), since="".join(sys.argv[2:]))
    else:
        sys.exit("usage: host_off.py failed-on-since | record-failed-on [SINCE]")
