# Slot priority for the macOS JIT supervisor (scripts/slot_priority.py).
# shellcheck shell=bash
#
# Every lane on a host claims a free macOS VM slot first-come, so a lane that
# just finished a job loops straight back and takes the slot it freed. With
# `[leases] slot_priority` on, a lane that would claim a free slot first asks
# the host's lease store who should have it: a merge_group job of any
# repository ahead of a pull_request job, the longest-waiting job first within
# a class. A lane that is outranked by a lane that can boot now steps aside for
# one poll instead of claiming.
#
# * off (the default): the mode is read once at startup (no per-poll process),
#   no intent is written, and the loop takes its usual first-come decisions.
#   Loop scans still collect the detail used by slot_granted.
# * shadow: intents are recorded and every claim that ranking would have given
#   to another lane logs `slot_priority_shadow` ("would have given slot to
#   ..."); the lane still claims first-come.
# * on: an outranked lane logs `slot_priority_deferred` and does not claim this
#   poll. A lane that has deferred for TARTCI_SLOT_PRIORITY_MAX_DEFER_SECS
#   (default 300) in a row claims anyway (`slot_priority_defer_expired`): the
#   lane it is waiting for is not taking the slot, and a free slot must not
#   idle.
#
# An intent is a lane that would take a free slot now. It is refreshed at the
# claim point and while the lane waits for lease capacity (lease-fit `not_now`:
# the slot it wants is held by the lease budget, and it must still be ranked
# when that frees), and withdrawn on every other path that stops wanting one.
#
# Non-preemptive: this only decides who takes a FREE slot; it never touches a
# running VM, a lease or a reservation. It makes no GitHub call: the event class
# and queue age come from the scan the lane already made (--detail-file).
# Every failure claims first-come.

SLOT_PRIORITY_DEFER_SINCE=0
# 1 while this supervisor may have an intent in the store, so a withdraw on a
# path that never registered one costs no process.
SLOT_PRIORITY_HAS_INTENT=0
SLOT_PRIORITY_LAST_LABELS=""
SLOT_PRIORITY_LAST_TIER=0
# The short job behind this lane's latest short-job-first event, as
# `<epoch> <short_first> <job_id> <run_id> <name>`, until the next VM this lane
# boots is handed a job (tartci_slot_priority_short_outcome).
SLOT_PRIORITY_SHORT_PENDING=""
_tartci_slot_priority_mode=""
_tartci_merge_group_slot_mode=off
SLOT_PRIORITY_MIN_FREE=1
case "${TARTCI_SLOT_PRIORITY_MAX_DEFER_SECS:-300}" in
  ''|*[!0-9]*) TARTCI_SLOT_PRIORITY_MAX_DEFER_SECS=300 ;;
esac
: "${TARTCI_SLOT_PRIORITY_MAX_DEFER_SECS:=300}"

# Resolve the mode into this shell (TARTCI_SLOT_PRIORITY overrides the profile).
# The supervisor calls this once at startup, in its own shell: a call made only
# inside $(...) would set the cache in a subshell and lose it.
tartci_slot_priority_load(){
  [ -z "$_tartci_slot_priority_mode" ] || return 0
  case "${TARTCI_SLOT_PRIORITY:-}" in
    off|shadow|on) _tartci_slot_priority_mode="$TARTCI_SLOT_PRIORITY" ;;
    *)
      _tartci_slot_priority_mode="$(tartci_profile_value slot_priority 2>/dev/null)" \
        || _tartci_slot_priority_mode=off
      case "$_tartci_slot_priority_mode" in off|shadow|on) ;; *) _tartci_slot_priority_mode=off ;; esac
      ;;
  esac
  _tartci_merge_group_slot_mode="$(tartci_profile_value merge_group_slot_priority 2>/dev/null)" \
    || _tartci_merge_group_slot_mode=off
  case "$_tartci_merge_group_slot_mode" in on|shadow) ;; *) _tartci_merge_group_slot_mode=off ;; esac
}

tartci_slot_priority_mode(){
  tartci_slot_priority_load
  printf '%s\n' "$_tartci_slot_priority_mode"
}

tartci_slot_priority_enabled(){
  tartci_slot_priority_load
  [ "$_tartci_slot_priority_mode" != off ] || [ "$_tartci_merge_group_slot_mode" != off ]
}

tartci_merge_group_slot_priority_on(){
  [ "$_tartci_merge_group_slot_mode" = on ]
}

# Record demand detail in loop mode even with ranking disabled, for grant events.
tartci_slot_priority_detail_enabled(){
  [ "${LOOP:-0}" = 1 ] || tartci_slot_priority_enabled
}

# Detail file for one demand class of this lane (`lane` for a single-label lane,
# else the class label). Only [A-Za-z0-9._-] reach the file name.
tartci_slot_priority_detail_file(){
  local key
  key="$(printf '%s' "${1:-lane}" | tr -c 'A-Za-z0-9._-' '_')"
  printf '%s/%s.slot-demand.%s.json\n' "$STATE_DIR" "$RUNNER_NAME" "$key"
}

# The demand class a selection belongs to: the class label at the selected tier,
# or `lane` when the lane has no tiers.
tartci_slot_priority_key(){
  local tier="${1:-0}" class=""
  if [ -n "${WORKFLOW_TIERS:-}" ]; then
    class="$(tartci_claim_delay_class "$tier" 2>/dev/null)" || class=""
  fi
  printf '%s\n' "${class:-lane}"
}

tartci_slot_priority_lane_id(){
  printf '%s\n' "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}"
}

# The value of key=<value> in a decide line, or `unknown`.
tartci_slot_priority_token(){
  local key="$1" token words=()
  read -r -a words <<< "$2"
  for token in ${words[@]+"${words[@]}"}; do
    case "$token" in "$key="*) printf '%s\n' "${token#*=}"; return 0 ;; esac
  done
  printf 'unknown\n'
}

tartci_slot_priority_withdraw(){
  local out=""
  SLOT_PRIORITY_DEFER_SINCE=0
  # A lane that stopped wanting a slot keeps no class to refresh later.
  SLOT_PRIORITY_LAST_LABELS=""
  [ "$SLOT_PRIORITY_HAS_INTENT" = 1 ] || return 0
  tartci_slot_priority_enabled || { SLOT_PRIORITY_HAS_INTENT=0; return 0; }
  out="$(python3 "$TARTCI_ROOT/scripts/slot_priority.py" withdraw --json \
    --lane "$(tartci_slot_priority_lane_id)" </dev/null 2>/dev/null)" || out=""
  # Only a confirmed withdraw clears the flag; otherwise the next path that
  # stops wanting a slot tries again.
  case "$out" in *'"ok": true'*) SLOT_PRIORITY_HAS_INTENT=0 ;; esac
}

# Remember that this lane is about to hold an intent. Must run in the
# supervisor's own shell (not inside $(...)), like tartci_slot_priority_load.
_tartci_slot_priority_mark(){
  SLOT_PRIORITY_HAS_INTENT=1
  SLOT_PRIORITY_LAST_LABELS="$1"
  SLOT_PRIORITY_LAST_TIER="$2"
}

# One decide call; prints its line (empty on helper failure), returns 1 when the
# lane's VM size is unknown (then it is not ranked at all).
_tartci_slot_priority_decide(){
  local free="$1" labels="$2" tier="$3" cores mem priority detail_file mem_args=()
  priority="$(tartci_vm_lease_priority "$labels")"
  if ! cores="$(tartci_vm_lease_cores tart-macos 2>/dev/null)" \
     || ! tartci_positive_int_or_empty "$cores"; then
    return 1
  fi
  cores="$(tartci_vm_lease_granted_cores "$cores" "$priority")"
  mem="$(tartci_vm_lease_mem_mb tart-macos 2>/dev/null)" || mem=""
  tartci_positive_int_or_empty "$mem" && mem_args=(--mem-mb "$mem")
  detail_file="$(tartci_slot_priority_detail_file "$(tartci_slot_priority_key "$tier")")"
  python3 "$TARTCI_ROOT/scripts/slot_priority.py" decide \
    --lane "$(tartci_slot_priority_lane_id)" --repo "$REPO" --labels "$labels" \
    --merge-group-mode "$_tartci_merge_group_slot_mode" \
    --free-slots "$free" --cores "$cores" ${mem_args[@]+"${mem_args[@]}"} \
    --priority "$priority" --pid "$$" --demand-file "$detail_file" \
    </dev/null 2>/dev/null || true
}

# A lane waiting on lease capacity (lease-fit not_now) still wants the next slot
# for the class it last asked for: keep its intent fresh, with no free slot to
# decide on. Anything else the lease-fit gate says withdraws it.
tartci_slot_priority_lease_wait(){
  tartci_slot_priority_enabled || return 0
  # Only an intent that already exists is kept; a lease wait proves no demand,
  # so it never creates one.
  if [ "${LEASE_FIT_LAST_VERDICT:-}" = not_now ] && [ "$SLOT_PRIORITY_HAS_INTENT" = 1 ] \
     && [ -n "$SLOT_PRIORITY_LAST_LABELS" ]; then
    _tartci_slot_priority_mark "$SLOT_PRIORITY_LAST_LABELS" "$SLOT_PRIORITY_LAST_TIER"
    _tartci_slot_priority_decide 0 "$SLOT_PRIORITY_LAST_LABELS" "$SLOT_PRIORITY_LAST_TIER" \
      >/dev/null || tartci_slot_priority_withdraw
    return 0
  fi
  tartci_slot_priority_withdraw
}

# Short-job-first (`[[lane]] short_jobs`): a claim the rule gave this lane logs
# `short_job_first_granted`; in shadow, a slot the rule would have given it logs
# `short_job_first_shadow` ("would-boot-short-first"). Only the short lane logs,
# once per decision, so the monitor counts each boot once. The fields name the
# short job, so a later read can check whether the VM it booted ran that job:
# GitHub, not tartci, picks which matching job a new runner gets.
tartci_slot_priority_short_event(){
  local line="$1" labels="$2" sp_fields=()
  read -r -a sp_fields <<< "${line#* }"
  case " $line " in
    *" short_first=boosted "*|*" short_first=would_boot "*)
      SLOT_PRIORITY_SHORT_PENDING="$(date +%s) $(tartci_slot_priority_token short_first "$line") $(tartci_slot_priority_token short_job_id "$line") $(tartci_slot_priority_token short_run_id "$line") $(tartci_slot_priority_token short_job "$line")"
      ;;
  esac
  case " $line " in
    *" short_first=boosted "*)
      event short_job_first_granted "short job $(tartci_slot_priority_token short_job "$line") takes the free slot ahead of $(tartci_slot_priority_token short_passed "$line"): ${line#* }" \
        ${sp_fields[@]+"${sp_fields[@]}"} labels="$labels"
      ;;
    *" short_first=would_boot "*)
      event short_job_first_shadow "would-boot-short-first: short job $(tartci_slot_priority_token short_job "$line") would take the free slot ahead of $(tartci_slot_priority_token short_passed "$line"): ${line#* }" \
        ${sp_fields[@]+"${sp_fields[@]}"} labels="$labels"
      ;;
  esac
  return 0
}

# tartci_slot_priority_short_outcome <run_id> <job_id> [no_job]
# Once the next VM this lane boots after a short-job-first event is handed a
# job, log `short_job_first_outcome`: the short job that was the reason, the job
# the VM actually ran, and whether they are the same (served_short=yes|no, or
# unknown when the assignment was not captured, no_job when the boot ran none:
# the loop calls it after every run_one, a no-op once logged). In shadow this measures how
# often a boost would have served a long job that shares the short job's label.
tartci_slot_priority_short_outcome(){
  local ran_run="${1:-}" ran_job="${2:-}" at mode job run name served=unknown
  [ -n "$SLOT_PRIORITY_SHORT_PENDING" ] || return 0
  read -r at mode job run name <<< "$SLOT_PRIORITY_SHORT_PENDING"
  SLOT_PRIORITY_SHORT_PENDING=""
  if [ "${3:-}" = no_job ]; then
    served=no_job
  elif [ -n "$ran_job" ] && [ "$job" != unknown ]; then
    if [ "$ran_job" = "$job" ]; then served=yes; else served=no; fi
  fi
  event short_job_first_outcome \
    "after $mode for short job ${name:-unknown} ($job), the VM ran job ${ran_job:-unknown}: served_short=$served" \
    short_first="$mode" short_job="${name:-unknown}" short_job_id="$job" short_run_id="$run" \
    ran_job_id="${ran_job:-unknown}" ran_run_id="${ran_run:-unknown}" served_short="$served" \
    since_event_secs="$(( $(date +%s) - ${at:-0} ))"
  return 0
}

# The cold slot has already been reserved and passed last-slot yield checks.
tartci_slot_priority_granted(){
  local labels="$1" tier="$2" detail fields args=()
  detail="$(tartci_slot_priority_detail_file "$(tartci_slot_priority_key "$tier")")"
  fields="$(python3 "$TARTCI_ROOT/scripts/slot_priority.py" grant \
    --labels "$labels" --demand-file "$detail" </dev/null 2>/dev/null)" || fields=""
  case "$fields" in
    class=*) ;;
    *) fields="class=other waited_s=0 wait_source=unknown job_id=unknown" ;;
  esac
  read -r -a args <<< "$fields"
  event slot_granted "$fields" ${args[@]+"${args[@]}"} labels="$labels"
}

# tartci_slot_priority_gate <cap> <running> <selected_labels> <selected_tier>
# Returns 0 to claim (first-come, ranked first, shadow, or any failure) and 75
# when, in mode `on`, a lane ranked ahead can take the free slot. With every
# slot taken it only refreshes this lane's intent and returns 0 (the claim then
# finds the host full exactly as before).
tartci_slot_priority_gate(){
  local cap="$1" running="$2" labels="$3" tier="${4:-0}" reserved held free
  local line verdict now winner passed ahead sp_fields=()
  SLOT_PRIORITY_MIN_FREE=1
  tartci_slot_priority_enabled || return 0
  case "$cap" in ''|*[!0-9]*) return 0 ;; esac
  case "$running" in ''|*[!0-9]*) return 0 ;; esac
  reserved="$(tartci_count_reservations 2>/dev/null)" || reserved=0
  case "$reserved" in ''|*[!0-9]*) reserved=0 ;; esac
  held="$running"
  [ "$reserved" -le "$held" ] || held="$reserved"
  free=$((cap - held))
  [ "$free" -ge 0 ] || free=0
  _tartci_slot_priority_mark "$labels" "$tier"
  if ! line="$(_tartci_slot_priority_decide "$free" "$labels" "$tier")"; then
    tartci_slot_priority_withdraw
    return 0
  fi
  verdict="${line%% *}"
  [ -n "$line" ] || { verdict=claim; line="claim reason=helper_failed"; }
  read -r -a sp_fields <<< "${line#* }"
  case "$verdict" in
    defer)
      tartci_slot_priority_short_event "$line" "$labels"
      now="$(date +%s)"
      [ "$SLOT_PRIORITY_DEFER_SINCE" -gt 0 ] || SLOT_PRIORITY_DEFER_SINCE="$now"
      if ! tartci_merge_group_slot_priority_on \
         && [ $((now - SLOT_PRIORITY_DEFER_SINCE)) -ge "$TARTCI_SLOT_PRIORITY_MAX_DEFER_SECS" ]; then
        event slot_priority_defer_expired \
          "deferred $((now - SLOT_PRIORITY_DEFER_SINCE))s without the outranking lane taking the slot; claiming ${line#* }" \
          ${sp_fields[@]+"${sp_fields[@]}"} deferred_secs="$((now - SLOT_PRIORITY_DEFER_SINCE))"
        SLOT_PRIORITY_DEFER_SINCE=0
        return 0
      fi
      event slot_priority_deferred "gave the free slot to a higher-ranked lane: ${line#* }" \
        ${sp_fields[@]+"${sp_fields[@]}"} labels="$labels"
      return 75
      ;;
    claim)
      SLOT_PRIORITY_DEFER_SINCE=0
      if tartci_merge_group_slot_priority_on; then
        ahead="$(tartci_slot_priority_token ahead "$line")"
        case "$ahead" in
          ''|*[!0-9]*) ;;
          *)
            # shellcheck disable=SC2034 # read by warm-vm.lib.sh and runner.sh
            SLOT_PRIORITY_MIN_FREE=$((ahead + 1))
            ;;
        esac
      fi
      if [ "$_tartci_merge_group_slot_mode" = shadow ] &&
         [[ " $line " == *" would_prioritize="* ]]; then
        winner="$(tartci_slot_priority_token would_prioritize "$line")"
        passed="$(tartci_slot_priority_token over_job "$line")"
        event merge_group_slot_priority_shadow "would_prioritize $winner over $passed" \
          would_prioritize="$winner" over_job="$passed" labels="$labels"
      fi
      case " $line " in
        *" reason=shadow_would_defer "*)
          event slot_priority_shadow "would have given slot to $(tartci_slot_priority_token winner_lane "$line") ($(tartci_slot_priority_token winner_repo "$line") $(tartci_slot_priority_token winner_class "$line")); claiming first-come: ${line#* }" \
            ${sp_fields[@]+"${sp_fields[@]}"} labels="$labels"
          ;;
      esac
      tartci_slot_priority_short_event "$line" "$labels"
      return 0
      ;;
    full)
      # If a reservation disappears after a full decision, re-rank next poll
      # rather than letting this lane claim the newly available slot unranked.
      if tartci_merge_group_slot_priority_on; then
        # shellcheck disable=SC2034 # read by warm-vm.lib.sh and runner.sh
        SLOT_PRIORITY_MIN_FREE=$((cap + 1))
      fi
      return 0
      ;;
    *) return 0 ;;
  esac
}
