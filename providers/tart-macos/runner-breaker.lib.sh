# Host runner-unreachable breaker for the macOS JIT supervisor
# (scripts/runner_breaker.py).
# shellcheck shell=bash
# shellcheck disable=SC2034 # RUNNER_BREAKER_* state is read by runner.sh
#
# A VM whose runner shell started in the guest (`TARTCI_DIAG
# aqua-runner-shell` in its log) and that hit the listener startup cap without
# ever printing "Connected to GitHub", "Listening for Jobs" or "Running job:"
# is recorded never_connected; any connect on any lane clears the streak. No
# other exit is evidence: guest prep failing (the FetchContent rsync, rc=1), an
# idle retarget, or a stale heartbeat before the connect record nothing. Three in a row
# spanning at least 10 min open the breaker: no lane boots (checked before the
# job claim, so a backed-off lane publishes nothing), the host drains itself
# with `tartci pool drain`, and after a cooldown one probe VM decides. See
# runner_breaker.py for the states.
#
# Fail open: any error reading or writing the breaker boots as before.
# TARTCI_RUNNER_BREAKER=0 (profile host `runner_breaker = false`) disables it.
RUNNER_BREAKER_BACKOFF=0
RUNNER_BREAKER_PROBE=0
# Per listener: the runner was launched in the guest, and it connected.
RUNNER_BREAKER_LAUNCHED=0
RUNNER_BREAKER_CONNECTED=0
# Set by the listener when it ended the VM at the startup cap.
RUNNER_BREAKER_STARTUP_TIMEOUT=0
# Set when this lane's record opened the breaker; it drains after teardown.
RUNNER_BREAKER_TRIPPED=0

tartci_runner_breaker_enabled(){
  [ "${TARTCI_RUNNER_BREAKER:-1}" = 1 ]
}

tartci_runner_breaker_validate(){
  case "${TARTCI_RUNNER_BREAKER:-1}" in 0|1) ;; *)
    printf 'invalid TARTCI_RUNNER_BREAKER: expected 0 or 1\n' >&2; return 2 ;;
  esac
}

_tartci_runner_breaker_lane(){
  printf '%s\n' "${TARTCI_QUEUE_LANE_ID:-${RUNNER_NAME:-lane}-${SLOT:-1}}"
}

# Run one breaker command; emit the events it returned; print one field of its
# JSON answer (or nothing). Never fails.
_tartci_runner_breaker_call(){
  local field="$1" out name detail
  shift
  out="$(python3 "$TARTCI_ROOT/scripts/runner_breaker.py" "$@" 2>/dev/null)" || {
    # A refusal (malformed state file) must not read as a quiet breaker.
    event runner_breaker_call_failed "command=$1"
    return 0
  }
  while IFS=$'\t' read -r name detail; do
    [ -n "$name" ] && event "$name" "$detail"
  done < <(printf '%s' "$out" | python3 -c '
import json, sys
try:
    value = json.load(sys.stdin)
except ValueError:
    raise SystemExit
for name, detail in value.get("events") or []:
    print("%s\t%s" % (name, detail))
' 2>/dev/null)
  [ -n "$field" ] || return 0
  printf '%s' "$out" | python3 -c '
import json, sys
try:
    print(json.load(sys.stdin).get(sys.argv[1], ""))
except ValueError:
    pass
' "$field" 2>/dev/null || true
}

# 0: boot (closed, a probe granted, or unreadable). 75: back off, an idle pass.
tartci_runner_breaker_check(){
  local action
  RUNNER_BREAKER_BACKOFF=0
  RUNNER_BREAKER_PROBE=0
  tartci_runner_breaker_enabled || return 0
  action="$(_tartci_runner_breaker_call action check --lane "$(_tartci_runner_breaker_lane)")"
  case "$action" in
    backoff) RUNNER_BREAKER_BACKOFF=1; return 75 ;;
    probe) RUNNER_BREAKER_PROBE=1 ;;
  esac
  return 0
}

# A granted probe whose turn ended before a runner was launched.
tartci_runner_breaker_cancel(){
  local reason="${1:-pre_launch}"
  [ "$RUNNER_BREAKER_PROBE" = 1 ] || return 0
  RUNNER_BREAKER_PROBE=0
  tartci_runner_breaker_enabled || return 0
  _tartci_runner_breaker_call "" cancel --lane "$(_tartci_runner_breaker_lane)" --reason "$reason" >/dev/null
}

# Listener started in the guest: from here a missing connect is evidence.
tartci_runner_breaker_launched(){
  RUNNER_BREAKER_LAUNCHED=1
  RUNNER_BREAKER_CONNECTED=0
  RUNNER_BREAKER_STARTUP_TIMEOUT=0
}

# The listener ended this VM at the startup cap without a connect.
tartci_runner_breaker_startup_timeout(){
  RUNNER_BREAKER_STARTUP_TIMEOUT=1
}

# Called from the listener loop with the runner log; records the first connect.
tartci_runner_breaker_watch(){
  local vm="$1" log="$2"
  [ "$RUNNER_BREAKER_LAUNCHED" = 1 ] && [ "$RUNNER_BREAKER_CONNECTED" = 0 ] || return 0
  grep -qE 'Connected to GitHub|Listening for Jobs|Running job:' "$log" 2>/dev/null || return 0
  RUNNER_BREAKER_CONNECTED=1
  RUNNER_BREAKER_PROBE=0
  tartci_runner_breaker_enabled || return 0
  _tartci_runner_breaker_call "" record --outcome connected \
    --lane "$(_tartci_runner_breaker_lane)" --vm "$vm" >/dev/null
}

# Called once the listener returned. A launched runner that never connected is
# recorded; the record that opens the breaker drains the host.
tartci_runner_breaker_listener_done(){
  local vm="$1" log="${2:-}" elapsed="${3:-}" tripped
  [ "$RUNNER_BREAKER_LAUNCHED" = 1 ] || return 0
  # One last look: the runner may have connected after the last poll.
  [ -z "$log" ] || tartci_runner_breaker_watch "$vm" "$log"
  RUNNER_BREAKER_LAUNCHED=0
  if [ "$RUNNER_BREAKER_CONNECTED" = 1 ]; then
    RUNNER_BREAKER_CONNECTED=0
    RUNNER_BREAKER_STARTUP_TIMEOUT=0
    return 0
  fi
  # Only the signature counts: the startup cap, with the runner shell up. Any
  # other unconnected exit records nothing, and a probe turn stays set so
  # tartci_runner_breaker_after_run cancels it rather than counting it.
  if [ "$RUNNER_BREAKER_STARTUP_TIMEOUT" != 1 ] \
     || ! grep -q 'TARTCI_DIAG aqua-runner-shell' "$log" 2>/dev/null; then
    RUNNER_BREAKER_STARTUP_TIMEOUT=0
    return 0
  fi
  RUNNER_BREAKER_STARTUP_TIMEOUT=0
  RUNNER_BREAKER_PROBE=0
  tartci_runner_breaker_enabled || return 0
  case "$elapsed" in ''|*[!0-9]*) elapsed="" ;; esac
  tripped="$(_tartci_runner_breaker_call tripped record --outcome never_connected \
    --lane "$(_tartci_runner_breaker_lane)" --vm "$vm" ${elapsed:+--elapsed "$elapsed"})"
  [ "$tripped" = True ] || return 0
  RUNNER_BREAKER_TRIPPED=1
}

# After run_one returned (the VM is gone): release an unreported probe turn,
# and drain the host when this lane's record opened the breaker.
tartci_runner_breaker_after_run(){
  tartci_runner_breaker_cancel run_returned
  [ "${RUNNER_BREAKER_TRIPPED:-0}" = 1 ] || return 0
  RUNNER_BREAKER_TRIPPED=0
  note "runner_unreachable: guest runners on this host are not reaching GitHub — draining the host; reset with \`tartci pool undrain\`"
  tartci_runner_breaker_pool drain
}

# `tartci pool <sub>` on behalf of the breaker, bounded, outcome recorded.
tartci_runner_breaker_pool(){
  local sub="$1" out rc=0 pool_state
  if [ "$sub" = drain ]; then
    # Never adopt someone else's drain: an operator or self-update that
    # already drained (or turned off) the pool keeps it. The breaker still
    # holds the lanes itself.
    pool_state="$(tartci_pool_read_state 2>/dev/null || echo unknown)"
    if [ "$pool_state" != on ]; then
      _tartci_runner_breaker_call "" drained --rc 5 --output "pool already $pool_state" >/dev/null
      return 0
    fi
  fi
  out="$(TARTCI_RUNNER_BREAKER_SELF=1 python3 "$TARTCI_ROOT/scripts/bounded_command.py" \
    --timeout "${TARTCI_RUNNER_BREAKER_POOL_TIMEOUT_SECS:-300}" --operation runner-breaker-pool -- \
    "${TARTCI_RUNNER_BREAKER_POOL_CMD:-$TARTCI_ROOT/tartci}" pool "$sub" </dev/null 2>&1)" || rc=$?
  if [ "$sub" = drain ]; then
    _tartci_runner_breaker_call "" drained --rc "$rc" --output "$out" >/dev/null
  else
    event runner_unreachable_undrain_result "rc=$rc output=$(printf '%s' "$out" | tr '\n' ' ' | cut -c1-160)"
  fi
  return 0
}

# A lane held at the closed admission gate: undrain a drain the breaker made
# once its cooldown is over, so one probe VM can decide.
tartci_runner_breaker_tick(){
  local action
  tartci_runner_breaker_enabled || return 0
  action="$(_tartci_runner_breaker_call action tick --pool-state "$(tartci_pool_read_state)")"
  [ "$action" = undrain ] || return 0
  note "runner_unreachable cooldown over — undraining for one probe VM"
  tartci_runner_breaker_pool undrain
}
