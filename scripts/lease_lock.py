#!/usr/bin/env python3
"""The lease store's flock, taken with a time limit and a named holder.

A holder that is stopped (SIGSTOP) keeps its flock for as long as it stays
stopped, and every lease command used to wait behind it without limit. The
wait is now bounded, and the refusal names who holds the lock. The lock is
never broken or skipped: two writers would be worse than waiting.
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import subprocess
import sys
import time
from typing import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - tartci hosts are POSIX
    fcntl = None

READ_SECS = 10.0  # status and other reads, heartbeat, journal
WRITE_SECS = 30.0  # a lost release or waiter write costs more than a late one
GUARDIAN_SECS = 120.0  # records about a disk writer that is running or just ran

_own_start: tuple[int, str] = (0, "")


class LockTimeout(TimeoutError):
    """The lock was not obtained in time. Nothing was read or written."""


def lock_secs(default: float) -> float:
    """`default`, unless TARTCI_LEASE_LOCK_SECS overrides every limit."""
    try:
        return max(0.0, float(os.environ["TARTCI_LEASE_LOCK_SECS"]))
    except (KeyError, ValueError):
        return default


def holder_file(lock_path: pathlib.Path) -> pathlib.Path:
    return lock_path.with_name(lock_path.name + ".holder")


def _ps(pid: int, field: str) -> str:
    env = dict(os.environ, LC_ALL="C", LANG="C")
    env.pop("TZ", None)
    try:
        proc = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", f"{field}="],
            text=True, capture_output=True, check=False, env=env, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return " ".join(proc.stdout.split())


def _start_of_self() -> str:
    """Read once per process, and before the lock is taken, not under it."""
    global _own_start
    if _own_start[0] != os.getpid():
        _own_start = (os.getpid(), _ps(os.getpid(), "lstart"))
    return _own_start[1]


def _note_holder(lock_path: pathlib.Path, started: str) -> None:
    """Best effort: failing to name the holder must never fail the holder."""
    row = {
        "pid": os.getpid(),
        "command": " ".join(sys.argv)[:200],
        "process_start_time": started,
        "locked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    path = holder_file(lock_path)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with contextlib.suppress(OSError):
        tmp.write_text(json.dumps(row) + "\n", encoding="utf-8")
        tmp.replace(path)


def describe_holder(lock_path: pathlib.Path) -> str:
    try:
        row = json.loads(holder_file(lock_path).read_text(encoding="utf-8"))
        pid = int(row["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return "The holder did not record itself; `lsof` on the lock file names it."
    started = str(row.get("process_start_time") or "")
    now_started, state = _ps(pid, "lstart"), _ps(pid, "stat")
    if not state or (started and now_started != started):
        return (f"The last recorded holder (pid {pid}) is gone; "
                "`lsof` on the lock file names the current one.")
    text = (f"Held by pid {pid} ({row.get('command')}), started {started or 'unknown'}, "
            f"locked at {row.get('locked_at')}.")
    if state.startswith("T"):
        text += f" That process is stopped (SIGSTOP); `kill -CONT {pid}` resumes it."
    return text


@contextlib.contextmanager
def held(lock_path: pathlib.Path, timeout: float) -> Iterator[None]:
    """Hold the exclusive flock on `lock_path`, or raise LockTimeout.

    `timeout` 0 is one try, for a caller that simply skips its work when busy.
    """
    started = _start_of_self()
    with lock_path.open("a+", encoding="utf-8") as handle:
        deadline = time.monotonic() + max(0.0, timeout)
        pause = 0.01
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                left = deadline - time.monotonic()
                if left <= 0:
                    why = describe_holder(lock_path) if timeout > 0 else "busy"
                    raise LockTimeout(
                        f"lease lock {lock_path} not obtained in {timeout:.0f}s. {why}"
                    ) from None
                time.sleep(min(pause, left))
                pause = min(pause * 2, 0.2)
        _note_holder(lock_path, started)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                holder_file(lock_path).unlink()
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
