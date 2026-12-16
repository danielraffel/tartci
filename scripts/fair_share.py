#!/usr/bin/env python3
"""Fair share between repositories for the next macOS VM on one host.

Every VM lane leases at the priority its repository was given: Pulp's required
gate derives 100 (PR head) or 110 (merge group), Vellum leases at "vm" (60).
Admission and waiter ranking both follow that priority, so while Pulp has a
steady queue its lanes take every VM a host can run, and a lower-priority
repository waits for as long as that queue lasts. On 2026-11-10 Vellum's
"Locked macOS GPU proof" waited four hours on four hosts this way.

With `[leases] fair_share_after_secs = N` (0, the default, turns it off) a VM
lane that has had queued work it could not place for N seconds is *starved*,
and a starved lane is ranked ahead of the other repositories on its host:

  * its lease is admitted at gate priority, against the host budget the gate
    lanes use rather than the non-gate share, so it can take the cores a
    finishing gate VM frees;
  * a lane of ANOTHER repository that would take the capacity the starved lane
    needs (its cores and memory, or the last free VM slot) yields to it, at
    lease_fit (before it scans or asks Shipyard) and at acquire;
  * among starved lanes of different repositories, the one starved longest
    goes first.

Nothing changes within a repository: Pulp's merge-group-above-PR order, the
priorities lanes lease at and rank_vm_waiters all stay as they are. A lane is
promoted only while another repository holds or waits for a VM on the host,
so a lane alone on a host is admitted exactly as before. The clock starts at
the older of two moments: when the lane first saw queued work it could not
place, and when its oldest matching queued job was created (read from the
slot-demand detail file its scan already writes; no GitHub call). The lane's
own part resets when it is granted a VM or sees its queue empty, but the job
age carries across a grant: a lane granted one VM while its backlog is still
older than N stays starved for the next one, instead of waiting N again
(m5studio, 2026-11-11: one Vellum VM per 30 minutes while a merge-group job
waited over an hour). Every rule here is work-conserving: a starved lane that
could not fit anyway blocks nobody.

A lane never yields under fair share while its own queue holds the queue
head: a merge_group job (every merge-queue entry behind it waits on it) or one
of its configured short jobs, of any class (Vellum, 2026-11-30: a 1.5-minute
merge-group sterile-consumer job queued 25 minutes while its lane gave the
host's next VM to Forge). The lane still yields for pull-request work. Release
ranking and slot priority are unchanged; only this yield is skipped, and the
lane logs `fair_share_yield_skipped`. `[leases]
fair_share_hold_queue_head = false` (or TARTCI_FAIR_SHARE_HOLD_QUEUE_HEAD=0)
restores the old yield.

A lane yields only to a waiter its own acquire would admit (as_waiter_lease
ranks it at the priority promoted_priority would give it, not at gate
priority regardless), and a yield the waiter leaves unclaimed for
`[leases] fair_share_claim_secs` (default 300, 0 off) lapses for one window
(yield_lapsed), so a waiter that cannot start never idles a VM slot for long.

CLI: `fair_share.py oldest-queued <detail-file>` prints the oldest queued
job's created_at as epoch seconds, or nothing when the file is missing,
stale or names no job. `fair_share.py hold-reason <detail-file>...` prints
why the lane must not yield (`merge_group_demand`, `short_job_demand`),
`none`, or `unknown` when no file is fresh.
"""
from __future__ import annotations

import sys
import time
from typing import Any, Dict, List, Optional

DEFAULT_AFTER_SECS = 0
MIN_AFTER_SECS = 300
MAX_AFTER_SECS = 14400


def is_vm_kind(value: Any) -> bool:
    return str(value or "").endswith("-vm")


# Only a macOS guest holds one of Apple's two VM slots (leases.py
# MACOS_GUEST_KIND). A Linux or Windows VM takes cores, not a slot, so it never
# counts toward slot contention or the slot cap.
MACOS_SLOT_KIND = "tart-macos-vm"


def holds_macos_slot(value: Any) -> bool:
    return str(value or "") == MACOS_SLOT_KIND


def enabled(cfg: Dict[str, Any]) -> bool:
    return int(cfg.get("fair_share_after_secs", 0) or 0) > 0


def demand_since(raw: Any) -> int:
    """A lane's demand clock as epoch seconds; 0 when absent or malformed."""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def starved(cfg: Dict[str, Any], since: Any, now: Optional[float] = None) -> bool:
    after = int(cfg.get("fair_share_after_secs", 0) or 0)
    since = demand_since(since)
    if after <= 0 or since <= 0:
        return False
    now = time.time() if now is None else now
    return now - since >= after


def other_repo(a: Any, b: Any) -> bool:
    """Both repositories are known and differ. Unknown never counts as other."""
    return bool(a) and bool(b) and str(a) != str(b)


def contended(
    repo: str, active: List[Dict[str, Any]], waiters: List[Dict[str, Any]]
) -> bool:
    """Another repository holds a VM lease or waits for one on this host."""
    rows = [row for row in active if holds_macos_slot(row.get("command_kind"))]
    rows += [row for row in waiters if holds_macos_slot(row.get("command_kind"))]
    return any(other_repo(row.get("repo"), repo) for row in rows)


def share_limit(vm_slot_cap: int) -> int:
    """VM slots a lane may hold through fair share: half the host's, at least 1.

    0 when the cap is unknown (the caller passed none): no limit is applied.
    """
    return max(1, vm_slot_cap // 2) if vm_slot_cap > 0 else 0


def within_share(repo: str, active: List[Dict[str, Any]], vm_slot_cap: int) -> bool:
    """`repo` holds fewer VMs on this host than its fair share.

    Fair share must not move starvation onto the other repository (Pulp's
    required gate): a repository that already holds half the host's VM slots
    waits like any other lane, however old its backlog.
    """
    limit = share_limit(vm_slot_cap)
    if limit == 0:
        return True
    held = sum(1 for row in active
               if is_vm_kind(row.get("command_kind")) and str(row.get("repo") or "") == repo)
    return held < limit


def promoted_priority(
    cfg: Dict[str, Any],
    priority: int,
    *,
    repo: str,
    since: Any,
    active: List[Dict[str, Any]],
    waiters: List[Dict[str, Any]],
    now: Optional[float] = None,
    vm_slot_cap: int = 0,
) -> int:
    """The priority a VM lease is admitted at: gate priority when starved,
    contended and within its share of the host's VM slots, else unchanged."""
    if not enabled(cfg) or not starved(cfg, since, now):
        return priority
    if not contended(repo, active, waiters):
        return priority
    if not within_share(repo, active, vm_slot_cap):
        return priority
    return max(priority, int(cfg["gate_priority"]))


def starved_rivals(
    cfg: Dict[str, Any],
    waiters: List[Dict[str, Any]],
    *,
    repo: str,
    since: Any,
    self_waiter_id: str = "",
    now: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Live VM waiters of other repositories this request must yield to.

    A waiter outranks the request when it is starved and the request is not,
    or when both are starved and it has been starved longer. Oldest first.
    """
    if not enabled(cfg) or not repo:
        return []
    now = time.time() if now is None else now
    mine = demand_since(since) if starved(cfg, since, now) else 0
    rivals = []
    for waiter in waiters:
        if self_waiter_id and str(waiter.get("id")) == self_waiter_id:
            continue
        if not is_vm_kind(waiter.get("command_kind")):
            continue
        if not other_repo(waiter.get("repo"), repo):
            continue
        theirs = demand_since(waiter.get("demand_since"))
        if not starved(cfg, theirs, now):
            continue
        if mine and theirs >= mine:
            continue
        rivals.append(waiter)
    return sorted(rivals, key=lambda row: (demand_since(row.get("demand_since")),
                                           str(row.get("id") or "")))


def vm_slot_taken(
    active: List[Dict[str, Any]], rivals_ahead: int, vm_slot_cap: int
) -> bool:
    """This request would take a VM slot one of `rivals_ahead` needs."""
    if vm_slot_cap <= 0 or rivals_ahead <= 0:
        return False
    running = sum(1 for row in active if holds_macos_slot(row.get("command_kind")))
    return vm_slot_cap - running <= rivals_ahead


def as_waiter_lease(
    cfg: Dict[str, Any],
    waiter: Dict[str, Any],
    *,
    active: List[Dict[str, Any]],
    waiters: List[Dict[str, Any]],
    vm_slot_cap: int = 0,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """The lease a starved waiter's own acquire would ask for.

    Its priority is the one acquire would give it (promoted_priority on the
    same host), not gate priority unconditionally: a waiter that acquire would
    hold to the non-gate budget must not be ranked as if it could use the gate
    reserve, or a lane yields to a waiter that is then refused, and the VM slot
    sits idle while both wait.
    """
    priority = promoted_priority(
        cfg, int(waiter.get("priority") or 0), repo=str(waiter.get("repo") or ""),
        since=waiter.get("demand_since"), active=active, waiters=waiters,
        now=now, vm_slot_cap=vm_slot_cap,
    )
    return {
        "id": str(waiter.get("id") or ""),
        "lease_size_cores": int(waiter.get("lease_size_cores") or 0),
        "lease_size_mem_mb": int(waiter.get("lease_size_mem_mb") or 0),
        "priority": priority,
        "command_kind": waiter.get("command_kind"),
        "repo": waiter.get("repo"),
    }


# A yield must be claimed. The first time a lane yields to a starved waiter the
# store stamps the waiter with YIELD_STAMP_KEY. If the waiter still has not
# taken a VM `fair_share_claim_secs` later, while it fits, something the store
# cannot see is stopping it (its lane is admitted under a smaller budget, its
# clock was reset, its admission is backing off), so the yield lapses: for the
# next claim window other lanes stop yielding to it and the slot is used. After
# that window the waiter may hold a yield again with a fresh stamp. A grant
# withdraws the waiter and with it the stamp. 0 turns the window off.
YIELD_STAMP_KEY = "fair_share_yield_since"
DEFAULT_CLAIM_SECS = 300
MIN_CLAIM_SECS = 60
MAX_CLAIM_SECS = 3600


def claim_secs(cfg: Dict[str, Any]) -> int:
    raw = cfg.get("fair_share_claim_secs", DEFAULT_CLAIM_SECS)
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_CLAIM_SECS


def yield_age(waiter: Dict[str, Any], now: float) -> Optional[float]:
    stamp = demand_since(waiter.get(YIELD_STAMP_KEY))
    return None if stamp <= 0 else now - stamp


def yield_lapsed(cfg: Dict[str, Any], waiter: Dict[str, Any], now: Optional[float] = None) -> bool:
    """The waiter was yielded to and left the capacity unclaimed for a claim window."""
    window = claim_secs(cfg)
    if window <= 0:
        return False
    age = yield_age(waiter, time.time() if now is None else now)
    return age is not None and window <= age < 2 * window


def yield_stamp(cfg: Dict[str, Any], waiter: Dict[str, Any], now: Optional[float] = None) -> Optional[int]:
    """The stamp to record when a lane yields to `waiter` now, or None to keep it."""
    window = claim_secs(cfg)
    if window <= 0:
        return None
    now = time.time() if now is None else now
    age = yield_age(waiter, now)
    if age is not None and age < 2 * window:
        return None
    return int(now)


DETAIL_MAX_AGE_SECS = 300


def oldest_queued_epoch(detail: Optional[Dict[str, Any]]) -> int:
    """Epoch seconds of the oldest job across a detail file's classes; 0 if none."""
    import slot_demand

    if not isinstance(detail, dict):
        return 0
    oldest = 0
    for row in (detail.get("classes") or {}).values():
        if not isinstance(row, dict) or not int(row.get("count") or 0):
            continue
        stamp = slot_demand.parse_ts(row.get("oldest_created_at"))
        if stamp is None:
            continue
        epoch = int(stamp.timestamp())
        if epoch > 0 and (oldest == 0 or epoch < oldest):
            oldest = epoch
    return oldest


HOLD_MERGE_GROUP = "merge_group_demand"
HOLD_SHORT_JOB = "short_job_demand"
HOLD_REASONS = (HOLD_MERGE_GROUP, HOLD_SHORT_JOB)


def hold_reason(details: List[Optional[Dict[str, Any]]]) -> Optional[str]:
    """Why a lane whose scans wrote `details` must not yield, or "" (or None
    when no detail is usable, so the caller knows it has not looked).

    merge_group demand is read from the run's event, never from age promotion:
    an old pull-request job does not hold the lane.
    """
    import slot_demand

    usable = [d for d in details if isinstance(d, dict)]
    if not usable:
        return None
    short = False
    for detail in usable:
        for cls, row in (detail.get("classes") or {}).items():
            if not isinstance(row, dict) or int(row.get("count") or 0) <= 0:
                continue
            if cls == slot_demand.MERGE_GROUP:
                return HOLD_MERGE_GROUP
            sub = row.get("short")
            if isinstance(sub, dict) and int(sub.get("count") or 0) > 0:
                short = True
    return HOLD_SHORT_JOB if short else ""


def main(argv: List[str]) -> int:
    if len(argv) >= 1 and argv[0] == "hold-reason":
        import slot_demand

        reason = hold_reason([slot_demand.read_detail(path, DETAIL_MAX_AGE_SECS)
                              for path in argv[1:]])
        print("unknown" if reason is None else (reason or "none"))
        return 0
    if len(argv) == 2 and argv[0] == "oldest-queued":
        import slot_demand

        epoch = oldest_queued_epoch(slot_demand.read_detail(argv[1], DETAIL_MAX_AGE_SECS))
        if epoch:
            print(epoch)
        return 0
    print("usage: fair_share.py oldest-queued <detail-file> | hold-reason <detail-file>...",
          file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.abspath(__file__)))
    raise SystemExit(main(sys.argv[1:]))
