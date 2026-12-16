#!/usr/bin/env python3
"""Send human-required tartci alarms to the host's configured lead relay."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Callable, Sequence

REPEAT_SECONDS = 24 * 60 * 60


def command() -> list[str] | None:
    """Return the configured notifier command, or None when paging is off.

    TARTCI_LEAD_RELAY_COMMAND wins when it is set (an empty value turns the
    relay off); unset, the installed fleet profile's `[host] lead_relay_command`
    is used. Neither set means no relay.
    """
    if "TARTCI_LEAD_RELAY_COMMAND" in os.environ:
        raw = os.environ["TARTCI_LEAD_RELAY_COMMAND"].strip()
    else:
        try:
            import host_profile
            raw = (host_profile.lead_relay_command_setting() or "").strip()
        except Exception:  # noqa: BLE001 - an unreadable profile must never break paging
            raw = ""
    if not raw:
        return None
    try:
        parts = shlex.split(raw)
    except ValueError:
        return None
    return parts or None


@contextlib.contextmanager
def _locked(state: Path):
    """Serialize every page/clear transition of one receipt across processes."""
    state.parent.mkdir(parents=True, exist_ok=True)
    with open(state.with_name(state.name + ".lock"), "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _write(state: Path, receipt: dict) -> None:
    tmp = state.with_name(state.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(receipt) + "\n")
    os.replace(tmp, state)


def page(state: Path, host: str, alarm_class: str, text: str, *, now: float | None = None,
         send: Callable[[Sequence[str], str], tuple[int, str]] | None = None,
         repeat_seconds: float = REPEAT_SECONDS) -> dict:
    """Page once per host/class, then at most once every `repeat_seconds`
    (24 hours unless the caller says otherwise) while open."""
    with _locked(state):
        return _page_locked(state, host, alarm_class, text, now=now, send=send,
                            repeat_seconds=repeat_seconds)


def _page_locked(state: Path, host: str, alarm_class: str, text: str, *, now: float | None,
                 send: Callable[[Sequence[str], str], tuple[int, str]] | None,
                 repeat_seconds: float = REPEAT_SECONDS) -> dict:
    now = time.time() if now is None else now
    key = f"{host}:{alarm_class}"
    try:
        saved = json.loads(state.read_text()) if state.exists() else {}
    except (OSError, ValueError):
        saved = {}
    if saved.get("key") == key:
        last = [float(saved[k]) for k in ("sent_at", "failed_at")
                if isinstance(saved.get(k), (int, float))]
        if last and now - max(last) < repeat_seconds:
            return {"sent": False, "skipped": "daily limit"}
    argv = command()
    if argv is None:
        return {"sent": False, "skipped": "disabled"}
    state.parent.mkdir(parents=True, exist_ok=True)
    runner = send or _send
    # Claim the daily fuse before sending, so a crash after a successful send
    # (or an overlapping pass) cannot page twice; a success replaces the claim.
    receipt = {"key": key, "failed_at": now, "text": text[:500]}
    if saved.get("key") == key and isinstance(saved.get("sent_at"), (int, float)):
        receipt["sent_at"] = saved["sent_at"]
    _write(state, receipt)
    rc, detail = runner(argv, text)
    if rc != 0:
        return {"sent": False, "skipped": "send failed", "detail": detail[:200]}
    _write(state, {"key": key, "sent_at": now, "text": text[:500]})
    return {"sent": True, "detail": detail[:200]}


def clear(state: Path, host: str, alarm_class: str, text: str, *,
          send: Callable[[Sequence[str], str], tuple[int, str]] | None = None) -> dict:
    """Tell the lead that an open alarm cleared and remove its relay receipt."""
    with _locked(state):
        return _clear_locked(state, host, alarm_class, text, send=send)


def _clear_locked(state: Path, host: str, alarm_class: str, text: str, *,
                  send: Callable[[Sequence[str], str], tuple[int, str]] | None) -> dict:
    try:
        saved = json.loads(state.read_text())
    except (OSError, ValueError):
        return {"sent": False, "skipped": "no open page"}
    if saved.get("key") != f"{host}:{alarm_class}" \
            or not isinstance(saved.get("sent_at"), (int, float)):
        return {"sent": False, "skipped": "no open page"}
    argv = command()
    if argv is None:
        return {"sent": False, "skipped": "disabled"}
    rc, detail = (send or _send)(argv, text)
    if rc != 0:
        return {"sent": False, "skipped": "send failed", "detail": detail[:200]}
    state.unlink(missing_ok=True)
    return {"sent": True, "detail": detail[:200]}


def _send(argv: Sequence[str], text: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(argv, input=text, text=True, capture_output=True,
                              timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return proc.returncode, (proc.stdout or proc.stderr).strip()
