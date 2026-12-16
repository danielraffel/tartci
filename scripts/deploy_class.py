"""Deploy class of a merged tartci commit, for self-update's heavy-queue wait.

A host defers its update drain while its gate queue is heavy, for up to
`queue_heavy_max_defer_seconds` (3 h). That wait protects gate throughput: a
drain idles the host's slots while jobs queue. It cannot tell a change that
fixes the queue from one that does not, so on 2026-12-06 the Pulp slot reserve
(#1536) waited out the same backlog it was merged to relieve.

A commit is `capacity` for a host when every path it changes is one of:

- this host's checked-in profile (`profiles/<name>-macos-fleet.toml`), and at
  least one change is there, in a scheduler script or in the admission code
  below;
- the shared slot scheduler scripts (CAPACITY_SCRIPTS);
- the lease admission code (ADMISSION_PATHS): the VM lease helper every lane
  calls before it boots a guest, the lease broker and the fair-share rule.
  They decide whether a lane takes or refuses the job it picked up, so a fix
  there is the kind of change a heavy queue waits for. On 2026-12-16 the
  merge-group lease class (#1934) was ordinary and waited the 3 h bound in the
  backlog it was merged to relieve;
- riders that change nothing a host runs: another host's profile, the
  generated `fleet/advertised-labels.json`, `scripts/test_*.py`, `docs/`.

Anything else (orchestration, the installer, the launcher) makes the commit
ordinary, so a capacity fix carried beside other code waits the full bound.
The class comes from the diff, not from a commit trailer: a trailer is
self-certified by the author and lives on the PR's commits rather than on
main's first-parent merge commit, and it cannot say which host a change is
for. A misclassification can only shorten a wait the soak and the green-checks
rule still gate; it never skips the drain, the wait for in-flight jobs or the
one-host-at-a-time turn.

The scheduler scripts are not inert: the lane renderer and self-update
import them, so a bad change there runs in the host's own update. That is
acceptable because this class only moves the drain earlier. The admission
code runs on every lease, so a bad change there can refuse jobs; it gets the
same soak, green checks, validate, install and rollback as any commit, and
the provider's runner (`runner.sh`) stays ordinary because nearly every
runner change would otherwise qualify. The changed
script still has to pass the soak, green checks on main and the target's
validate and install before any host runs it, and a failed install rolls
back as for any other commit.

On a sealed host the target's own orchestrator (and so the target's copy of
this module) classifies the range, so a commit can change how it is itself
classified. The bound is read from the INSTALLED profile, so no commit can
turn the fast path on for itself.

The shorter bound is `[self_update] capacity_max_defer_seconds` in the
host's profile: 0 (off) by default, otherwise at least MIN_SECONDS. A host
takes at most one capacity fast-path drain per heavy-queue window
(fleet_self_update), so a stream of profile commits cannot keep it draining.
"""

from __future__ import annotations

from typing import Any, Iterable, List, Optional

TABLE = "self_update"
KEY = "capacity_max_defer_seconds"
CAPACITY_SCRIPTS = frozenset({
    "scripts/slot_priority.py",
    "scripts/slot_demand.py",
    "scripts/queue_scan.py",
})
ADMISSION_PATHS = frozenset({
    "providers/common/vm-lease.lib.sh",
    "scripts/leases.py",
    "scripts/fair_share.py",
})
RIDERS = frozenset({"fleet/advertised-labels.json"})
# The smallest bound a profile may set. Any edit to the host's own profile is
# capacity-class, so a tiny bound would drain for every soaked profile commit.
MIN_SECONDS = 1800


def _is_profile(path: str) -> bool:
    name = path[len("profiles/"):] if path.startswith("profiles/") else ""
    return bool(name) and "/" not in name and name.endswith("-macos-fleet.toml")


def _is_rider(path: str) -> bool:
    if path in RIDERS or path.startswith("docs/") or _is_profile(path):
        return True
    name = path[len("scripts/"):] if path.startswith("scripts/") else ""
    return "/" not in name and name.startswith("test_") and name.endswith(".py")


def is_capacity(paths: Iterable[str], host_profile: Optional[str]) -> bool:
    """Whether a commit changing `paths` is a capacity change for the host
    whose checked-in profile is `host_profile` (relative to the tartci root;
    None when the profile comes from another fleet source)."""
    hit = False
    seen = False
    for path in (p.strip() for p in paths):
        if not path:
            continue
        seen = True
        if (path in CAPACITY_SCRIPTS or path in ADMISSION_PATHS
                or (host_profile is not None and path == host_profile)):
            hit = True
        elif not _is_rider(path):
            return False
    return seen and hit


def validate_table(value: Any) -> List[str]:
    """Problems with a profile's [self_update] table; [] when valid or absent."""
    if value is None:
        return []
    if not isinstance(value, dict):
        return [f"{TABLE} must be a table"]
    problems = [f"{TABLE}: unknown keys {sorted(set(value) - {KEY})}"] if set(value) - {KEY} else []
    seconds = value.get(KEY, 0)
    if isinstance(seconds, bool) or not isinstance(seconds, int) or (
            seconds != 0 and seconds < MIN_SECONDS):
        problems.append(f"{TABLE}.{KEY} must be 0 (off) or an integer of at least "
                        f"{MIN_SECONDS} seconds")
    return problems


def max_defer_seconds(profile: Any) -> int:
    """The capacity-class bound from a parsed profile; 0 (off) when absent or
    invalid. Validation refuses an invalid value at prepare."""
    table = profile.get(TABLE) if isinstance(profile, dict) else None
    if validate_table(table) or not isinstance(table, dict):
        return 0
    return int(table.get(KEY, 0))
