# Skip the queue scan and Shipyard admission while this lane's VM lease cannot
# be granted (scripts/lease_fit.py).
# shellcheck shell=bash
#
# A lane used to scan the queue, ask Shipyard for an admission verdict and
# only then learn from the lease store that its VM does not fit. On m5 the
# second gate lane does that every minute whenever the first holds a VM: a
# 12-core VM in a 14-core lease universe leaves 2, and 257 denials in one day
# each cost a GitHub scan and a Shipyard observation that contend with the
# lane that could actually serve.
#
# The check is local and writes no lease. It answers with the lease store's
# own capacity model, never acquires (its one write is the fair-share yield
# stamp on the waiter it yields to, skipped if the store lock is busy), and
# fails OPEN: an unreadable store or
# profile lets the lane proceed to the real acquisition exactly as before.
#
#   not now -> wait a poll, then look again. Nothing is wrong.
#   never   -> the VM is larger than the lease budget it is admitted against,
#              so it would be denied on an idle host. That is configuration,
#              not load: the lane stops polling and reports it (once per
#              change) instead of retrying forever. `tartci doctor fleet`
#              reports the same fact per lane.
#
# TARTCI_LEASE_FIT_GATE=0 disables the check.

LEASE_FIT_LAST_VERDICT=""
# The `reason yield_to` of the last fair_share_yield_skipped event, so it is
# logged once per change rather than once per poll.
FAIR_SHARE_SKIP_LAST=""

tartci_lease_fit_enabled(){
  [ "${TARTCI_LEASE_FIT_GATE:-1}" = 1 ] && tartci_vm_leases_enabled
}

tartci_lease_fit_validate(){
  case "${TARTCI_LEASE_FIT_GATE:-1}" in 0|1) ;; *)
    printf 'invalid TARTCI_LEASE_FIT_GATE: expected 0 or 1\n' >&2; return 2 ;;
  esac
}

# Every set of labels this lane can register with. Each maps to a lease
# priority; the lane fits if its most permissive class fits.
tartci_lease_fit_candidate_labels(){
  local tier_label
  if [ -z "$TIER_LABELS_CONFIG" ]; then
    printf '%s\n' "$LABELS"
    return 0
  fi
  while IFS= read -r tier_label; do
    [ -n "$tier_label" ] || continue
    if [ "$ASSIGNMENT_MODE" = event-class-v2 ]; then
      tartci_assignment_v2_tier_labels "$tier_label"
    else
      printf '%s,%s\n' "$LABELS" "$tier_label"
    fi
  done <<< "$TIER_LABELS_CONFIG"
}

# Prints the verdict JSON; returns lease_fit.py's code (0 now, 3 not now,
# 4 never, 1 unknown).
tartci_lease_fit_probe(){
  local candidate_labels="${1:-}" cores mem ngc labels priority_args=() cap_args=() fair_args=() fair_arg record_args=() rc=0
  cores="$(tartci_vm_lease_cores tart-macos)" || return 1
  mem="$(tartci_vm_lease_mem_mb tart-macos)"
  if [ -n "$candidate_labels" ]; then
    priority_args+=(--priority "$(tartci_vm_lease_priority "$candidate_labels")")
  else
    while IFS= read -r labels; do
      [ -n "$labels" ] || continue
      priority_args+=(--priority "$(tartci_vm_lease_priority "$labels")")
    done < <(tartci_lease_fit_candidate_labels)
  fi
  # Acquisition clamps a non-gate VM to the non-gate budget and derives memory
  # from the granted cores; the probe asks about that same lease.
  ngc="$(tartci_profile_value non_gate_capacity_cores 2>/dev/null)" || ngc=""
  ! tartci_positive_int_or_empty "$ngc" || cap_args=(--non-gate-cap "$ngc")
  tartci_positive_int_or_empty "$mem" || mem="$(tartci_vm_lease_derived_mem_mb "$cores")"
  # Fair share: a starved lane is asked about at gate priority, and a lane that
  # would displace another repository's starved lane answers `yield` (5).
  while IFS= read -r fair_arg; do
    [ -z "$fair_arg" ] || fair_args+=("$fair_arg")
  done < <(tartci_fair_share_args)
  if [ "${#fair_args[@]}" -gt 0 ]; then
    fair_args+=(--vm-slot-cap "$(tartci_effective_cap)")
    [ -z "${TARTCI_VM_WAITER_ID:-}" ] || fair_args+=(--waiter-id "$TARTCI_VM_WAITER_ID")
    while IFS= read -r fair_arg; do
      [ -z "$fair_arg" ] || fair_args+=("$fair_arg")
    done < <(tartci_fair_share_hold_args)
  fi
  if [ "${TARTCI_LEASE_FIT_NO_RECORD:-0}" != 1 ]; then
    record_args=(--record "$STATE_DIR/$RUNNER_NAME.lease-fit.json")
  fi
  python3 "$TARTCI_ROOT/scripts/lease_fit.py" --cores "$cores" --mem-mb "$mem" \
    ${priority_args[@]+"${priority_args[@]}"} ${cap_args[@]+"${cap_args[@]}"} \
    ${fair_args[@]+"${fair_args[@]}"} ${TARTCI_LEASE_FIT_NO_STAMP:+--no-stamp} \
    ${record_args[@]+"${record_args[@]}"} --lane "$RUNNER_NAME" || rc=$?
  return "$rc"
}

# Log `fair_share_yield_skipped reason=<why> yield_to=<lane> repo=<repo>` when
# this lane kept a turn fair share would have given away, once per change.
tartci_fair_share_note_skip(){
  local verdict="$1" detail="$2" reason="" lane="" repo="" word key
  for word in $detail; do
    case "$word" in
      skipped_reason=*) reason="${word#*=}" ;;
      skipped_yield_to=*) lane="${word#*=}" ;;
      skipped_repo=*) repo="${word#*=}" ;;
    esac
  done
  if [ "$verdict" != fits_now ] || [ -z "$reason" ]; then
    FAIR_SHARE_SKIP_LAST=""
    return 0
  fi
  key="$reason $lane"
  [ "$key" != "$FAIR_SHARE_SKIP_LAST" ] || return 0
  FAIR_SHARE_SKIP_LAST="$key"
  note "fair share: not yielding to $repo ($lane): this lane holds the queue head ($reason)"
  event fair_share_yield_skipped "reason=$reason yield_to=$lane repo=$repo"
}

# 0: go on and poll. 1: this lane cannot lease a VM now (or ever); the caller
# waits a poll without scanning or asking Shipyard.
tartci_lease_fit_gate(){
  local out rc=0 verdict detail unstamped=""
  tartci_lease_fit_enabled || return 0
  # A yield is stamped (the waiter's claim window starts) only once this lane
  # commits to yielding, so a first probe that may be overridden by the queue
  # head scan below does not stamp.
  if declare -F fair_share_hold_probe >/dev/null \
     && [ "$(tartci_fair_share_hold_reason)" = unknown ]; then
    unstamped=1
  fi
  out="$(TARTCI_LEASE_FIT_NO_STAMP="$unstamped" tartci_lease_fit_probe 2>/dev/null)" || rc=$?
  # About to yield with no fresh look at its own queue (it just finished a job,
  # say): one scan (fair_share_hold_probe, throttled) learns whether it holds
  # the queue head, and the probe is asked again with that answer.
  if [ "$rc" -eq 5 ] && [ -n "$unstamped" ]; then
    declare -F fair_share_hold_probe >/dev/null && fair_share_hold_probe || true
    rc=0
    out="$(tartci_lease_fit_probe 2>/dev/null)" || rc=$?
  fi
  case "$rc" in
    0) verdict=fits_now ;;
    3) verdict=not_now ;;
    4) verdict=never ;;
    5) verdict=yield ;;
    *) verdict=unknown ;;
  esac
  detail="$(printf '%s' "$out" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except ValueError:
    print("detail=unreadable"); raise SystemExit
line = "cores=%s budget=%s used=%s max_concurrent=%s" % (
    d.get("requested_cores"), d.get("core_budget"), d.get("used_cores"),
    d.get("max_concurrent"))
w = d.get("yield_to") or {}
if w:
    line += " yield_to=%s repo=%s demand_since=%s" % (
        w.get("lane"), w.get("repo"), w.get("demand_since"))
s = d.get("fair_share_yield_skipped") or {}
if s:
    sw = s.get("yield_to") or {}
    line += " skipped_reason=%s skipped_yield_to=%s skipped_repo=%s" % (
        s.get("reason"), sw.get("lane"), sw.get("repo"))
print(line)
' 2>/dev/null)" || detail="detail=unreadable"
  tartci_fair_share_note_skip "$verdict" "$detail"
  if [ "$verdict" != "$LEASE_FIT_LAST_VERDICT" ]; then
    case "$verdict" in
      never)
        note "CONFIGURATION: this lane's VM lease can never be granted on this host ($detail) — not polling for work; see tartci doctor fleet"
        event lease_never_fits "$detail"
        ;;
      not_now)
        note "VM lease does not fit right now ($detail) — waiting without scanning or asking Shipyard"
        event lease_unfit_now "$detail"
        ;;
      yield)
        note "fair share: another repository's lane has waited longest for this host's next VM ($detail) — yielding without scanning or asking Shipyard"
        event fair_share_yield "$detail"
        ;;
      *)
        [ -z "$LEASE_FIT_LAST_VERDICT" ] || event lease_fit_restored "verdict=$verdict $detail"
        ;;
    esac
    LEASE_FIT_LAST_VERDICT="$verdict"
  fi
  case "$verdict" in
    never) heartbeat lease-never-fits; return 1 ;;
    not_now|yield) heartbeat lease-wait; return 1 ;;
  esac
  return 0
}
