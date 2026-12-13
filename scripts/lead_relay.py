#!/usr/bin/env python3
"""Send human-required tartci alarms to the host's configured lead relay."""
from __future__ import annotations

import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Callable, Sequence

REPEAT_SECONDS = 24 * 60 * 60


def command() -> list[str] | None:
    """Return the configured notifier command, or None when paging is off."""
    raw = os.environ.get("TARTCI_LEAD_RELAY_COMMAND", "").strip()
    if not raw:
        return None
    try:
        parts = shlex.split(raw)
    except ValueError:
        return None
    return parts or None


def page(state: Path, host: str, alarm_class: str, text: str, *, now: float | None = None,
         send: Callable[[Sequence[str], str], tuple[int, str]] | None = None) -> dict:
    """Page once per host/class, then at most once every 24 hours while open."""
    import json

    now = time.time() if now is None else now
    key = f"{host}:{alarm_class}"
    try:
        saved = json.loads(state.read_text()) if state.exists() else {}
    except (OSError, ValueError):
        saved = {}
    if saved.get("key") == key and isinstance(saved.get("sent_at"), (int, float)) \
            and now - float(saved["sent_at"]) < REPEAT_SECONDS:
        return {"sent": False, "skipped": "daily limit"}
    argv = command()
    if argv is None:
        return {"sent": False, "skipped": "disabled"}
    state.parent.mkdir(parents=True, exist_ok=True)
    runner = send or _send
    rc, detail = runner(argv, text)
    if rc != 0:
        return {"sent": False, "skipped": "send failed", "detail": detail[:200]}
    state.write_text(json.dumps({"key": key, "sent_at": now, "text": text[:500]}) + "\n")
    return {"sent": True, "detail": detail[:200]}


def clear(state: Path, host: str, alarm_class: str, text: str, *,
          send: Callable[[Sequence[str], str], tuple[int, str]] | None = None) -> dict:
    """Tell the lead that an open alarm cleared and remove its relay receipt."""
    import json

    try:
        saved = json.loads(state.read_text())
    except (OSError, ValueError):
        return {"sent": False, "skipped": "no open page"}
    if saved.get("key") != f"{host}:{alarm_class}":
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
