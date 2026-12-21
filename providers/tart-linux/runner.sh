#!/usr/bin/env bash
# tart-linux/runner.sh — ephemeral, per-job GitHub Actions runner on a Tart LINUX
# VM. The pool-serving sibling of run.sh: where run.sh does ONE on-demand
# build+ctest in-guest and exits, this mints a Just-In-Time (single-job) runner
# config, clones the golden, boots it with the host ccache mounted, runs the
# Actions agent ONCE against that JIT config, then discards the clone. The
# WORKFLOW (build.yml on GitHub) drives the build — the supervisor only supplies
# a clean VM per job. Native arm64 Ubuntu; Skia is baked in-checkout.
#
# Ported from Pulp's tools/ci/tart-runner-linux.sh (the proven supervisor) into
# the project-agnostic tartci provider shape: repo/golden/labels are env-driven.
# Defaults target Generous-Corp/pulp (the first consumer); override for any repo.
#
# The golden must carry the actions-runner agent at ~/actions-runner (the
# linux-arm64 install). This supervisor never registers a long-lived runner —
# JIT configs are single-job and ephemeral.
#
# CONCURRENCY: Linux guests are UNCAPPED (no 2-VM macOS kernel quota), so this can
# run several concurrent clones on one host; the --loop gate still only boots when
# there is queued work, to avoid spinning idle VMs.
#
# Pilot-safe by default: the label is `<repo>-build-linux` (NOT a required check),
# so jobs only land here when a workflow explicitly routes to it. Promote to the
# pooled label once a pilot is clean.
#
# Usage:
#   providers/tart-linux/runner.sh                 # one ephemeral job then exit (pilot default)
#   providers/tart-linux/runner.sh --loop          # keep serving jobs (LaunchAgent uses this)
#   providers/tart-linux/runner.sh --labels self-hosted,Linux,ARM64,pulp-build
set -euo pipefail
# Scan-blindness self-heal: `queued_work` prints the queued COUNT on a successful gh scan
# (`0` = genuinely idle) or `ERR` when the scan FAILS (rate-limit/timeout/degraded token),
# so a failed poll is never misread as an empty queue. After ~TARTCI_SCAN_BLIND_MAX polls
# (~3 min) of continuous blindness the loop self-restarts (exit 75 → launchd KeepAlive →
# fresh auth). See the README 'Scan-blindness self-heal' section.

TARTCI_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=providers/common/pool.lib.sh
source "$TARTCI_ROOT/providers/common/pool.lib.sh"
# shellcheck source=../common/tart-home.lib.sh
. "$TARTCI_ROOT/providers/common/tart-home.lib.sh"
TART_HOME="$(tartci_default_tart_home)" || exit 1
export TART_HOME
SSH_KEY_PRIV="${TARTCI_VM_SSH_KEY:-${PULP_VM_SSH_KEY:-$HOME/.ssh/id_ed25519}}"
VM_USER="${TARTCI_VM_USER:-${PULP_VM_USER:-admin}}"
CACHE_ROOT="${TARTCI_CI_CACHE:-${PULP_CI_CACHE:-$HOME/.cache/tartci}}"
LOGROOT="${TARTCI_LINUX_LOGS:-${PULP_LINUX_LOGS:-$HOME/VMs/logs/tartci-linux}}"
GOLDEN="${TARTCI_LINUX_GOLDEN:-${PULP_LINUX_GOLDEN:-pulp-linux-build:latest}}"
LINUX_RUNNER_BREAKER_DIR="${TARTCI_LINUX_RUNNER_BREAKER_DIR:-$HOME/.tartci/state/linux-runner-breaker}"
LINUX_RUNNER_BREAKER_SCRIPT="$TARTCI_ROOT/scripts/runner_breaker.py"
REPO="${TARTCI_RUNNER_REPO:-${PULP_RUNNER_REPO:-Generous-Corp/pulp}}"
LABELS="${TARTCI_RUNNER_LABELS:-${PULP_RUNNER_LABELS:-self-hosted,Linux,ARM64,pulp-build-linux}}"
RUNNER_GROUP_ID="${TARTCI_RUNNER_GROUP_ID:-${PULP_RUNNER_GROUP_ID:-1}}"
WORKFLOW_NAME="${TARTCI_RUNNER_WORKFLOW_NAME:-Build and Test}"
WORKFLOW_NAMES="${TARTCI_RUNNER_WORKFLOW_NAMES:-}"
# Host-health auto-yield (opt-in): TARTCI_HOST_VITALS_YIELD=1 makes the --loop gate
# stop booting NEW VMs while the host is saturated. The decision lives in the shared
# providers/common/host-health.lib.sh (reading TARTCI_HOST_VITALS_YIELD[_ON_WARN] /
# TARTCI_HOST_VITALS_BIN), so a busy shared host — e.g. a Mac Studio running the
# macOS gate + this Linux lane — backs off ALL local lanes together, not just macOS.
# Off by default, fail-open, yields on CRITICAL (>=20) always and on WARN (>=10) only
# when TARTCI_HOST_VITALS_YIELD_ON_WARN is set. See that lib for the full contract.
# Label matching distinguishes stale workflow shells from compatible queued jobs,
# so compatible work must never age out merely because the queue is deep.
MAX_QUEUED_AGE_SECONDS="${TARTCI_RUNNER_MAX_QUEUED_AGE_SECONDS:-${PULP_RUNNER_MAX_QUEUED_AGE_SECONDS:-0}}"
# By default, only boot when a fresh queued job's requested labels can be
# satisfied by this runner's labels. This keeps the supervisor safe while repo
# defaults still route Linux to GitHub-hosted ubuntu-latest.
QUEUE_MATCH_LABELS="${TARTCI_RUNNER_QUEUE_MATCH_LABELS:-${PULP_RUNNER_QUEUE_MATCH_LABELS:-1}}"
LOOP=0
POLL="${TARTCI_VM_POLL:-${PULP_VM_POLL:-20}}"; case "$POLL" in ''|*[!0-9]*|0) POLL=20;; esac  # positive int only (self-heal arithmetic)
IDLE_TIMEOUT="${TARTCI_RUNNER_IDLE_TIMEOUT_SECS:-${PULP_RUNNER_IDLE_TIMEOUT_SECS:-900}}"
BUILD_PARALLEL_LEVEL="${TARTCI_LINUX_BUILD_PARALLEL_LEVEL:-4}"
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=10 -o BatchMode=yes)
CURRENT_VM=""
CURRENT_VM_OWNED=0
CURRENT_RPID=""
CURRENT_RUNNER_PID=""
CURRENT_VM_LOGDIR=""
CURRENT_LOG_WRITER_PID=""
CURRENT_LOG_WRITER_CONNECTED=0
CURRENT_GUEST_AUTHENTICATED=0
CURRENT_BREAKER_RECORDED=0
CURRENT_STATE_DIR=""
CURRENT_LEASE_ACTIVE=0
CURRENT_JIT_REGISTERED=0
CURRENT_CLEANED_UP=1

note(){ printf '\033[36m• %s\033[0m\n' "$*" >&2; }
die(){ printf '\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
now_epoch(){ date +%s; }
elapsed(){ awk -v start="$1" -v end="$2" 'BEGIN { printf "%.1f", end - start }'; }
prefix_guest_log(){ [ -f "$1" ] && LC_ALL=C sed 's/^/[guest] /' "$1" >&2 || true; }
# Every value is made JSON-string-safe: quotes and backslashes become ', and
# control characters (a newline would split the JSONL record) become spaces.
tartci_incident_field(){ printf '%s' "$1" | LC_ALL=C tr '"\\\000-\037\177' "''                                  "; }
tartci_record_incident(){
  local kind detail file host runner
  kind="$(tartci_incident_field "$1")"
  detail="$(tartci_incident_field "$2")"
  host="$(tartci_incident_field "$(hostname -s 2>/dev/null || echo unknown)")"
  runner="$(tartci_incident_field "${TARTCI_QUEUE_LANE_ID:-tart-linux}")"
  file="${TARTCI_INCIDENTS_FILE:-$HOME/.tartci/state/incidents.jsonl}"
  mkdir -p "$(dirname "$file")" 2>/dev/null || true
  printf '{"ts":"%s","incident":"%s","host":"%s","runner":"%s","detail":"%s"}\n' \
    "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$kind" "$host" "$runner" "$detail" >>"$file" 2>/dev/null || true
}
linux_runner_breaker_call(){
  TARTCI_RUNNER_BREAKER_DIR="$LINUX_RUNNER_BREAKER_DIR" \
    python3 "$LINUX_RUNNER_BREAKER_SCRIPT" "$@"
}
# A refusal by GitHub is a fact about the golden. A below-floor result is only a
# fact about a lane's own minimum, so it is keyed apart and cannot stop a lane
# sharing the golden with a lower floor.
linux_runner_floor_key(){ printf '%s#floor-%s' "$GOLDEN" "${TARTCI_LINUX_MIN_RUNNER_VERSION:-none}"; }
linux_runner_breaker_check(){
  local action out rc key floor_key=""
  [ "${TARTCI_RUNNER_BREAKER:-1}" = 1 ] || return 0
  # A smoke run only boots and checks, never registers: it is how a repaired
  # golden is verified before the reset, and it never changes breaker state.
  [ "${SMOKE:-0}" = 1 ] && return 0
  # Read-only lookup of this golden's recorded block: it cannot be lost to a
  # failed state write. A state file that exists but cannot be read holds the boot.
  if [ -n "${TARTCI_LINUX_GOLDEN_CHECKS:-}" ]; then
    floor_key="$(linux_runner_floor_key)"
  fi
  for key in "$GOLDEN" ${floor_key:+"$floor_key"}; do
    rc=0
    linux_runner_breaker_call blocked --golden "$key" 2>/dev/null || rc=$?
    case "$rc" in
      0) note "runner_version_deprecated breaker is holding $key; no VM will boot (follow the Linux golden recovery procedure before resetting)"
         return 75;;
      2) note "ERROR runner breaker state unreadable ($LINUX_RUNNER_BREAKER_DIR); holding the Linux lane until it is repaired or reset"
         return 75;;
      3) ;;
      *) note "ERROR runner breaker lookup failed unexpectedly (rc=$rc); holding the Linux lane"
         return 75;;
    esac
  done
  if out="$(linux_runner_breaker_call check --golden "$GOLDEN" --floor-key "$floor_key" \
    --lane "${TARTCI_QUEUE_LANE_ID:-tart-linux-${TARTCI_RUNNER_SLOT:-$$}}" 2>/dev/null)" &&
    action="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["action"])' 2>/dev/null <<<"$out")"; then
    case "$action" in
      boot|probe) return 0;;
      backoff) note "runner breaker is holding the Linux lane; no VM will boot"
               return 75;;
    esac
  fi
  note "ERROR runner breaker did not return a usable decision ($LINUX_RUNNER_BREAKER_DIR); holding the Linux lane"
  return 75
}
# The breaker grants one lane a probe turn and holds every other lane back until
# that lane reports a result. A lane that is granted the turn but then launches
# no runner (no queued work, pool off, a failed pre-launch step) must hand it
# back, or it refreshes the grant forever while the others back off.
LINUX_RUNNER_LAUNCHED=0
linux_runner_breaker_cancel(){ # $1=reason
  [ "${TARTCI_RUNNER_BREAKER:-1}" = 1 ] || return 0
  [ "${SMOKE:-0}" = 1 ] && return 0
  [ "$LINUX_RUNNER_LAUNCHED" = 1 ] && return 0
  linux_runner_breaker_call cancel \
    --lane "${TARTCI_QUEUE_LANE_ID:-tart-linux-${TARTCI_RUNNER_SLOT:-$$}}" \
    --reason "$1" >/dev/null 2>&1 || true
}
linux_runner_retired_version(){ # $1=runner log: the version a trusted refusal names, or nothing
  [ -f "$1" ] || return 0
  PYTHONPATH="$TARTCI_ROOT/scripts" python3 - "$1" <<'PYTHON' 2>/dev/null || true
import sys
from runner_version import find_deprecated_before_job

with open(sys.argv[1], encoding="utf-8", errors="replace") as log:
    version = find_deprecated_before_job(log)
    if version:
        print(version)
PYTHON
}
linux_runner_listener_was_active(){ # $1=runner log: succeeds only on a line the listener itself wrote
  [ -f "$1" ] || return 1
  PYTHONPATH="$TARTCI_ROOT/scripts" python3 - "$1" <<'PYTHON' 2>/dev/null
import sys
from runner_version import listener_was_active

with open(sys.argv[1], encoding="utf-8", errors="replace") as log:
    sys.exit(0 if listener_was_active(log) else 1)
PYTHON
}
linux_runner_breaker_record_completion(){
  # The runner wrapper can exit 0 after printing the refusal. Only the part of
  # the log before the listener took a job is trusted: job output follows it.
  local version
  version="$(linux_runner_retired_version "$2")"
  if [ -z "$version" ] && ! linux_runner_listener_was_active "$2"; then
    return 0
  fi
  linux_runner_breaker_record_outcome "$1" "$version" "$GOLDEN"
}
linux_runner_breaker_record_outcome(){
  local vm="$1" version="${2:-}" key="${3:-$GOLDEN}" outcome=runner_not_deprecated out tripped name detail
  local lane="${TARTCI_QUEUE_LANE_ID:-tart-linux-${TARTCI_RUNNER_SLOT:-$$}}"
  if [ -n "$version" ]; then
    outcome=runner_version_deprecated
    if [ "$key" = "$GOLDEN" ]; then
      note "[$vm] runner_version_deprecated: GitHub retired v$version in $GOLDEN; update it (tartci doctor runner-age)"
    else
      note "[$vm] runner_below_floor: $GOLDEN carries v$version, below ${TARTCI_LINUX_MIN_RUNNER_VERSION:-the lane floor}. See golden-checks.log and the Linux breaker inventory in docs/runbook.md"
    fi
  fi
  [ "${TARTCI_RUNNER_BREAKER:-1}" = 1 ] || return 0
  [ "${SMOKE:-0}" = 1 ] && return 0
  # Neither retirement evidence nor streak resets may come from an unverified peer.
  if [ "${CURRENT_GUEST_AUTHENTICATED:-0}" != 1 ]; then
    if [ -n "$version" ]; then
      note "INCIDENT runner_retirement_unauthenticated golden=$key version=$version; current attempt fails, persistent breaker unchanged"
      tartci_record_incident runner_retirement_unauthenticated "golden=$key version=$version"
    fi
    return 0
  fi
  out="$(linux_runner_breaker_call record --outcome "$outcome" --lane "$lane" \
    --vm "$vm" --golden "$key" --version "$version" 2>/dev/null)" || {
    note "ERROR [$vm] runner breaker could not record $outcome ($LINUX_RUNNER_BREAKER_DIR); it cannot accumulate retirements until it is writable"
    tartci_record_incident runner_breaker_unwritable "golden=$key outcome=$outcome"
    return 0
  }
  [ "$outcome" = runner_version_deprecated ] || return 0
  while IFS=$'\t' read -r name detail; do
    [ -n "$name" ] && note "event=$name $detail"
  done < <(printf '%s' "$out" | python3 -c '
import json, sys
try:
    for name, detail in json.load(sys.stdin).get("events") or []:
        print("%s\t%s" % (name, detail))
except (TypeError, ValueError):
    pass
' 2>/dev/null)
  tripped="$(printf '%s' "$out" | python3 -c \
    'import json,sys; print(json.load(sys.stdin).get("tripped",False))' 2>/dev/null || printf false)"
  if [ "$tripped" = True ]; then
    detail="golden=$key version=$version"
    note "INCIDENT runner_version_deprecated $detail. Matching Linux boots are blocked."
    tartci_record_incident runner_version_deprecated "$detail"
    return 75
  fi
  return 0
}

# shellcheck source=providers/common/vm-lease.lib.sh
source "$TARTCI_ROOT/providers/common/vm-lease.lib.sh"
# shellcheck source=providers/common/vm-state.lib.sh
source "$TARTCI_ROOT/providers/common/vm-state.lib.sh"
# shellcheck source=providers/common/host-health.lib.sh
source "$TARTCI_ROOT/providers/common/host-health.lib.sh"
# shellcheck source=providers/common/admission-clean.lib.sh
source "$TARTCI_ROOT/providers/common/admission-clean.lib.sh"
# shellcheck source=providers/common/runner-assignment.lib.sh
source "$TARTCI_ROOT/providers/common/runner-assignment.lib.sh"
# shellcheck source=providers/tart-linux/lane-isolation.lib.sh
source "$TARTCI_ROOT/providers/tart-linux/lane-isolation.lib.sh"
# shellcheck source=providers/tart-linux/jit-attest.lib.sh
source "$TARTCI_ROOT/providers/tart-linux/jit-attest.lib.sh"

# Keep the supervisor's lane heartbeat separate from per-VM state. A Linux
# lane can spend its entire wait loop before a VM exists, so readiness needs a
# stable state file that survives lease denial and VM cleanup.
LINUX_HEARTBEAT_STATE_DIR="$(tartci_provider_state_dir tart-linux)"
LINUX_HEARTBEAT_RUNNER="${TARTCI_RUNNER_NAME:-${TARTCI_QUEUE_LANE_ID:-tart-linux-$$}}"
linux_heartbeat(){
  local phase="$1"
  TARTCI_STATE_LABELS="$LABELS" \
  TARTCI_STATE_REPO="$REPO" \
  TARTCI_STATE_SUPERVISOR_PID="$$" \
  TARTCI_STATE_SUPERVISOR_PID_STARTED_AT="$(tartci_pid_started_at "$$")" \
  tartci_write_vm_state tart-linux "$LINUX_HEARTBEAT_RUNNER" "" "$phase" persistent "$LINUX_HEARTBEAT_STATE_DIR"
}

# A job can run for most of an hour with no supervisor step between its start
# and its end, and a ready lane needs a heartbeat younger than five minutes. So
# while run_one owns a VM, a background child re-writes the persistent heartbeat
# with the `job-active` phase every TARTCI_LINUX_HEARTBEAT_KEEPALIVE_SECS (30;
# 0 = off). It stops when run_one returns and by itself once the supervisor is
# gone, so a killed supervisor cannot look alive. The per-VM state keeps the
# job's own phase; readiness reads the freshest heartbeat the supervisor wrote.
LINUX_KEEPALIVE_PID=""
linux_job_keepalive_stop(){
  [ -n "$LINUX_KEEPALIVE_PID" ] || return 0
  kill -TERM "$LINUX_KEEPALIVE_PID" 2>/dev/null || true
  wait "$LINUX_KEEPALIVE_PID" 2>/dev/null || true
  LINUX_KEEPALIVE_PID=""
}
linux_job_keepalive_start(){
  local interval="${TARTCI_LINUX_HEARTBEAT_KEEPALIVE_SECS:-30}" owner="$$"
  linux_job_keepalive_stop
  case "$interval" in ''|*[!0-9]*) return 0 ;; esac
  [ "$interval" -gt 0 ] || return 0
  (
    sleeper=""
    trap '[ -z "$sleeper" ] || kill "$sleeper" 2>/dev/null; exit 0' TERM
    while :; do
      sleep "$interval" & sleeper=$!
      wait "$sleeper" 2>/dev/null || true
      sleeper=""
      kill -0 "$owner" 2>/dev/null || exit 0
      linux_heartbeat job-active || true
    done
  ) </dev/null >/dev/null 2>&1 &
  LINUX_KEEPALIVE_PID=$!
}

MAX_JOB_SECS="${TARTCI_LINUX_MAX_JOB_SECS:-}"
MAX_LOG_BYTES=""
case "${TARTCI_LINUX_MAX_LOG_MB:-}" in
  ''|*[!0-9]*) ;;  # validated (and required for an isolated lane) below
  *) MAX_LOG_BYTES=$((TARTCI_LINUX_MAX_LOG_MB * 1048576)) ;;
esac
if [ "${TARTCI_LINUX_ISOLATED_LANE:-0}" = 1 ]; then
  # Nothing from the host's SSH setup reaches an isolated guest: no user or
  # system ssh config, no agent, no forwarding. The host key is used as the
  # client key only and is never copied in. ssh takes the first value of an
  # option, so the list is rebuilt rather than appended to. Host keys are
  # added per VM in run_one (isolated_pin_guest_host_key): until then every
  # ssh refuses, because no key is trusted.
  SSH_BASE_OPTS=(-F /dev/null -o LogLevel=ERROR -o ConnectTimeout=10 -o BatchMode=yes
    -o IdentitiesOnly=yes -o IdentityAgent=none -o ForwardAgent=no
    -o ClearAllForwardings=yes)
  SSH_OPTS=(${SSH_BASE_OPTS[@]+"${SSH_BASE_OPTS[@]}"} -o StrictHostKeyChecking=yes
    -o UserKnownHostsFile=/dev/null -o GlobalKnownHostsFile=/dev/null -o UpdateHostKeys=no)
  SSH_DENY_OPTS=(${SSH_OPTS[@]+"${SSH_OPTS[@]}"})
  unset SSH_AUTH_SOCK SSH_AGENT_PID
fi

# Isolated lane: make this clone generate fresh SSH host keys and read the new
# public key through the Tart guest agent (virtio, not the network), into a
# per-VM known_hosts file that every later ssh to this VM requires. A guest
# answering for this address on the bridge cannot present that key, and no two
# clones share one (the golden's own keys, possibly public, are never trusted).
isolated_pin_guest_host_key(){
  local vm="$1" logdir="$2" key="" ready=0 option
  for _ in $(seq 1 90); do
    tart exec "$vm" true >/dev/null 2>&1 && { ready=1; break; }
    sleep 2
  done
  [ "$ready" = 1 ] || { note "guest agent did not answer on $vm"; return 1; }
  tart exec "$vm" sudo -n sh -c \
    'rm -f /etc/ssh/ssh_host_*_key /etc/ssh/ssh_host_*_key.pub && ssh-keygen -A >/dev/null && { systemctl try-reload-or-restart ssh.service || true; }' \
    >"$logdir/host-key.log" 2>&1 || { note "host key regeneration failed on $vm"; return 1; }
  key="$(tart exec "$vm" cat /etc/ssh/ssh_host_ed25519_key.pub 2>>"$logdir/host-key.log" || true)"
  tartci_linux_write_vm_known_hosts "$logdir/known_hosts" "$key" 2>>"$logdir/host-key.log" || return 1
  SSH_OPTS=(${SSH_BASE_OPTS[@]+"${SSH_BASE_OPTS[@]}"})
  while IFS= read -r option; do
    SSH_OPTS+=("$option")
  done < <(tartci_linux_pinned_ssh_options "$logdir/known_hosts")
  printf 'TARTCI_DIAG guest_host_key=%s\n' "$(ssh-keygen -lf "$logdir/known_hosts" 2>/dev/null | awk '{print $2}')" >&2
}
SMOKE=0

discard_current_linux_vm(){
  # Every exit and every per-VM cleanup, including a one-shot run_one that
  # returns before launching, hands back an unused probe turn.
  linux_runner_breaker_cancel pre_launch
  tartci_pool_lock_release
  [ "$CURRENT_CLEANED_UP" = 0 ] || return 0
  CURRENT_CLEANED_UP=1
  if [ -n "$CURRENT_RUNNER_PID" ]; then
    kill -9 "$CURRENT_RUNNER_PID" 2>/dev/null || true
    wait "$CURRENT_RUNNER_PID" 2>/dev/null || true
  fi
  if [ -n "$CURRENT_LOG_WRITER_PID" ]; then
    exec 8>&-
    if [ "$CURRENT_LOG_WRITER_CONNECTED" = 0 ]; then
      kill "$CURRENT_LOG_WRITER_PID" 2>/dev/null || true
    fi
    wait "$CURRENT_LOG_WRITER_PID" 2>/dev/null || true
    rm -f "$CURRENT_VM_LOGDIR/runner-output.pipe"
  fi
  if [ -n "$CURRENT_VM_LOGDIR" ] && [ "$CURRENT_BREAKER_RECORDED" = 0 ]; then
    linux_runner_breaker_record_completion "$CURRENT_VM" "$CURRENT_VM_LOGDIR/runner-output.log" || true
  fi
  if [ -n "$CURRENT_RPID" ]; then
    kill -9 "$CURRENT_RPID" 2>/dev/null || true
    wait "$CURRENT_RPID" 2>/dev/null || true
  fi
  if [ "$CURRENT_VM_OWNED" = 1 ] && [ -n "$CURRENT_VM" ]; then
    tart stop "$CURRENT_VM" >/dev/null 2>&1 || true
    tart delete "$CURRENT_VM" >/dev/null 2>&1 || true
  fi
  if [ "$CURRENT_LEASE_ACTIVE" = 1 ]; then
    tartci_release_vm_lease
  fi
  if [ -n "$CURRENT_STATE_DIR" ] && [ -n "$CURRENT_VM" ]; then
    tartci_delete_vm_state "$CURRENT_VM" "$CURRENT_STATE_DIR"
  fi
  if [ "$CURRENT_JIT_REGISTERED" = 1 ] && [ -n "$CURRENT_VM" ]; then
    delete_linux_runner_registration "$CURRENT_VM" || true
  fi
  CURRENT_VM=""
  CURRENT_VM_OWNED=0
  CURRENT_RPID=""
  CURRENT_RUNNER_PID=""
  CURRENT_VM_LOGDIR=""
  CURRENT_LOG_WRITER_PID=""
  CURRENT_LOG_WRITER_CONNECTED=0
  CURRENT_BREAKER_RECORDED=0
  CURRENT_GUEST_AUTHENTICATED=0
  CURRENT_STATE_DIR=""
  CURRENT_LEASE_ACTIVE=0
  CURRENT_JIT_REGISTERED=0
  return 0
}

handle_linux_runner_signal(){
  discard_current_linux_vm
  trap - EXIT
  exit 143
}
trap handle_linux_runner_signal INT TERM
trap discard_current_linux_vm EXIT

linux_runner_authoritatively_busy(){
  local payload
  [ -n "$CURRENT_VM" ] || return 2
  payload="$("$GH_CLI" api --method GET "repos/$REPO/actions/runners" \
    -f per_page=10 -f "name=$CURRENT_VM" 2>/dev/null)" || return 2
  TARTCI_RUNNER_JSON="$payload" TARTCI_RUNNER_NAME="$CURRENT_VM" python3 - <<'PY'
import json
import os
import sys

try:
    runners = json.loads(os.environ["TARTCI_RUNNER_JSON"])["runners"]
except (KeyError, TypeError, ValueError):
    raise SystemExit(2)
name = os.environ["TARTCI_RUNNER_NAME"]
raise SystemExit(0 if any(r.get("name") == name and r.get("busy") is True for r in runners) else 1)
PY
}

delete_linux_runner_registration(){
  local name="$1" ids id attempt delete_failed
  for attempt in 1 2 3; do
    if ids="$("$GH_CLI" api --method GET "repos/$REPO/actions/runners" \
      -f per_page=10 -f "name=$name" \
      --jq ".runners[] | select(.name==\"$name\" and .busy==false) | .id" \
      2>/dev/null)"; then
      delete_failed=0
      for id in $ids; do
        "$GH_CLI" api -X DELETE "repos/$REPO/actions/runners/$id" \
          >/dev/null 2>&1 || delete_failed=1
      done
      if [ "$delete_failed" = 0 ]; then
        printf 'TARTCI_DIAG runner_registration_cleanup=confirmed name=%s attempt=%s\n' \
          "$name" "$attempt" >&2
        return 0
      fi
    fi
    printf 'TARTCI_DIAG runner_registration_cleanup=retry name=%s attempt=%s\n' \
      "$name" "$attempt" >&2
    [ "$attempt" = 3 ] || sleep 1
  done
  printf 'TARTCI_DIAG runner_registration_cleanup=exhausted name=%s attempts=3\n' \
    "$name" >&2
  return 1
}

runtime_emit_complete(){
  [ "${TARTCI_RUNTIME_MEASURE:-0}" = 1 ] || return 0
  local status="$1" failure_class="$2" exit_code="$3" runner_name="$4" vm_name="$5" timing_path="$6" log_dir="$7"
  python3 "$TARTCI_ROOT/scripts/runtime_measure.py" complete \
    --repo "$REPO" \
    --workflow "$WORKFLOW_NAME" \
    --provider tart-linux \
    --platform linux \
    --arch arm64 \
    --runner-name "$runner_name" \
    --vm-name "$vm_name" \
    --labels "$LABELS" \
    --golden "$GOLDEN" \
    --cache-mode unknown \
    --cache-mode-source unknown \
    --status "$status" \
    --failure-class "$failure_class" \
    --exit-code "$exit_code" \
    --timing-path "$timing_path" \
    --log-dir "$log_dir" \
    --gh-enrich \
    --json >/dev/null 2>&1 || note "runtime measurement emit failed (ignored)"
}
command -v tart >/dev/null 2>&1 || die "tart not installed"
# GitHub CLI for all API calls. Default `gh`; hosts authenticating as a GitHub
# App set TARTCI_GH_CLI=ghapp to move provider API traffic off the personal PAT
# (the per-poll calls are the dominant throttle). Exported so the inline python
# poller inherits it.
export TARTCI_GH_CLI="${TARTCI_GH_CLI:-gh}"
GH_CLI="$TARTCI_GH_CLI"
command -v "$GH_CLI" >/dev/null 2>&1 || die "GitHub CLI '$GH_CLI' (TARTCI_GH_CLI) not installed / authed (need admin to mint JIT config)"

PRINT_HOST_HEALTH=0
while [ $# -gt 0 ]; do case "$1" in
  --loop) LOOP=1; shift;;
  --once) LOOP=0; shift;;
  --smoke) LOOP=0; SMOKE=1; shift;;
  --golden) GOLDEN="$2"; shift 2;;
  --labels) LABELS="$2"; shift 2;;
  --repo) REPO="$2"; shift 2;;
  --print-host-health) PRINT_HOST_HEALTH=1; shift;;
  -h|--help) sed -n '2,30p' "$0"; exit 0;;
  *) die "unknown arg: $1";;
esac; done
case "$MAX_QUEUED_AGE_SECONDS" in ''|*[!0-9]*) MAX_QUEUED_AGE_SECONDS=0;; esac

WORKFLOW_ARGS=()
WORKFLOW_DISPLAY=""
if [ -n "$WORKFLOW_NAMES" ]; then
  # Runtime enrichment identifies the workflow from the assigned runner.
  WORKFLOW_NAME=""
  while IFS= read -r workflow; do
    workflow="${workflow%$'\r'}"
    [[ "$workflow" == *[![:space:]]* ]] || continue
    WORKFLOW_ARGS+=(--workflow "$workflow")
    WORKFLOW_DISPLAY="${WORKFLOW_DISPLAY:+$WORKFLOW_DISPLAY | }$workflow"
  done <<< "$WORKFLOW_NAMES"
  [ -n "$WORKFLOW_DISPLAY" ] || die "TARTCI_RUNNER_WORKFLOW_NAMES contains no workflow names"
else
  WORKFLOW_ARGS=(--workflow "$WORKFLOW_NAME")
  WORKFLOW_DISPLAY="$WORKFLOW_NAME"
fi

# Count queued jobs whose labels this runner can satisfy. Print ERR on a failed scan.
queued_work(){
  python3 "$TARTCI_ROOT/scripts/queue_scan.py" \
    --repo "$REPO" \
    ${WORKFLOW_ARGS[@]+"${WORKFLOW_ARGS[@]}"} \
    --labels "$LABELS" \
    --provider tart-linux \
    --lane-id "${TARTCI_QUEUE_LANE_ID:-tart-linux-${TARTCI_RUNNER_SLOT:-$$}}" \
    --state-file "${TARTCI_STATE_DIR:-$HOME/.tartci/state/linux}/queue-scan.json" \
    --shared-cache-file "${TARTCI_SHARED_QUEUE_CACHE:-$HOME/.tartci/state/queue-discovery.json}" \
    --max-age-seconds "$MAX_QUEUED_AGE_SECONDS" \
    --match-labels "$QUEUE_MATCH_LABELS" 2>/dev/null || echo ERR
}

run_one(){ # $1=iteration index (unique VM name without Date.now/rand)
  local i="$1" vm="linux-ephr-$$-$1" jit="" jit_runner_id="" lease_cores lease_mem lease_priority
  local build_parallel_effective
  local t_start t_booted t_runner_done t_done logdir run_status=0
  local state_dir rpid="" ip="" below_floor="" retired_version=""
  CURRENT_GUEST_AUTHENTICATED=0
  LINUX_RUNNER_LAUNCHED=0
  t_start="$(now_epoch)"
  linux_runner_breaker_check || return 75
  if ! tartci_pool_lock_absent; then
    note "[$i] pool transition lock exists before VM allocation — deferring without boot"
    return 75
  fi
  tartci_check_disk_floor_observed "$TART_HOME" tart-linux \
    "${TARTCI_QUEUE_LANE_ID:-tart-linux}" "${TARTCI_RUNNER_NAME:-$vm}" || return $?
  tartci_prepare_and_check_disk_root_observed "$LOGROOT" "" "" tart-linux \
    "${TARTCI_QUEUE_LANE_ID:-tart-linux}" "${TARTCI_RUNNER_NAME:-$vm}" || return $?
  logdir="$LOGROOT/$vm"
  tartci_prepare_and_check_disk_root_observed "$logdir" "" "" tart-linux \
    "${TARTCI_QUEUE_LANE_ID:-tart-linux}" "${TARTCI_RUNNER_NAME:-$vm}" || return $?
  # A reused log directory must not carry a previous VM's refusal into this one.
  if ! rm -f "$logdir/runner-output.log" "$logdir/runner-output.pipe"; then
    note "ERROR [$i] stale listener log could not be cleared; refusing this attempt"
    return 1
  fi
  state_dir="$(tartci_provider_state_dir tart-linux)"
  write_state(){
    TARTCI_STATE_LABELS="$LABELS" \
    TARTCI_STATE_REPO="$REPO" \
    TARTCI_STATE_SUPERVISOR_PID="$$" \
    TARTCI_STATE_SUPERVISOR_PID_STARTED_AT="$(tartci_pid_started_at "$$")" \
    TARTCI_STATE_VM_IP="$ip" \
    TARTCI_STATE_LOG_DIR="$logdir" \
    TARTCI_STATE_QEMU_PID="$rpid" \
    TARTCI_STATE_QEMU_PID_STARTED_AT="$(if [ -n "$rpid" ]; then tartci_pid_started_at "$rpid"; fi)" \
    tartci_write_vm_state tart-linux "$vm" "$vm" "$1" ephemeral "$state_dir"
  }
  mark_runner_assigned(){ write_state job-running; }
  lease_cores="$(tartci_vm_lease_cores tart-linux)"
  lease_mem="$(tartci_vm_lease_mem_mb tart-linux)"
  lease_priority="$(tartci_vm_lease_priority "$LABELS")"
  tartci_vm_lease_waiter_register "${TARTCI_QUEUE_LANE_ID:-tart-linux}" \
    "$lease_cores" tart-linux-vm "$lease_priority" "$LABELS" "$lease_mem"
  CURRENT_VM="$vm"
  CURRENT_STATE_DIR="$state_dir"
  CURRENT_LEASE_ACTIVE=1
  CURRENT_CLEANED_UP=0
  tartci_acquire_vm_lease "$vm" "$lease_cores" "tart-linux-vm" "$lease_priority" "$LABELS" "$lease_mem" "$TART_HOME" \
    tart-linux "${TARTCI_QUEUE_LANE_ID:-tart-linux}" "${TARTCI_RUNNER_NAME:-$vm}" || {
    local lease_rc=$?
    discard_current_linux_vm
    return "$lease_rc"
  }
  lease_cores="${TARTCI_ACTIVE_VM_LEASE_CORES:-$lease_cores}"
  lease_mem="${TARTCI_ACTIVE_VM_LEASE_MEM_MB:-$lease_mem}"
  build_parallel_effective="$BUILD_PARALLEL_LEVEL"
  if [ "$build_parallel_effective" -gt "$lease_cores" ]; then
    build_parallel_effective="$lease_cores"
  fi
  write_state preparing

  note "[$i] clone $GOLDEN → $vm (CoW) + boot ($(tartci_linux_host_cache_enabled && printf 'host ccache mounted' || printf 'no host mount'))"
  # The name is unique to this supervisor/iteration. Claim it before the
  # foreground clone so a TERM delivered at clone completion cannot strand it.
  CURRENT_VM_OWNED=1
  if ! tartci_vm_lease_guard_run tart clone "$GOLDEN" "$vm"; then
    discard_current_linux_vm
    runtime_emit_complete fail boot_failed 1 "$vm" "$vm" "" "$logdir"
    return 1
  fi
  CURRENT_VM_LOGDIR="$logdir"
  if ! tartci_set_tart_vm_size "$vm" "$lease_cores" "$lease_mem"; then
    note "[$i] failed to size $vm to lease cores=$lease_cores mem_mb=${lease_mem:-golden}"
    discard_current_linux_vm
    runtime_emit_complete fail boot_failed 1 "$vm" "$vm" "" "$logdir"
    return 1
  fi
  if tartci_linux_host_cache_enabled; then
    tartci_prepare_disk_root "$CACHE_ROOT/ccache-linux" || {
      discard_current_linux_vm
      runtime_emit_complete fail cache_setup_failed 1 "$vm" "$vm" "" "$logdir"
      return 1
    }
  fi
  local boot_log; boot_log="$logdir/tart-run.log"
  # Host cache mount and guest network come from lane-isolation.lib.sh: an
  # isolated lane mounts nothing from the host and boots under Softnet.
  local run_options=() run_option
  while IFS= read -r run_option; do
    [ -n "$run_option" ] && run_options+=("$run_option")
  done < <(tartci_linux_tart_run_options "$CACHE_ROOT/ccache-linux")
  # Logged so the lane's own log proves how each VM was booted.
  note "[$i] tart run options: ${run_options[*]:-<none>}"
  tartci_vm_lease_guard_exec tart run --no-graphics ${run_options[@]+"${run_options[@]}"} "$vm" >"$boot_log" 2>&1 & rpid=$!
  CURRENT_RPID="$rpid"
  write_state booting

  for _ in $(seq 1 60); do ip="$(tart ip "$vm" 2>/dev/null || true)"; [ -n "$ip" ] && break; sleep 2; done
  if [ -z "$ip" ]; then
    note "[$i] no IP after 120s — last lines of \`tart run\` ($boot_log):"; tail -3 "$boot_log" >&2 2>/dev/null || true
    discard_current_linux_vm
    runtime_emit_complete fail boot_failed 1 "$vm" "$vm" "" "$logdir"
    return 1
  fi
  write_state booted
  if [ "${TARTCI_LINUX_ISOLATED_LANE:-0}" = 1 ]; then
    SSH_OPTS=(${SSH_DENY_OPTS[@]+"${SSH_DENY_OPTS[@]}"})
    if ! isolated_pin_guest_host_key "$vm" "$logdir"; then
      note "[$i] could not pin $vm's host key through the guest agent — discarding VM before any SSH"
      prefix_guest_log "$logdir/host-key.log"
      discard_current_linux_vm
      runtime_emit_complete fail host_key_failed 1 "$vm" "$vm" "" "$logdir"
      return 1
    fi
  fi
  local sshok=0
  for _ in $(seq 1 90); do ssh -n ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" true 2>/dev/null && { sshok=1; break; }; sleep 2; done
  if [ "$sshok" != 1 ]; then
    note "[$i] no SSH on $vm after 180s — discarding (won't run a job on an unreachable VM)"
    if [ "${TARTCI_LINUX_ISOLATED_LANE:-0}" = 1 ]; then
      tartci_record_incident guest_identity_unverified "vm=$vm pinned SSH verification failed; no persistent retirement record"
    fi
    discard_current_linux_vm
    runtime_emit_complete fail ssh_failed 1 "$vm" "$vm" "" "$logdir"
    return 1
  fi
  # Successful SSH with this boot's virtio pin proves identity. Non-isolated
  # lanes retain their transport but cannot write persistent retirement state.
  if [ "${TARTCI_LINUX_ISOLATED_LANE:-0}" = 1 ]; then
    CURRENT_GUEST_AUTHENTICATED=1
  fi
  t_booted="$(now_epoch)"
  if tartci_linux_guest_harden_enabled; then
    write_state guest-harden
    if ! ssh ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" "bash -s" \
      <"$TARTCI_ROOT/providers/tart-linux/guest-harden.sh" \
      >"$logdir/guest-harden.log" 2>&1; then
      note "[$i] guest hardening not proved (password login) — discarding VM before any runner is registered"
      prefix_guest_log "$logdir/guest-harden.log"
      discard_current_linux_vm
      runtime_emit_complete fail guest_harden_failed 1 "$vm" "$vm" "" "$logdir"
      return 1
    fi
    prefix_guest_log "$logdir/guest-harden.log"
    # Prove from the host that the RUNNING sshd offers publickey only: an
    # attempt with no method makes the server list what it would accept.
    local auth_probe
    auth_probe="$(ssh -n -v ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -o PreferredAuthentications=none \
      -o PubkeyAuthentication=no -o NumberOfPasswordPrompts=0 \
      "$VM_USER@$ip" true 2>&1 || true)"
    printf '%s\n' "$auth_probe" | grep 'Authentications that can continue' >"$logdir/auth-probe.log" || true
    if ! printf '%s\n' "$auth_probe" | tartci_linux_offers_publickey_only; then
      note "[$i] guest sshd offers more than publickey (or did not answer) — discarding VM before any runner is registered"
      prefix_guest_log "$logdir/auth-probe.log"
      discard_current_linux_vm
      runtime_emit_complete fail guest_harden_failed 1 "$vm" "$vm" "" "$logdir"
      return 1
    fi
    note "[$i] guest sshd offers publickey only"
  fi
  if [ -n "${TARTCI_LINUX_GOLDEN_CHECKS:-}" ]; then
    write_state golden-checks
    if ! ssh ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" \
      "bash -s -- '$TARTCI_LINUX_GOLDEN_CHECKS' '$TARTCI_LINUX_MIN_RUNNER_VERSION' '$SUPERVISOR_KEY_BLOB'" \
      <"$TARTCI_ROOT/providers/tart-linux/golden-checks.sh" \
      >"$logdir/golden-checks.log" 2>&1; then
      note "[$i] golden checks failed — discarding VM before any runner is registered"
      prefix_guest_log "$logdir/golden-checks.log"
      # A golden below the version floor is a retired runner too: no listener runs,
      # so the breaker is fed from the structured check line, not a runner log.
      below_floor="$(sed -n 's/^TARTCI_GOLDEN_CHECK RUNNER_BELOW_FLOOR version=\([0-9][0-9.]*\)$/\1/p' \
        "$logdir/golden-checks.log" 2>/dev/null | head -n 1)"
      if [ -n "$below_floor" ]; then
        CURRENT_BREAKER_RECORDED=1
        linux_runner_breaker_record_outcome "$vm" "$below_floor" "$(linux_runner_floor_key)" || true
      fi
      discard_current_linux_vm
      runtime_emit_complete fail golden_check_failed 1 "$vm" "$vm" "" "$logdir"
      return 1
    fi
    prefix_guest_log "$logdir/golden-checks.log"
    linux_runner_breaker_record_outcome "$vm" "" "$(linux_runner_floor_key)"
  fi
  if [ "$SMOKE" = 1 ]; then
    note "[$i] smoke: boot, hardening and golden checks passed; discarding VM without registering a runner"
    discard_current_linux_vm
    return 0
  fi
  if tartci_linux_host_cache_enabled; then
    write_state cache-setup
    if ! ssh ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" \
      "sudo mkdir -p /mnt/host && \
       (sudo mount -t virtiofs com.apple.virtio-fs.automount /mnt/host 2>/dev/null || mountpoint -q /mnt/host) && \
       bash -s -- /mnt/host/ccache" \
      <"$TARTCI_ROOT/providers/tart-linux/prepare-ccache.sh" \
      >"$logdir/ccache-setup.log" 2>&1; then
      note "[$i] host ccache binding failed — refusing to launch a silently cold JIT runner"
      prefix_guest_log "$logdir/ccache-setup.log"
      discard_current_linux_vm
      runtime_emit_complete fail cache_setup_failed 1 "$vm" "$vm" "" "$logdir"
      return 1
    fi
    prefix_guest_log "$logdir/ccache-setup.log"
  fi

  if tartci_admission_clean_enabled; then
    local admission_json="" admission_rc=0
    write_state admission-check
    if admission_json="$(tartci_admission_clean "$REPO" "$LABELS")"; then
      admission_rc=0
    else
      admission_rc=$?
    fi
    [ -z "$admission_json" ] \
      || printf '%s\n' "$admission_json" >"$logdir/admission-clean.json"
    if [ "$admission_rc" -ne 0 ]; then
      write_state "$([ "$admission_rc" -eq 3 ] && printf admission-deferred || printf admission-error)"
      local admission_detail
      admission_detail="$(tartci_admission_clean_detail "$admission_json")" \
        || admission_detail="reason=unreadable"
      note "[$i] Shipyard admission $([ "$admission_rc" -eq 3 ] && printf deferred || printf failed) — discarding unregistered VM and backing off ($admission_detail)"
      discard_current_linux_vm
      return "$admission_rc"
    fi
  fi

  if ! tartci_pool_lock_acquire; then
    note "[$i] pool transition busy before JIT mint — discarding unassigned VM"
    discard_current_linux_vm
    return 75
  fi
  if ! tartci_pool_admission_open_linux; then
    tartci_pool_lock_release
    note "[$i] pool $(tartci_pool_read_state) before JIT mint — discarding unassigned VM"
    discard_current_linux_vm
    return 75
  fi
  note "[$i] admission clean — minting JIT runner config (labels=$LABELS, ephemeral)"
  local label_args=(); local l; IFS=',' read -ra _ls <<< "$LABELS"
  for l in ${_ls[@]+"${_ls[@]}"}; do label_args+=(-f "labels[]=$l"); done
  # Claim uncertain-outcome cleanup before the state-creating POST. If GitHub
  # creates the registration but the response is lost, teardown still queries
  # and removes this exact non-busy name.
  CURRENT_JIT_REGISTERED=1
  # One line: the GitHub runner id, a space, the JIT config (never logged).
  jit="$("$GH_CLI" api -X POST "repos/$REPO/actions/runners/generate-jitconfig" \
        -f "name=$vm" -F "runner_group_id=$RUNNER_GROUP_ID" ${label_args[@]+"${label_args[@]}"} \
        --jq '"\(.runner.id) \(.encoded_jit_config)"')" || {
    tartci_pool_lock_release
    note "[$i] JIT config mint failed — discarding VM"
    discard_current_linux_vm
    return 1
  }
  jit_runner_id="${jit%% *}"
  jit="${jit#* }"
  if [ -z "$jit" ] || [ "$jit" = null ]; then
    tartci_pool_lock_release
    note "[$i] empty JIT config — discarding VM"
    discard_current_linux_vm
    return 1
  fi
  if tartci_jit_attest_enabled; then
    # Sign this runner's GitHub id for the job's preflight (jit-attest.lib.sh),
    # only now that the guest passed its isolation checks. Fail closed: a lane
    # that attests never launches a runner without one.
    if ! tartci_jit_attest_sign "$logdir" "$REPO" "${TARTCI_QUEUE_LANE_ID:-tart-linux}" \
        "$jit_runner_id" "$vm" "$LABELS" "$GOLDEN" "$IDLE_TIMEOUT" \
      || ! ssh ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" \
        "sudo -n install -d -m 0755 -o root -g root $TARTCI_JIT_ATTEST_GUEST_DIR && cat > /tmp/tartci-attest.\$\$ && sudo -n install -m 0644 -o root -g root /tmp/tartci-attest.\$\$ $TARTCI_JIT_ATTEST_GUEST_DIR/jit-attestation && rm -f /tmp/tartci-attest.\$\$" \
        <"$logdir/jit-attestation" >>"$logdir/jit-attest.log" 2>&1 \
      || ! ssh ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" \
        "cat > /tmp/tartci-attest.\$\$ && sudo -n install -m 0644 -o root -g root /tmp/tartci-attest.\$\$ $TARTCI_JIT_ATTEST_GUEST_DIR/jit-attestation.sig && rm -f /tmp/tartci-attest.\$\$" \
        <"$logdir/jit-attestation.sig" >>"$logdir/jit-attest.log" 2>&1; then
      tartci_pool_lock_release
      note "[$i] JIT attestation not signed or not delivered — discarding VM before the runner starts"
      prefix_guest_log "$logdir/jit-attest.log"
      discard_current_linux_vm
      return 1
    fi
    note "[$i] JIT attestation signed for runner id $jit_runner_id ($vm)"
  fi
  note "[$i] vm $vm up at $ip — launching JIT runner (assignment_timeout=${IDLE_TIMEOUT}s, build_parallel=${build_parallel_effective}, one job)"
  write_state idle-wait

  local runner_log_target="$logdir/runner-output.log"
  if [ -n "$MAX_LOG_BYTES" ]; then
    runner_log_target="$logdir/runner-output.pipe"
    if ! mkfifo "$runner_log_target"; then
      discard_current_linux_vm
      return 1
    fi
    tartci_linux_capped_writer "$logdir/runner-output.log" "$MAX_LOG_BYTES" <"$runner_log_target" &
    CURRENT_LOG_WRITER_PID=$!
  fi
  # Keep the capped writer waitable so teardown can classify the complete log.
  if ! exec 8>"$runner_log_target"; then
    discard_current_linux_vm
    return 1
  fi
  CURRENT_LOG_WRITER_CONNECTED=1

  # Write the JIT config and run the agent once. A JIT runner processes exactly
  # one job and deregisters. The host cache binding above is mandatory so a
  # mount regression cannot silently turn every ephemeral job cold.
  # ccache reads its config from CCACHE_CONFIGPATH instead of the shared
  # cache directory any guest can write (see tart-macos/lane-cache-root.lib.sh).
  ssh -n ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" \
    "printf '%s' '$jit' > ~/jit.cfg && \
     mkdir -p ~/.config/ccache && touch ~/.config/ccache/tartci.conf && \
     export CCACHE_CONFIGPATH=\"\$HOME/.config/ccache/tartci.conf\" && \
     cd ~/actions-runner && \
     touch .env && awk -F= '\$1 !~ /^(CCACHE_DEPEND|CCACHE_NODEPEND|CCACHE_COMPILERCHECK|CCACHE_CONFIGPATH)$/' .env > .env.tartci && \
     printf '%s\n' 'CCACHE_NODEPEND=true' 'CCACHE_COMPILERCHECK=content' >> .env.tartci && \
     printf 'CCACHE_CONFIGPATH=%s\n' \"\$HOME/.config/ccache/tartci.conf\" >> .env.tartci && mv .env.tartci .env && \
     export CCACHE_DIR=\"\$HOME/.ccache\" && \
     export CCACHE_NODEPEND=true CCACHE_COMPILERCHECK=content && unset CCACHE_DEPEND && \
     export CMAKE_BUILD_PARALLEL_LEVEL='$build_parallel_effective' && \
     printf 'TARTCI_DIAG ccache_dir=%s\n' \"\$CCACHE_DIR\" && \
     printf 'TARTCI_DIAG cmake_build_parallel_level=%s\n' \"\$CMAKE_BUILD_PARALLEL_LEVEL\" && \
     umask 0022 && runner_umask=\"\$(umask)\" && printf 'TARTCI_DIAG runner_umask=%s\n' \"\$runner_umask\" && \
     [ \"\$runner_umask\" = 0022 ] && ./run.sh --jitconfig \"\$(cat ~/jit.cfg)\"" \
    >&8 2>&1 8>&- &
  CURRENT_RUNNER_PID=$!
  LINUX_RUNNER_LAUNCHED=1
  exec 8>&-
  if ! tartci_pool_lock_handoff_to_listener "$CURRENT_RUNNER_PID"; then
    note "[$i] listener exited before pool transition handoff"
    discard_current_linux_vm
    return 1
  fi
  if tartci_monitor_runner_assignment \
    "$CURRENT_RUNNER_PID" "$logdir/runner-output.log" "$IDLE_TIMEOUT" \
    discard_current_linux_vm 5 mark_runner_assigned \
    linux_runner_authoritatively_busy "$MAX_JOB_SECS"; then
    run_status=0
  else
    run_status=$?
  fi
  tartci_pool_lock_release
  t_runner_done="$(now_epoch)"
  if [ -n "$MAX_LOG_BYTES" ]; then
    # The job writes this file; copy only a bounded tail into the lane log.
    tail -c 262144 "$logdir/runner-output.log" 2>/dev/null | LC_ALL=C sed 's/^/[guest] /' >&2 || true
  else
    prefix_guest_log "$logdir/runner-output.log"
  fi

  if [ "$run_status" -eq 124 ] && [ "$TARTCI_RUNNER_WAS_ASSIGNED" = 0 ]; then
    note "[$i] runner assignment timeout — unassigned JIT runner and VM discarded"
  elif [ "$run_status" -eq 125 ] && [ "$TARTCI_RUNNER_WAS_ASSIGNED" = 1 ]; then
    note "[$i] job ran past TARTCI_LINUX_MAX_JOB_SECS=${MAX_JOB_SECS}s — runner killed and VM discarded"
  elif [ "$run_status" -ne 0 ]; then
    note "[$i] runner exited non-zero (job failure or no job) — VM discarded"
  fi
  t_done="$(now_epoch)"
  {
    printf 'phase\tseconds\n'
    printf 'boot_to_ssh\t%s\n' "$(elapsed "$t_start" "$t_booted")"
    printf 'runner_process\t%s\n' "$(elapsed "$t_booted" "$t_runner_done")"
    printf 'cleanup\t%s\n' "$(elapsed "$t_runner_done" "$t_done")"
    printf 'total\t%s\n' "$(elapsed "$t_start" "$t_done")"
  } >"$logdir/timing.tsv"
  note "[$i] timing: boot=$(elapsed "$t_start" "$t_booted")s runner=$(elapsed "$t_booted" "$t_runner_done")s total=$(elapsed "$t_start" "$t_done")s diagnostics=$logdir"
  retired_version="$(linux_runner_retired_version "$logdir/runner-output.log")"
  if [ -n "$retired_version" ]; then
    # The wrapper can exit 0 after the refusal, but no job ran: report the failure.
    runtime_emit_complete fail runner_nonzero 1 "$vm" "$vm" "$logdir/timing.tsv" "$logdir"
    return 1
  elif [ "$run_status" -eq 124 ] && [ "$TARTCI_RUNNER_WAS_ASSIGNED" = 0 ]; then
    runtime_emit_complete fail idle_timeout "$run_status" "$vm" "$vm" "$logdir/timing.tsv" "$logdir"
  elif [ "$run_status" -eq 125 ] && [ "$TARTCI_RUNNER_WAS_ASSIGNED" = 1 ]; then
    runtime_emit_complete fail max_job_time "$run_status" "$vm" "$vm" "$logdir/timing.tsv" "$logdir"
  elif [ "$run_status" -eq 0 ]; then
    runtime_emit_complete pass unknown 0 "$vm" "$vm" "$logdir/timing.tsv" "$logdir"
  else
    runtime_emit_complete fail source_failure "$run_status" "$vm" "$vm" "$logdir/timing.tsv" "$logdir"
  fi
  return "$run_status"
}

i=0
[ "$PRINT_HOST_HEALTH" = 1 ] && { tartci_host_health_yield; exit 0; }
tartci_validate_runner_idle_timeout "$IDLE_TIMEOUT" \
  || die "invalid Linux runner assignment timeout configuration"
tartci_validate_bounded_positive_integer \
  TARTCI_LINUX_BUILD_PARALLEL_LEVEL "$BUILD_PARALLEL_LEVEL" 64 \
  || die "invalid Linux build parallelism configuration"
tartci_validate_admission_clean_config "$REPO" "$LABELS" \
  || die "invalid required Shipyard admission-clean configuration"
# Fail closed on any malformed or (for an isolated lane) missing isolation
# setting, before a VM, a lease or a registration exists.
if ! lane_problems="$(tartci_linux_lane_config_problems "$LABELS" \
    "${TARTCI_RUNNER_WORKFLOW_NAME:-}" "$(tartci_vm_lease_priority "$LABELS")")"; then
  printf '%s\n' "$lane_problems" >&2
  die "invalid Linux lane isolation configuration"
fi
if [ "$SMOKE" = 1 ] && [ "${TARTCI_LINUX_ISOLATED_LANE:-0}" != 1 ]; then
  die "--smoke proves an isolated lane's checks; it needs the lane's environment (TARTCI_LINUX_ISOLATED_LANE=1)"
fi
if tartci_jit_attest_enabled; then
  attest_problem="$(tartci_jit_attest_key_problem)" \
    || die "invalid JIT attestation configuration: $attest_problem"
fi
if tartci_linux_guest_softnet; then
  softnet_problem="$(tartci_linux_softnet_preflight)" \
    || die "Softnet cannot run as root for this lane: $softnet_problem"
fi
# The supervisor's public key: golden checks require it to be the guest's
# only authorized key.
SUPERVISOR_KEY_BLOB=""
if [ -n "${TARTCI_LINUX_GOLDEN_CHECKS:-}" ]; then
  SUPERVISOR_KEY_BLOB="$(awk 'NR == 1 { print $2 }' "$SSH_KEY_PRIV.pub" 2>/dev/null || true)"
  printf '%s' "$SUPERVISOR_KEY_BLOB" | grep -Eq '^[A-Za-z0-9+/]+={0,2}$' \
    || die "golden checks need the supervisor public key at $SSH_KEY_PRIV.pub"
fi

if [ "$LOOP" = 1 ]; then
  # Only a loop supervisor owns a persistent heartbeat. One-shot and smoke runs
  # never write one, so an exit cannot leave a dead entry for readiness to read.
  linux_heartbeat waiting || die "failed to write Linux supervisor heartbeat"
  note "ephemeral Linux runner LOOP (Ctrl-C to stop); golden=$GOLDEN labels=$LABELS assignmentTimeout=${IDLE_TIMEOUT}s buildParallel=${BUILD_PARALLEL_LEVEL} maxQueuedAge=${MAX_QUEUED_AGE_SECONDS}s queueMatchLabels=$QUEUE_MATCH_LABELS host_vitals_yield=${TARTCI_HOST_VITALS_YIELD:-<off>}"
  # Scan-blindness self-heal: `queued_work` prints ERR when the gh queue scan fails; treating
  # that as 0 silently idles the supervisor while jobs pile up. Count consecutive blind polls
  # and self-restart after a sustained window so launchd (KeepAlive) respawns with fresh gh
  # auth (the loop is idle at the top — run_one blocks — so nothing in flight is lost).
  blind=0
  BLIND_MAX="${TARTCI_SCAN_BLIND_MAX:-$(( (180 + POLL - 1) / POLL ))}"
  while true; do
    if ! linux_runner_breaker_check; then
      linux_heartbeat runner-version-deprecated || true
      sleep "$POLL"
      continue
    fi
    if ! tartci_pool_admission_open_linux; then
      note "pool $(tartci_pool_read_state) — no new Linux admission; waiting ${POLL}s"
      linux_runner_breaker_cancel pool_off
      linux_heartbeat pool-off || true
      sleep "$POLL"
      continue
    fi
    q="$(queued_work)"
    if ! printf '%s' "$q" | grep -qxE '[0-9]+'; then
      blind=$((blind + 1))
      note "SCAN BLIND (gh queue scan failed) ${blind}/${BLIND_MAX} — NOT idling as empty"
      if [ "$blind" -ge "$BLIND_MAX" ]; then
        note "SCAN BLIND ~$((blind * POLL))s — self-restarting for fresh gh auth (launchd KeepAlive respawns)"
        exit 75
      fi
      linux_runner_breaker_cancel scan_blind
      linux_heartbeat scan-blind || true
      sleep "$POLL"; continue
    fi
    blind=0
    # Host-health yield: only worth probing when we actually have work to boot.
    # Cheap local check (no gh call), fail-open, and 0 when the feature is off.
    hh=0
    [ "${q:-0}" -gt 0 ] && hh="$(tartci_host_health_yield)"
    if [ "${q:-0}" -gt 0 ] && [ "${hh:-0}" -eq 0 ]; then
      i=$((i+1)); note "[$i] queued=$q host_health_yield=$hh → booting ephemeral Linux VM"
      linux_job_keepalive_start
      if run_one "$i"; then
        linux_job_keepalive_stop; linux_heartbeat waiting || true
      else
        linux_job_keepalive_stop; linux_runner_breaker_cancel pre_launch; linux_heartbeat waiting-lease || true; sleep "$POLL"
      fi
    elif [ "${q:-0}" -gt 0 ]; then
      note "host saturated (host_health_yield=1) — deferring boot ${POLL}s (queued=$q)"; linux_runner_breaker_cancel host_saturated; linux_heartbeat waiting-lease || true; sleep "$POLL"
    else
      note "waiting ${POLL}s (queued=$q, workflows: $WORKFLOW_DISPLAY)"; linux_runner_breaker_cancel no_demand; linux_heartbeat waiting || true; sleep "$POLL"
    fi
  done
else
  tartci_pool_admission_open || die "pool $(tartci_pool_read_state): refusing one-shot admission"
  if [ "$SMOKE" = 1 ]; then
    note "ephemeral Linux runner SMOKE (boot and checks only, no registration); golden=$GOLDEN labels=$LABELS"
  else
    note "ephemeral Linux runner ONCE; golden=$GOLDEN labels=$LABELS"
  fi
  run_one 1
fi
