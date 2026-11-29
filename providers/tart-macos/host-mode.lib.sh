# Host participation mode for the macOS JIT supervisor (`tartci host mode`).
# shellcheck shell=bash
#
# One word in $TARTCI_HOST_MODE_FILE (default ~/.tartci/state/host-mode), read
# every poll so a change needs no reinstall:
#   home  normal participation: each lane's own min_queued_age_seconds
#   away  overflow: every lane takes only jobs queued at least the overflow age
#         (profile host.overflow_min_queued_age_seconds, default 1200 s)
#   auto  (also: missing or unreadable) what the profile rendered
# The runner breaker applies in every mode.

TARTCI_HOST_MODE_FILE="${TARTCI_HOST_MODE_FILE:-$HOME/.tartci/state/host-mode}"
# What the plist rendered (already the overflow age on an `overflow = true`
# host), the lane's own age, and the overflow age `away` applies.
HOST_MODE_RENDERED_MIN_AGE="${MIN_QUEUED_AGE:-0}"
HOST_MODE_LANE_MIN_AGE="${TARTCI_RUNNER_LANE_MIN_QUEUED_AGE_SECONDS:-$HOST_MODE_RENDERED_MIN_AGE}"
HOST_MODE_OVERFLOW_AGE="${TARTCI_HOST_OVERFLOW_MIN_QUEUED_AGE_SECONDS:-1200}"
case "$HOST_MODE_LANE_MIN_AGE" in ''|*[!0-9]*) HOST_MODE_LANE_MIN_AGE="$HOST_MODE_RENDERED_MIN_AGE" ;; esac
case "$HOST_MODE_OVERFLOW_AGE" in ''|*[!0-9]*) HOST_MODE_OVERFLOW_AGE=1200 ;; esac
HOST_MODE_LAST=""

tartci_host_mode_read(){
  local value=""
  [ -f "$TARTCI_HOST_MODE_FILE" ] && value="$(tr -d '[:space:]' <"$TARTCI_HOST_MODE_FILE" 2>/dev/null)"
  case "$value" in home|away|auto) printf '%s\n' "$value" ;; *) printf 'auto\n' ;; esac
}

# Set MIN_QUEUED_AGE for this poll from the host mode; log a change.
tartci_host_mode_apply(){
  local mode age
  mode="$(tartci_host_mode_read)"
  case "$mode" in
    home) age="$HOST_MODE_LANE_MIN_AGE" ;;
    away)
      age="$HOST_MODE_LANE_MIN_AGE"
      [ "$age" -ge "$HOST_MODE_OVERFLOW_AGE" ] || age="$HOST_MODE_OVERFLOW_AGE"
      ;;
    *) age="$HOST_MODE_RENDERED_MIN_AGE" ;;
  esac
  MIN_QUEUED_AGE="$age"
  if [ "$mode" != "$HOST_MODE_LAST" ]; then
    [ -z "$HOST_MODE_LAST" ] && [ "$mode" = auto ] \
      || event host_mode "mode=$mode min_queued_age=${age}s" "mode=$mode" "min_queued_age_s=$age"
    HOST_MODE_LAST="$mode"
  fi
}
