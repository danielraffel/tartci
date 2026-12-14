"""Heartbeat phases emitted by the isolated Linux lane.

Keep this vocabulary in Python so readers and tests can import the same
classification.  The writer is shell, therefore the Linux lane test also
checks every ``linux_heartbeat`` call against this table.
"""

from __future__ import annotations

IDLE = "idle"
BUSY = "busy"
TERMINAL = "terminal"

LINUX_HEARTBEAT_PHASES = {
    "waiting": IDLE,
    # The lane is deliberately stopped by pool drain; no job or VM is owned.
    "pool-off": IDLE,
    # The supervisor is alive but refusing to scan until it self-restarts.
    "scan-blind": BUSY,
    # A queued job is waiting for host admission; no job is running yet.
    "waiting-lease": BUSY,
    # A job owns a VM; the supervisor refreshes this while the job runs.
    "job-active": BUSY,
    # No VM exists while the pinned Actions Runner retirement backoff runs.
    "runner-version-deprecated": IDLE,
}


def classify(phase: str) -> str | None:
    """Return the class for a Linux phase, or ``None`` when unknown."""
    return LINUX_HEARTBEAT_PHASES.get(phase)

