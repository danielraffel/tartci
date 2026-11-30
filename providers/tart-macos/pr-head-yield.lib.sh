# Hold back a new PR-head VM while another repository's merge group waits
# (scripts/pr_head_yield.py).
# shellcheck shell=bash
#
# Opt-in per lane slot with `[[lane]] yield_pr_head_to` (rendered as
# TARTCI_PR_HEAD_YIELD_*). Before this slot starts a VM for its PR-head tier it
# reads the slot-demand detail files the named repository's lanes on this host
# already wrote. While that repository has queued merge_group demand and this
# lane's own repository has none of merge_group or release class, the claim
# waits a poll and logs `pr_head_yield_to_merge_group` (once per stretch).
# Merge-group and release claims are never held. No GitHub call. Every unknown
# (no fresh detail file, a helper failure) claims as before.
#
# Unset (the default): the gate returns at once and nothing runs.

TARTCI_PR_HEAD_YIELD_REPO="${TARTCI_PR_HEAD_YIELD_REPO:-}"
TARTCI_PR_HEAD_YIELD_TIER="${TARTCI_PR_HEAD_YIELD_TIER:-}"
TARTCI_PR_HEAD_YIELD_DIRS="${TARTCI_PR_HEAD_YIELD_DIRS:-}"
case "${TARTCI_PR_HEAD_YIELD_MAX_AGE_SECS:-600}" in
  ''|*[!0-9]*) TARTCI_PR_HEAD_YIELD_MAX_AGE_SECS=600 ;;
esac
: "${TARTCI_PR_HEAD_YIELD_MAX_AGE_SECS:=600}"
# The yield line of the current stretch, so the event is logged once.
PR_HEAD_YIELD_ACTIVE=""

tartci_pr_head_yield_enabled(){
  [ -n "$TARTCI_PR_HEAD_YIELD_REPO" ] && [ -n "$TARTCI_PR_HEAD_YIELD_TIER" ] \
    && [ -n "$TARTCI_PR_HEAD_YIELD_DIRS" ]
}

# tartci_pr_head_yield_gate <selected_labels>
# Returns 75 when this PR-head claim waits for the other repository's merge
# group, else 0.
tartci_pr_head_yield_gate(){
  local labels="$1" dir line dir_args=()
  tartci_pr_head_yield_enabled || return 0
  case ",$labels," in
    *",$TARTCI_PR_HEAD_YIELD_TIER,"*) ;;
    *) _tartci_pr_head_yield_end "claim reason=not_pr_head"; return 0 ;;
  esac
  while IFS= read -r dir; do
    [ -n "$dir" ] && dir_args+=(--other-dir "$dir")
  done <<< "$TARTCI_PR_HEAD_YIELD_DIRS"
  line="$(python3 "$TARTCI_ROOT/scripts/pr_head_yield.py" decide \
    --own-dir "${STATE_DIR:-}" --repo "$TARTCI_PR_HEAD_YIELD_REPO" \
    --max-age-secs "$TARTCI_PR_HEAD_YIELD_MAX_AGE_SECS" \
    ${dir_args[@]+"${dir_args[@]}"} </dev/null 2>/dev/null)" || line=""
  [ -n "$line" ] || line="claim reason=helper_failed"
  case "$line" in
    yield\ *)
      if [ -z "$PR_HEAD_YIELD_ACTIVE" ]; then
        note "PR-head claim waits: $TARTCI_PR_HEAD_YIELD_REPO has queued merge-group work and $REPO has none (${line#* })"
        event pr_head_yield_to_merge_group "${line#* } own_repo=$REPO tier=$TARTCI_PR_HEAD_YIELD_TIER"
      fi
      PR_HEAD_YIELD_ACTIVE="$line"
      return 75
      ;;
  esac
  _tartci_pr_head_yield_end "$line"
  return 0
}

# A yield stretch ended: say why, once.
_tartci_pr_head_yield_end(){
  [ -n "$PR_HEAD_YIELD_ACTIVE" ] || return 0
  PR_HEAD_YIELD_ACTIVE=""
  event pr_head_yield_ended "${1#* } repo=$TARTCI_PR_HEAD_YIELD_REPO own_repo=$REPO"
}
