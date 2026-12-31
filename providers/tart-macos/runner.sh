#!/usr/bin/env bash
# tart-macos/runner.sh — ephemeral, per-job GitHub Actions runner on Tart macOS.
# It mints a single-job JIT config, boots a fresh clone, runs the Actions agent
# once, emits state/heartbeat/events, then tears everything down. Defaults are
# pilot-safe (`pulp-build-vm`, not required `pulp-build`).
# `--print-queue` reports queued jobs whose requested labels are satisfiable by
# the configured runner labels; it is a safe preflight for the loop gate. It prints
# the queued COUNT on a successful scan (`0` = genuinely idle), or the sentinel `ERR`
# when the gh scan itself FAILS (rate-limit / timeout / degraded token / network) — so a
# failed poll is never misread as an empty queue. On sustained blindness (ERR for
# ~TARTCI_SCAN_BLIND_MAX polls ≈ 3 min) the loop self-restarts via `exit 75` (launchd
# KeepAlive respawns → fresh auth), instead of idling silent for hours (a real 5h wedge).
# One lane may watch multiple exact workflow names by setting newline-delimited
# TARTCI_RUNNER_WORKFLOW_NAMES. The plural setting replaces the legacy singular
# TARTCI_RUNNER_WORKFLOW_NAME; the singular setting remains the default.
# Ordered workflow tiers (opt-in): TARTCI_RUNNER_WORKFLOW_TIERS contains one
# `class-label|exact workflow name` entry per line. A matching optional
# TARTCI_RUNNER_WORKFLOW_TIER_GROUPS map contains `class-label|runner-group-id`
# entries, allowing protected merge-group jobs to use an organization group
# while PR-head jobs register at repository scope. First-seen labels are
# the priority order; workflows sharing a class label share one FIFO
# class. The runner scans each class in order and registers its JIT runner with
# only the selected class labels, so GitHub cannot assign lower-priority work to
# a runner reserved for a higher-priority class. Before minting a lower-tier JIT
# config, the supervisor rechecks every higher tier and discards the still-
# unregistered VM if higher-priority demand arrived during boot.
# Exclusive event-class assignment V2 is staged with
# TARTCI_RUNNER_ASSIGNMENT_MODE=legacy|observe|event-class-v2. `legacy` is the
# code default. `observe` preserves legacy minting while logging legacy/V2
# parity. V2 strips TARTCI_ASSIGNMENT_V2_OMIT_LABELS from the base, advertises
# exactly one allowed class, requires that class on the queued job, consumes all
# run/job pages fail closed, and freshly rechecks higher + selected demand at
# the final pre-mint boundary. See docs/assignment-v2-rollout.md.
# Work-conserving idle retarget (opt-in, V2 only): a registered runner serves
# exactly one class. TARTCI_ASSIGNMENT_V2_IDLE_RETARGET_SECS=N (0 = off) makes
# a runner that has sat unassigned for N seconds re-observe both classes; when
# its own class has no queued job at all and another class has admissible
# demand, the runner is discarded and the supervisor returns to its ordered
# selection, so the slot serves the waiting class instead of idling to the
# full idle timeout. Uncertainty holds; merge-group still wins when both wait.
# `--print-idle-retarget <tier>` reports that decision as a safe preflight.
# Pre-clone demand check (opt-in, V2 only): TARTCI_ASSIGNMENT_V2_PRE_CLONE_CHECK=1
# re-asks the pre-mint question live immediately before the clone and skips
# the clone when the selected class is proven empty or a preferred class
# waits; an uncertain scan clones as before. `--print-pre-clone-selection
# <tier>` reports that decision as a safe preflight.
# Pre-mint hold (V2 only): a booted VM whose class lost its job, with no other
# class waiting, is held for one more demand scan after
# TARTCI_ASSIGNMENT_V2_PRE_MINT_HOLD_SECS (default 25, 0-60, 0 = off) and serves
# whichever class then admits, instead of being discarded at once.
# Per-slot class preference (opt-in, V2 only): TARTCI_ASSIGNMENT_V2_TIER_ORDER
# is a comma-separated permutation of the configured class labels. Selection,
# pre-mint admission, and idle retarget consult classes in that order instead
# of TARTCI_RUNNER_WORKFLOW_TIERS order; tier numbers stay the configured index,
# so events, runner groups and lease priority keep one meaning per class. Empty
# (the default) is the configured order, byte for byte.
# Fallback lane (opt-in, V2 only): TARTCI_FALLBACK_PEERS names the preferred
# hosts (`host_id=ssh-target`, comma or newline separated). While a class has
# queued work younger than TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS, the lane asks
# each preferred host for its free, leasable gate slots (`tartci pool supply`)
# and boots now only when queued demand exceeds what they and this host's
# sibling lanes already cover. Unknown or stale peer state keeps the minimum
# age rule, which stays the upper bound on the delay. Empty = off.
# `--print-fallback-decision <tier>` prints that decision as a safe preflight.
# Priority-aware idle gate (opt-in): set TARTCI_YIELD_TO_WORKFLOW_NAME +
# TARTCI_YIELD_TO_LABELS to make a SECONDARY lane yield its VM slot to a
# higher-priority lane. When set, the loop boots only when that priority lane
# has NO queued/in-progress work (in addition to the usual queue + cap checks),
# so on a shared-cap host (e.g. Apple's 2-running-macOS-guest limit) a long
# advisory job can never starve the required gate. Unset = no yielding, so the
# primary gate runner and existing lanes are byte-for-byte unchanged.
# `--print-priority-demand` reports that yield count (0 when the feature is off);
# a safe preflight for the gate.
# Bounded yield (opt-in): TARTCI_YIELD_MAX_WAIT_SECONDS=N (N>0) caps how long the
# idle gate above may hold this lane back. Once one of THIS lane's own queued
# jobs, in the class it selected, has been queued for at least N seconds (by the
# job's created_at), the lane stops yielding and takes a free slot on the next
# poll even while priority demand is non-zero. The host cap still applies: the
# bound only lifts the priority yield, never the slot claim or host-health yield.
# Unset/0 = unbounded yielding, byte-for-byte today's behavior. A failed age scan
# fails CLOSED (keep yielding), matching priority_demand. Tier and single-label
# lanes only; an event-class-v2 lane reports 0. `--print-yield-bound` reports how
# many selected jobs have exceeded the bound (0 when off) as a safe preflight.
# Host-health auto-yield (opt-in): set TARTCI_HOST_VITALS_YIELD=1 to make the
# loop stop booting NEW VMs while the host is saturated (memory-pressure critical
# / fresh jetsam), reading the shared `host_vitals.sh` signal. Off by default, so
# a host that never installs host_vitals is byte-for-byte unchanged. Unlike the
# priority gate this is FAIL-OPEN: a probe error prints 0 (do not yield), so a
# missing/broken host_vitals never wedges the required gate — the worst case is
# the crash-avoidance we simply don't get, never a stalled runner. Yields only on
# CRITICAL by default; TARTCI_HOST_VITALS_YIELD_ON_WARN=1 also drains on WARN.
# `--print-host-health` reports the yield decision (0 boot / 1 yield) as a safe
# preflight, mirroring `--print-priority-demand`.
# Claim delay (opt-in): TARTCI_CLAIM_DELAY_SECONDS=N (N>0) makes a slower host
# prefer a faster one. Once this lane would claim a slot for queued work it asks
# the faster hosts named in TARTCI_CLAIM_DELAY_PEERS for their published supply
# (providers/tart-macos/claim-delay.lib.sh). Only when their FREE, healthy
# slots cover every queued job of the class does it sleep N seconds and re-run
# its own queue scan ONCE, live; if the work is gone (a faster host took it) it
# backs off, otherwise it claims. No peers, unreadable supply, or more queued
# jobs than free faster slots: it claims at once, with no sleep. Unset/0 = off.
# A failed re-scan fails OPEN (claim), so the delay can never wedge a gate.
# TARTCI_CLAIM_DELAY_FILE (default ~/.config/tartci/claim-delay-seconds) holding
# an integer 0-90 (the cap for N too) overrides N on every decision, so the delay changes without a
# pool drain. The host VM cap is untouched. `--print-claim-delay` runs the gate
# and prints `claim` or `backoff` as a safe preflight.
set -euo pipefail

TARTCI_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
# shellcheck source=providers/common/actions-runner-pin.lib.sh
source "$TARTCI_ROOT/providers/common/actions-runner-pin.lib.sh"
# shellcheck source=providers/common/pool.lib.sh
source "$TARTCI_ROOT/providers/common/pool.lib.sh"
# shellcheck source=providers/tart-macos/lifecycle.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/lifecycle.lib.sh"
# shellcheck source=providers/tart-macos/lane-cache-root.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/lane-cache-root.lib.sh"
# shellcheck source=providers/tart-macos/fetchcontent.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/fetchcontent.lib.sh"
export TART_HOME="${TART_HOME:-$HOME/VMs}"
# GitHub CLI used for every API call (queue polling, JIT mint, runner reclaim,
# job/run polling, cancel). Default `gh` (the personal/host auth) keeps generic
# tartci behavior unchanged. Hosts that authenticate as a GitHub App can set
# TARTCI_GH_CLI=ghapp to move ALL provider API traffic off the personal PAT and
# onto the App's separate rate-limit bucket — the per-poll calls (every VM_POLL
# seconds × every host) are the dominant throttle source. Exported so the inline
# python pollers below inherit it.
export TARTCI_GH_CLI="${TARTCI_GH_CLI:-gh}"
GH_CLI="$TARTCI_GH_CLI"
# JIT registration is the only provider write that may need a narrowly-scoped
# host credential. Keep all polling and ordinary control-plane calls on GH_CLI
# (normally ghapp); an explicit JIT override is never an implicit PAT fallback.
JIT_GH_CLI="${TARTCI_JIT_GH_CLI:-$GH_CLI}"
SSH_KEY_PRIV="${TARTCI_VM_SSH_KEY:-${PULP_VM_SSH_KEY:-$HOME/.ssh/id_ed25519}}"
VM_USER="${TARTCI_VM_USER:-${PULP_VM_USER:-admin}}"
CACHE_ROOT="${TARTCI_CI_CACHE:-${PULP_CI_CACHE:-$HOME/.cache/pulp-ci}}"
# Set by the fleet renderer only for a lane that owns its cache root; the
# boot refuses when that root resolves into, or around, this host root.
HOST_CACHE_ROOT="${TARTCI_HOST_CI_CACHE:-}"
CCACHE_MAX_SIZE="${TARTCI_CCACHE_MAX_SIZE:-40G}"
[[ "$CCACHE_MAX_SIZE" =~ ^[1-9][0-9]*[KMGT]$ ]] \
  || { printf 'invalid TARTCI_CCACHE_MAX_SIZE: expected a positive ccache size such as 40G\n' >&2; exit 1; }
FETCHCONTENT_SOURCE_ROOT="${PULP_SHARED_FETCHCONTENT_SOURCE_DIR:-$HOME/Library/Caches/Pulp/fetchcontent-src}"
# Release-tier boots skip the read-write ccache and configure-checks mounts
# (tartci_labels_mount_shared_cache in lane-cache-root.lib.sh).
case "${TARTCI_RELEASE_TIER_NO_SHARED_CACHE:-1}" in
  0|1) ;;
  *) printf 'invalid TARTCI_RELEASE_TIER_NO_SHARED_CACHE: expected 0 or 1\n' >&2; exit 1 ;;
esac
# Optional read-only pip wheelhouse served to each guest. Opt-in by content: the
# mount is added only while the directory holds at least one wheel, so a host
# that never ran scripts/pip-wheelhouse.sh boots exactly as before.
PIP_WHEELHOUSE_ROOT="${TARTCI_PIP_WHEELHOUSE_DIR:-$CACHE_ROOT/pip-wheelhouse}"
GUEST_PIP_WHEELHOUSE="/Volumes/My Shared Files/pip-wheelhouse"
# Optional read-only artifact cache (git mirrors and digest-named archives),
# opt-in by content exactly like the wheelhouse; see artifact-cache.lib.sh.
ARTIFACT_CACHE_ROOT="${TARTCI_ARTIFACT_CACHE_DIR:-$CACHE_ROOT/artifact-cache}"
GUEST_ARTIFACT_CACHE="/Volumes/My Shared Files/artifact-cache"
GOLDEN="${TARTCI_MACOS_GOLDEN:-${PULP_RUNNER_GOLDEN:-pulp-build-runner:latest}}"
REPO="${TARTCI_RUNNER_REPO:-${PULP_RUNNER_REPO:-Generous-Corp/pulp}}"
# Read-only queue scans may run as their own read-only App so their polling
# draws on a separate rate-limit bucket. TARTCI_SCAN_GH_CLI names a CLI
# explicitly; otherwise a host profile's github_scan_app (TARTCI_SCAN_APP_ID)
# selects scripts/gh-scan-app. Writes (JIT, reclaim, cancel) stay on GH_CLI.
# The wrapper mints its token for exactly one repository and refuses to guess
# it, so bind it to this lane's repository: the same one every scan passes as
# --repo. A dedicated variable keeps GH_CLI's own repository binding untouched.
# scan-cli-selection: begin
if [ -n "${TARTCI_SCAN_GH_CLI:-}" ]; then
  SCAN_GH_CLI="$TARTCI_SCAN_GH_CLI"
elif [ -n "${TARTCI_SCAN_APP_ID:-}" ]; then
  SCAN_GH_CLI="$TARTCI_ROOT/scripts/gh-scan-app"
  export TARTCI_SCAN_APP_REPO="$REPO"
else
  SCAN_GH_CLI="$GH_CLI"
fi
# scan-cli-selection: end
LABELS="${TARTCI_RUNNER_LABELS:-${PULP_RUNNER_LABELS:-self-hosted,macOS,ARM64,pulp-build-vm}}"
RUNNER_GROUP_ID="${TARTCI_RUNNER_GROUP_ID:-${PULP_RUNNER_GROUP_ID:-1}}"
# GitHub retires old Actions Runner releases; a retired listener exits with
# "Runner version ... is deprecated and cannot receive messages".
DEFAULT_RUNNER_VERSION="$TARTCI_ACTIONS_RUNNER_VERSION"
DEFAULT_RUNNER_SHA256="$TARTCI_ACTIONS_RUNNER_MACOS_SHA256"
RUNNER_VERSION="${TARTCI_RUNNER_VERSION:-${PULP_RUNNER_VERSION:-$DEFAULT_RUNNER_VERSION}}"
RUNNER_SHA256="${TARTCI_RUNNER_SHA256:-${PULP_RUNNER_SHA256:-}}"
# shellcheck source=providers/tart-macos/guest-proxy.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/guest-proxy.lib.sh"
source "$TARTCI_ROOT/providers/tart-macos/slot-mac.lib.sh"
# The configured relay carries the port; each VM's proxy host is its own vmnet
# gateway (tartci_guest_proxy_prepare in guest-proxy.lib.sh).
GUEST_HTTP_PROXY_CONFIGURED="${TARTCI_GUEST_HTTP_PROXY:-}"
GUEST_HTTP_PROXY=""
if [ -n "$GUEST_HTTP_PROXY_CONFIGURED" ]; then
  tartci_guest_proxy_configured_port "$GUEST_HTTP_PROXY_CONFIGURED" >/dev/null \
    || { printf 'invalid TARTCI_GUEST_HTTP_PROXY: expected http://192.168.6[4-7].1:PORT\n' >&2; exit 1; }
fi
[ -n "$RUNNER_SHA256" ] || [ "$RUNNER_VERSION" != "$DEFAULT_RUNNER_VERSION" ] || \
  RUNNER_SHA256="$DEFAULT_RUNNER_SHA256"
WORKFLOW_NAME="${TARTCI_RUNNER_WORKFLOW_NAME:-Build and Test}"
WORKFLOW_NAMES="${TARTCI_RUNNER_WORKFLOW_NAMES:-}"
WORKFLOW_TIERS="${TARTCI_RUNNER_WORKFLOW_TIERS:-}"
WORKFLOW_TIER_GROUPS="${TARTCI_RUNNER_WORKFLOW_TIER_GROUPS:-}"
ASSIGNMENT_MODE="${TARTCI_RUNNER_ASSIGNMENT_MODE:-legacy}"
# shellcheck disable=SC2034 # consumed by sourced assignment-v2.lib.sh
ASSIGNMENT_V2_OMIT_LABELS="${TARTCI_ASSIGNMENT_V2_OMIT_LABELS:-pulp-gate-fast}"
# shellcheck disable=SC2034 # consumed by sourced assignment-v2.lib.sh
ASSIGNMENT_V2_REQUIRED_OMIT_LABELS="${TARTCI_ASSIGNMENT_V2_REQUIRED_OMIT_LABELS:-pulp-gate-fast}"
# shellcheck disable=SC2034 # consumed by sourced assignment-v2.lib.sh
ASSIGNMENT_V2_CLASS_LABELS="${TARTCI_ASSIGNMENT_V2_CLASS_LABELS:-pulp-build-merge-group,pulp-build-pr-head}"
ASSIGNMENT_V2_BASE_LABELS=""
# Work-conserving idle retarget (opt-in; see header). 0 = OFF. Validated by
# tartci_assignment_v2_configure and consulted only by event-class-v2 lanes.
ASSIGNMENT_V2_IDLE_RETARGET_SECS="${TARTCI_ASSIGNMENT_V2_IDLE_RETARGET_SECS:-0}"
# run_runner_until_done's distinct exit for an idle runner discarded so the
# slot can serve another class. Not 124: that is a timeout, this is a decision.
IDLE_RETARGET_RC=125
# Per-slot class preference order (opt-in; see header). Empty = configured order.
# shellcheck disable=SC2034 # consumed by sourced assignment-v2.lib.sh
ASSIGNMENT_V2_TIER_ORDER="${TARTCI_ASSIGNMENT_V2_TIER_ORDER:-}"
# Newline-delimited class labels in preference order; set by configure.
# shellcheck disable=SC2034 # consumed by sourced assignment-v2.lib.sh
ASSIGNMENT_V2_ORDER_LABELS=""
MIN_QUEUED_AGE="${TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS:-0}"
case "$MIN_QUEUED_AGE" in
  ''|*[!0-9]*) printf 'invalid TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS: %s\n' "$MIN_QUEUED_AGE" >&2; exit 1 ;;
esac
# Fallback lane (opt-in; see header). Validated by tartci_assignment_v2_configure.
# shellcheck disable=SC2034 # consumed by sourced assignment-v2.lib.sh
FALLBACK_PEERS="${TARTCI_FALLBACK_PEERS:-}"
# shellcheck disable=SC2034 # consumed by sourced assignment-v2.lib.sh
FALLBACK_PEER_MAX_AGE="${TARTCI_FALLBACK_PEER_MAX_AGE_SECS:-60}"
WORKFLOW_ARGS=()
WORKFLOW_DISPLAY=""
WORKFLOW_CONFIG=""
TIER_LABELS_CONFIG=""
TIER_GROUP_IDS_CONFIG=""
# Priority-aware idle gate (opt-in; see header). YIELD_WORKFLOW empty = OFF.
YIELD_WORKFLOW="${TARTCI_YIELD_TO_WORKFLOW_NAME:-}"
YIELD_LABELS="${TARTCI_YIELD_TO_LABELS:-}"
# last_slot_yield merge_group_labels: the narrower priority label set this lane
# yields to while the class it selected is a merge group (a label ending in
# -merge-group). Empty = the same YIELD_LABELS for every class (unchanged).
YIELD_LABELS_MERGE_GROUP="${TARTCI_YIELD_TO_LABELS_MERGE_GROUP:-}"
# last_slot_yield release_labels: the same for a selected release class (a label
# ending in -release). Empty = YIELD_LABELS.
YIELD_LABELS_RELEASE="${TARTCI_YIELD_TO_LABELS_RELEASE:-}"
# Another repository's priority work (last_slot_yield); empty = this lane's own.
YIELD_REPO="${TARTCI_YIELD_TO_REPO:-}"
# last_slot_yield: yield only when this boot would take the host's LAST macOS
# guest slot (running guests or live reservations already hold cap - 1). Off =
# always yield (the plain yield_to_workflow lanes).
YIELD_LAST_SLOT_ONLY="${TARTCI_YIELD_LAST_SLOT_ONLY:-0}"
# Bounded yield (opt-in; see header). 0 = unbounded (today's behavior).
YIELD_MAX_WAIT="${TARTCI_YIELD_MAX_WAIT_SECONDS:-0}"
case "$YIELD_MAX_WAIT" in
  ''|*[!0-9]*) printf 'invalid TARTCI_YIELD_MAX_WAIT_SECONDS: %s\n' "$YIELD_MAX_WAIT" >&2; exit 1 ;;
esac
# Claim delay (opt-in; see header). 0 = off.
CLAIM_DELAY="${TARTCI_CLAIM_DELAY_SECONDS:-0}"
case "$CLAIM_DELAY" in
  ''|*[!0-9]*) printf 'invalid TARTCI_CLAIM_DELAY_SECONDS: %s\n' "$CLAIM_DELAY" >&2; exit 1 ;;
esac
# Host-health auto-yield (opt-in; see header): the decision lives in the shared
# providers/common/host-health.lib.sh, reading TARTCI_HOST_VITALS_YIELD[_ON_WARN]
# / TARTCI_HOST_VITALS_BIN directly. Empty/0 = OFF (no host_vitals call).
LOOP=0
CAP="${TARTCI_MACOS_VM_CAP:-${PULP_VM_CAP:-2}}"
POLL="${TARTCI_VM_POLL:-${PULP_VM_POLL:-20}}"; case "$POLL" in ''|*[!0-9]*|0) POLL=20;; esac  # positive int only (self-heal arithmetic)
# Read-only Tart-store liveness probe.  The helper owns a process-group
# deadline, so a wedged APFS/USB path cannot strand this supervisor.  A probe
# failure yields before any new VM clone; active guests are left alone.
STORAGE_HEALTH_TIMEOUT="${TARTCI_STORAGE_HEALTH_TIMEOUT_SECS:-5}"
case "$STORAGE_HEALTH_TIMEOUT" in
  ''|*[!0-9]*|0) STORAGE_HEALTH_TIMEOUT=5 ;;
esac
[ "$STORAGE_HEALTH_TIMEOUT" -le 30 ] || STORAGE_HEALTH_TIMEOUT=30
JOB_TIMEOUT="${TARTCI_JOB_TIMEOUT_SECS:-7200}"
case "$JOB_TIMEOUT" in ''|*[!0-9]*|0) JOB_TIMEOUT=7200 ;; esac
TEARDOWN_STEP_TIMEOUT="${TARTCI_TEARDOWN_STEP_TIMEOUT_SECS:-5}"
case "$TEARDOWN_STEP_TIMEOUT" in
  ''|*[!0-9]*|0) printf 'invalid TARTCI_TEARDOWN_STEP_TIMEOUT_SECS: expected 1-20\n' >&2; exit 1 ;;
esac
[ "$TEARDOWN_STEP_TIMEOUT" -le 20 ] \
  || { printf 'invalid TARTCI_TEARDOWN_STEP_TIMEOUT_SECS: expected 1-20\n' >&2; exit 1; }
# Pending-delete reconciliation (reconcile_pending_delete): how many in-loop
# delete retries, and how long to wait between them, before a teardown whose
# deletion stays unproved falls back to the fail-closed supervisor restart.
PENDING_DELETE_MAX_ATTEMPTS="${TARTCI_PENDING_DELETE_MAX_ATTEMPTS:-5}"
case "$PENDING_DELETE_MAX_ATTEMPTS" in ''|*[!0-9]*|0) PENDING_DELETE_MAX_ATTEMPTS=5 ;; esac
PENDING_DELETE_RETRY_SECS="${TARTCI_PENDING_DELETE_RETRY_SECS:-10}"
case "$PENDING_DELETE_RETRY_SECS" in ''|*[!0-9]*|0) PENDING_DELETE_RETRY_SECS=10 ;; esac
# The in-loop retry is not racing launchd's exit timeout, so its `tart delete`
# gets a longer bound than TEARDOWN_STEP_TIMEOUT: deleting a 40+ GB clone on a
# loaded host can take longer than 5 s, and killing it at the bound every time
# means it never finishes.
PENDING_DELETE_TIMEOUT="${TARTCI_PENDING_DELETE_TIMEOUT_SECS:-60}"
case "$PENDING_DELETE_TIMEOUT" in ''|*[!0-9]*|0) PENDING_DELETE_TIMEOUT=60 ;; esac
[ "$PENDING_DELETE_TIMEOUT" -le 600 ] || PENDING_DELETE_TIMEOUT=600
# Absence proof for a pending-delete VM: re-checks with doubling backoff
# (scripts/tart_inventory.py --vm-absent --attempts/--backoff-seconds).
DELETE_PROOF_ATTEMPTS="${TARTCI_DELETE_PROOF_ATTEMPTS:-3}"
case "$DELETE_PROOF_ATTEMPTS" in ''|*[!0-9]*|0) DELETE_PROOF_ATTEMPTS=3 ;; esac
[ "$DELETE_PROOF_ATTEMPTS" -le 10 ] || DELETE_PROOF_ATTEMPTS=10
DELETE_PROOF_BACKOFF_SECS="${TARTCI_DELETE_PROOF_BACKOFF_SECS:-2}"
case "$DELETE_PROOF_BACKOFF_SECS" in ''|*[!0-9]*) DELETE_PROOF_BACKOFF_SECS=2 ;; esac
[ "$DELETE_PROOF_BACKOFF_SECS" -le 30 ] || DELETE_PROOF_BACKOFF_SECS=30
# Held-slot self-check: a pending-delete VM that no observation has found
# (listed by tart, or its directory in the store) for this long, while this
# lane has queued work, stops holding the slot (tartci_held_slot_self_check).
HELD_SLOT_SELF_CHECK_SECS="${TARTCI_HELD_SLOT_SELF_CHECK_SECS:-300}"
case "$HELD_SLOT_SELF_CHECK_SECS" in ''|*[!0-9]*|0) HELD_SLOT_SELF_CHECK_SECS=300 ;; esac
PENDING_DELETE_ATTEMPTS=0
PENDING_DELETE_SINCE=""
PENDING_DELETE_LAST_SEEN=""
CURRENT_TEARDOWN_PENDING=""
JOB_WARN="${TARTCI_JOB_WARN_SECS:-$((JOB_TIMEOUT * 3 / 4))}"
case "$JOB_WARN" in ''|*[!0-9]*|0) JOB_WARN=$((JOB_TIMEOUT * 3 / 4)) ;; esac
IDLE_TIMEOUT="${TARTCI_RUNNER_IDLE_TIMEOUT_SECS:-900}"
# The idle clock above starts when the guest runner prints "Listening for
# Jobs", not when it is launched: GitHub's listener needs 40-68 s to get there
# (m1 p50 60 s) and a clock that included that start-up killed 8-13% of boots
# before they could be offered a job. A listener that never reaches listening
# is killed at this cap instead. One that has printed "Connected to GitHub" by
# then gets twice the cap: it reached GitHub and waits for its session, so a
# short GitHub or network stall passes, while a new VM costs minutes and a job
# its place (m5studio, 2026-12-25, a merge-queue proof).
LISTENER_STARTUP_CAP="${TARTCI_RUNNER_STARTUP_CAP_SECS:-180}"
case "$LISTENER_STARTUP_CAP" in ''|*[!0-9]*|0) LISTENER_STARTUP_CAP=180 ;; esac
# A listener whose guest stops writing TARTCI_GUEST_HEARTBEAT lines for this
# long is a frozen VM, torn down in minutes rather than at JOB_TIMEOUT.
GUEST_HEARTBEAT_STALE="${TARTCI_GUEST_HEARTBEAT_STALE_SECS:-600}"
case "$GUEST_HEARTBEAT_STALE" in ''|*[!0-9]*|0) GUEST_HEARTBEAT_STALE=600 ;; esac
STATE_DIR="${TARTCI_STATE_DIR:-$HOME/.tartci/state/macos}"
JIT_DENIAL_FILE=""
EVENT_LOG="${TARTCI_EVENT_LOG:-$STATE_DIR/events.jsonl}"
EVENT_LOG_EXPLICIT=0
[ -n "${TARTCI_EVENT_LOG:-}" ] && EVENT_LOG_EXPLICIT=1
MACOS_LOGROOT="${TARTCI_MACOS_LOGS:-$HOME/VMs/logs/tartci-macos}"
RUNNER_NAME="${TARTCI_RUNNER_NAME:-${PULP_RUNNER_NAME:-}}"
RUNNER_NAME_PREFIX="${TARTCI_RUNNER_NAME_PREFIX:-${PULP_RUNNER_NAME_PREFIX:-}}"
SLOT="${TARTCI_RUNNER_SLOT:-${PULP_RUNNER_SLOT:-1}}"
PRINT_NAME=0
PRINT_EVENT_LOG=0
PRINT_IDENTITY=0
PRINT_QUEUE=0
PRINT_SELECTION=0
PRINT_RUNNER_API_ROOT=0
PRINT_RUNNER_CONTRACT=""
PRINT_CHROME_MOUNT=0
PRINT_CFT_MOUNT=0
PRINT_ASSIGNMENT_PARITY=0
PRINT_PRE_MINT_SELECTION=""
PRINT_PRE_CLONE_SELECTION=""
PRINT_PRE_MINT_RETARGET=""
PRINT_IDLE_RETARGET=""
PRINT_FALLBACK_DECISION=""
PRINT_HIGHER_PRIORITY=""
PRINT_PRIORITY=0
PRINT_YIELD_BOUND=0
PRINT_CLAIM_DELAY=0
PRINT_HOST_HEALTH=0
PRINT_STORAGE_HEALTH=0
PRINT_RUNNER_VERSION=0
PRINT_RUNNER_ARCHIVE=0
CURRENT_VM=""
CURRENT_RPID=""
CURRENT_RUN_ID=""
# Set only by handle_supervisor_signal, and only when a run was still in flight
# when the signal arrived. A signal is not proof the job is over: launchd
# delivers SIGTERM for any bootout, including one the launchd watchdog issues on
# a misread, while the guest may still be executing a required gate job.
# Deleting that VM force-fails a live job with no failed step, so teardown
# refuses the destructive half in this window.
SIGNAL_LIVE_ASSIGNMENT=0
CURRENT_JOB_ID=""
CURRENT_WORKFLOW_NAME=""
CURRENT_JOB_CAPTURE_STATUS="not-attempted"
CURRENT_JOB_RECEIPT=""
CURRENT_JOB_SCAN_SPENT=0
CURRENT_JOB_SCAN_FAILURES=0
CURRENT_JOB_SCAN_NEXT_AT=0
CURRENT_CANCEL_DISCOVERY_SCAN_SPENT=0
CURRENT_CANCEL_REVALIDATION_SCAN_SPENT=0
CURRENT_CANCEL_TERMINAL_SCAN_SPENT=0
CURRENT_ASSIGNMENT_QUARANTINE="none"
CURRENT_SCAN_PID=""
CURRENT_SCAN_TMP=""
CURRENT_LABELS="$LABELS"
CURRENT_IP=""
CURRENT_REGISTERED_RUNNER=""
CURRENT_RUNNER_API_ROOT=""
CURRENT_AQUA_LABEL=""
# The lease this guest booted with, declared to the job so an in-guest build
# governor can size itself from the lease rather than infer it.
CURRENT_GUEST_CORES=""
CURRENT_GUEST_MEM_MB=""
CURRENT_PIP_WHEELHOUSE=0
CURRENT_ARTIFACT_CACHE=0
# 1 when the VM mounts the shared ccache and configure-checks directories.
CURRENT_SHARED_CACHE=1
CLEANED_UP=0
# Set when a work entry ends without serving a job, cleared when a job is
# actually assigned or when the queue drains. Carries the START of the blocked
# streak, not the latest failure, so a supervisor that keeps re-entering work
# and keeps failing stays measurable across the other phases it cycles through
# while blocked.
#
# The cause is deliberately not enumerated. A lease denial, an admission
# refusal and a cause nobody has written down yet all produce the same
# observable: the lane took a slot against real queued demand and served
# nothing. So the streak is counted at the one place every cause returns
# through, rather than at each cause in turn. Only an assignment clears it: a
# granted lease, a booted VM and a registered runner each prove a step, never
# that the lane is serving.
SERVING_BLOCKED_SINCE=""
SERVING_BLOCKED_STREAK=0
SERVING_BLOCKED_LAST_PHASE=""
SERVING_BLOCKED_CAUSE=""
# 1 once the current work entry has had a job assigned to it.
CURRENT_SERVED=0
# The run id of the job this lane served last (capture_current_job). The
# per-VM work entry resets it, so it never names an earlier VM's run.
LAST_SERVED_RUN_ID=""
# 1 when the last work entry declined to clone because the opt-in pre-clone
# demand check found its class empty or a preferred class waiting.
PRE_CLONE_DEMAND_GONE=0
# The queued count the loop selected with; the per-job claim reads it.
CURRENT_SELECTED_QUEUED=""
LAST_HEARTBEAT_PHASE=""
STORAGE_HEALTH_STATE="unknown"
# The lane's events.jsonl is renamed to events.jsonl.1 (replacing the previous
# one) once it reaches this size; nothing bounded it before (19-48 MB per lane
# after 49 days). Readers that need older rows read events.jsonl.1 first.
EVENT_LOG_MAX_BYTES=$((16 * 1024 * 1024))

# A healthy store probe is written to the event log when the state changes and
# then at most once per STORAGE_HEALTH_OK_EVENT_SECS. The probe runs on every
# idle poll (about 3,700 times a day per lane), the heartbeat already carries
# the current verdict, and nothing reads the repeated rows: they were 20-90% of
# every idle lane's events.jsonl. Failures are still written on every probe.
STORAGE_HEALTH_OK_EVENT_SECS=3600
STORAGE_HEALTH_OK_EVENT_AT=0
SUPERVISOR_PID="$$"
SUPERVISOR_PID_STARTED_AT="$(ps -p "$$" -o lstart= 2>/dev/null | tr -s ' ' | sed 's/^ //;s/ $//')"
HOST_NAME="$(hostname -s 2>/dev/null || hostname)"
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=10 -o BatchMode=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=4 -o TCPKeepAlive=yes)

note(){ printf '\033[36m• %s\033[0m\n' "$*" >&2; }
die(){ printf '\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
now_epoch(){ date +%s; }
elapsed(){ awk -v start="$1" -v end="$2" 'BEGIN { printf "%.1f", end - start }'; }

configure_workflows(){
  local entry tier_labels workflow
  if [ -n "$WORKFLOW_TIERS" ]; then
    while IFS= read -r entry; do
      entry="${entry%$'\r'}"
      [ -n "$entry" ] || continue
      case "$entry" in
        *'|'*) ;;
        *) die "invalid TARTCI_RUNNER_WORKFLOW_TIERS entry (expected additional-labels|workflow): $entry" ;;
      esac
      tier_labels="${entry%%|*}"
      workflow="${entry#*|}"
      [ -n "$tier_labels" ] && [ -n "$workflow" ] \
        || die "invalid TARTCI_RUNNER_WORKFLOW_TIERS entry (empty labels/workflow): $entry"
      case "$tier_labels" in
        *,*) die "workflow tier must use one exclusive class label, not a comma list: $tier_labels" ;;
      esac
      WORKFLOW_ARGS+=(--workflow "$workflow")
      if [ -n "$WORKFLOW_DISPLAY" ]; then
        WORKFLOW_DISPLAY="$WORKFLOW_DISPLAY | $workflow"
        WORKFLOW_CONFIG="$WORKFLOW_CONFIG
$workflow"
      else
        WORKFLOW_DISPLAY="$workflow"
        WORKFLOW_CONFIG="$workflow"
        WORKFLOW_NAME="$workflow"
      fi
      if ! printf '%s\n' "$TIER_LABELS_CONFIG" | grep -Fxq "$tier_labels"; then
        if [ -n "$TIER_LABELS_CONFIG" ]; then
          TIER_LABELS_CONFIG="$TIER_LABELS_CONFIG
$tier_labels"
        else
          TIER_LABELS_CONFIG="$tier_labels"
        fi
      fi
    done <<< "$WORKFLOW_TIERS"
    [ "${#WORKFLOW_ARGS[@]}" -gt 0 ] \
      || die "TARTCI_RUNNER_WORKFLOW_TIERS contains no workflow tiers"
  elif [ -n "$WORKFLOW_NAMES" ]; then
    while IFS= read -r workflow; do
      workflow="${workflow%$'\r'}"
      [ -n "$workflow" ] || continue
      WORKFLOW_ARGS+=(--workflow "$workflow")
      if [ -n "$WORKFLOW_DISPLAY" ]; then
        WORKFLOW_DISPLAY="$WORKFLOW_DISPLAY | $workflow"
        WORKFLOW_CONFIG="$WORKFLOW_CONFIG
$workflow"
      else
        WORKFLOW_DISPLAY="$workflow"
        WORKFLOW_CONFIG="$workflow"
        WORKFLOW_NAME="$workflow"
      fi
    done <<< "$WORKFLOW_NAMES"
    [ "${#WORKFLOW_ARGS[@]}" -gt 0 ] \
      || die "TARTCI_RUNNER_WORKFLOW_NAMES contains no workflow names"
  else
    WORKFLOW_ARGS=(--workflow "$WORKFLOW_NAME")
    WORKFLOW_DISPLAY="$WORKFLOW_NAME"
    WORKFLOW_CONFIG="$WORKFLOW_NAME"
  fi
}

configure_workflow_tier_groups(){
  local entry tier_label group_id expected_labels="" configured_labels=""
  [ -n "$WORKFLOW_TIER_GROUPS" ] || return 0
  [ -n "$WORKFLOW_TIERS" ] \
    || die "TARTCI_RUNNER_WORKFLOW_TIER_GROUPS requires TARTCI_RUNNER_WORKFLOW_TIERS"
  while IFS= read -r entry; do
    entry="${entry%$'\r'}"
    [ -n "$entry" ] || continue
    case "$entry" in
      *'|'*) ;;
      *) die "invalid TARTCI_RUNNER_WORKFLOW_TIER_GROUPS entry (expected class-label|runner-group-id): $entry" ;;
    esac
    tier_label="${entry%%|*}"
    group_id="${entry#*|}"
    case "$group_id" in
      ''|0*|*[!0-9]*) die "invalid workflow-tier runner group for $tier_label: expected a positive integer" ;;
    esac
    [ -n "$tier_label" ] \
      || die "invalid TARTCI_RUNNER_WORKFLOW_TIER_GROUPS entry (empty class label): $entry"
    if [ -n "$configured_labels" ]; then
      configured_labels="$configured_labels
$tier_label"
      TIER_GROUP_IDS_CONFIG="$TIER_GROUP_IDS_CONFIG
$group_id"
    else
      configured_labels="$tier_label"
      TIER_GROUP_IDS_CONFIG="$group_id"
    fi
  done <<< "$WORKFLOW_TIER_GROUPS"
  expected_labels="$TIER_LABELS_CONFIG"
  [ -n "$configured_labels" ] && [ "$configured_labels" = "$expected_labels" ] \
    || die "workflow-tier runner groups must exactly match workflow tiers in priority order"
}

runner_group_id_for_tier(){
  local selected_tier="$1" group_id tier=0
  if [ -z "$TIER_GROUP_IDS_CONFIG" ]; then
    printf '%s\n' "$RUNNER_GROUP_ID"
    return 0
  fi
  while IFS= read -r group_id; do
    [ -n "$group_id" ] || continue
    if [ "$tier" -eq "$selected_tier" ]; then
      printf '%s\n' "$group_id"
      return 0
    fi
    tier=$((tier + 1))
  done <<< "$TIER_GROUP_IDS_CONFIG"
  return 1
}

# shellcheck source=providers/common/vm-lease.lib.sh
source "$TARTCI_ROOT/providers/common/vm-lease.lib.sh"
# shellcheck source=../common/tart-run.lib.sh
. "$TARTCI_ROOT/providers/common/tart-run.lib.sh"
# shellcheck source=providers/common/vm-state.lib.sh
source "$TARTCI_ROOT/providers/common/vm-state.lib.sh"
# shellcheck source=providers/common/host-health.lib.sh
source "$TARTCI_ROOT/providers/common/host-health.lib.sh"
# shellcheck source=providers/common/admission-clean.lib.sh
source "$TARTCI_ROOT/providers/common/admission-clean.lib.sh"
# shellcheck source=providers/tart-macos/assignment-v2.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/assignment-v2.lib.sh"
# shellcheck source=providers/tart-macos/boundary-proof.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/boundary-proof.lib.sh"
# shellcheck source=providers/tart-macos/job-claim.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/job-claim.lib.sh"
# shellcheck source=providers/tart-macos/claim-delay.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/claim-delay.lib.sh"
# shellcheck source=providers/tart-macos/slot-priority.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/slot-priority.lib.sh"
# shellcheck source=providers/tart-macos/pr-class-yield.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/pr-class-yield.lib.sh"
# shellcheck source=providers/tart-macos/pr-head-yield.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/pr-head-yield.lib.sh"
# shellcheck source=providers/tart-macos/vm-dhcp.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/vm-dhcp.lib.sh"
# shellcheck source=providers/tart-macos/runner-breaker.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/runner-breaker.lib.sh"
# shellcheck source=providers/tart-macos/host-mode.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/host-mode.lib.sh"
# shellcheck source=providers/tart-macos/lease-fit.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/lease-fit.lib.sh"
# shellcheck source=providers/tart-macos/heartbeat-keepalive.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/heartbeat-keepalive.lib.sh"
# shellcheck source=providers/tart-macos/interval-guard.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/interval-guard.lib.sh"
# shellcheck source=providers/tart-macos/chrome-mount.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/chrome-mount.lib.sh"
# shellcheck source=providers/tart-macos/cft-mount.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/cft-mount.lib.sh"
# shellcheck source=providers/tart-macos/pip-wheelhouse.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/pip-wheelhouse.lib.sh"
# shellcheck source=providers/tart-macos/artifact-cache.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/artifact-cache.lib.sh"
# shellcheck source=providers/tart-macos/ccache-layer.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/ccache-layer.lib.sh"
# shellcheck source=providers/tart-macos/guest-dns.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/guest-dns.lib.sh"
# shellcheck source=providers/tart-macos/spawn-diagnostics.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/spawn-diagnostics.lib.sh"
# shellcheck source=providers/tart-macos/debug-hold.lib.sh
source "$TARTCI_ROOT/providers/tart-macos/debug-hold.lib.sh"

usage(){ sed -n '2,34p' "$0" | sed 's/^# \{0,1\}//'; }

# Per-BOOT GitHub runner registration name: <lane>-<supervisor pid>-<boot index>,
# mirroring the qemu-windows lane (`${RUNNER_NAME_PREFIX}-$$-$i`). This must be
# unique for every boot and never reused. Rationale: a fixed static name (the bare
# $RUNNER_NAME, e.g. `pulp-vm-01`) is reused across boots AND supervisor restarts,
# so a SIGKILL'd VM (kickstart / yield / crash) orphans a GitHub runner registration
# stuck "offline but running a job". The next boot then collides on that name
# (`generate-jitconfig` → HTTP 409 "already exists"), and reclaim_runner_name can't
# clear it without repo-admin — wedging the ENTIRE macOS gate until an admin deletes
# the ghost by hand (pulp-runner-ops "Sixth symptom", 2026-07-06). An
# never-reused name makes the collision impossible: a dead VM's registration just
# ages out. $$ is the supervisor PID even inside command substitution (bash keeps it
# the top-level shell's PID); $1 is the monotonic per-boot index.
ephemeral_boot_name(){ printf '%s-%s-%s' "$RUNNER_NAME" "$$" "$1"; }

runner_api_root_for_group(){
  local runner_group_id="$1" runner_org runner_repo
  case "$runner_group_id" in
    ''|0*|*[!0-9]*) die "invalid TARTCI_RUNNER_GROUP_ID: expected a positive integer";;
  esac
  case "$REPO" in
    ''|/*|*/|*/*/*) die "invalid runner repository for group $runner_group_id: expected OWNER/REPO";;
    */*) runner_org="${REPO%%/*}"; runner_repo="${REPO#*/}";;
    *) die "invalid runner repository for group $runner_group_id: expected OWNER/REPO";;
  esac
  case "$runner_org" in
    -*|*-|*[!A-Za-z0-9-]*) die "invalid runner repository for group $runner_group_id: expected OWNER/REPO";;
  esac
  case "$runner_repo" in
    *[!A-Za-z0-9_.-]*) die "invalid runner repository for group $runner_group_id: expected OWNER/REPO";;
  esac
  if [ "$runner_group_id" = 1 ]; then
    printf 'repos/%s/actions/runners\n' "$REPO"
    return
  fi
  printf 'orgs/%s/actions/runners\n' "$runner_org"
}

configure_runner_api_root(){
  RUNNER_API_ROOT="$(runner_api_root_for_group "$RUNNER_GROUP_ID")"
}

while [ $# -gt 0 ]; do case "$1" in
  --loop) LOOP=1; shift;;
  --once) LOOP=0; shift;;
  --golden) GOLDEN="$2"; shift 2;;
  --labels) LABELS="$2"; shift 2;;
  --repo) REPO="$2"; shift 2;;
  --cap) CAP="$2"; shift 2;;
  --name) RUNNER_NAME="$2"; shift 2;;
  --name-prefix) RUNNER_NAME_PREFIX="$2"; shift 2;;
  --slot) SLOT="$2"; shift 2;;
  --state-dir) STATE_DIR="$2"; EVENT_LOG_EXPLICIT=0; shift 2;;
  --print-name) PRINT_NAME=1; shift;;
  --print-event-log) PRINT_EVENT_LOG=1; shift;;
  --print-identity) PRINT_IDENTITY=1; shift;;
  --print-boot-name) PRINT_BOOT_NAME="$2"; shift 2;;  # debug/test: emit ephemeral_boot_name <i>
  --print-queue) PRINT_QUEUE=1; shift;;
  --print-selection) PRINT_SELECTION=1; shift;;
  --print-assignment-parity) PRINT_ASSIGNMENT_PARITY=1; shift;;
  --print-pre-mint-selection) PRINT_PRE_MINT_SELECTION="$2"; shift 2;;
  --print-pre-clone-selection) PRINT_PRE_CLONE_SELECTION="$2"; shift 2;;
  --print-pre-mint-retarget) PRINT_PRE_MINT_RETARGET="$2"; shift 2;;
  --print-idle-retarget) PRINT_IDLE_RETARGET="$2"; shift 2;;
  --print-fallback-decision) PRINT_FALLBACK_DECISION="$2"; shift 2;;
  --print-higher-priority-demand) PRINT_HIGHER_PRIORITY="$2"; shift 2;;
  --print-priority-demand) PRINT_PRIORITY=1; shift;;
  --print-yield-bound) PRINT_YIELD_BOUND=1; shift;;
  --print-claim-delay) PRINT_CLAIM_DELAY=1; shift;;
  --print-host-health) PRINT_HOST_HEALTH=1; shift;;
  --print-storage-health) PRINT_STORAGE_HEALTH=1; shift;;
  --print-runner-version) PRINT_RUNNER_VERSION=1; shift;;
  --print-runner-archive) PRINT_RUNNER_ARCHIVE=1; shift;;
  --print-runner-api-root) PRINT_RUNNER_API_ROOT=1; shift;;
  --print-runner-contract) PRINT_RUNNER_CONTRACT="$2"; shift 2;;
  --print-chrome-mount) PRINT_CHROME_MOUNT=1; shift;;
  --print-cft-mount) PRINT_CFT_MOUNT=1; shift;;
  --yield-to-workflow) YIELD_WORKFLOW="$2"; shift 2;;
  --yield-to-labels) YIELD_LABELS="$2"; shift 2;;
  -h|--help) usage; exit 0;;
  *) die "unknown arg: $1";;
esac; done

configure_runner_api_root
CURRENT_RUNNER_API_ROOT="$RUNNER_API_ROOT"
[ "$PRINT_RUNNER_API_ROOT" = 1 ] && { printf '%s\n' "$RUNNER_API_ROOT"; exit 0; }
configure_chrome_mount
configure_cft_mount
[ "$PRINT_CFT_MOUNT" = 1 ] && {
  [ -n "$CFT_MOUNT_ARG" ] || die "TARTCI_RUNNER_CFT_DIR is not configured"
  printf '%s\n' "$CFT_MOUNT_ARG"
  exit 0
}
[ "$PRINT_CHROME_MOUNT" = 1 ] && {
  [ -n "$CHROME_MOUNT_ARG" ] || die "TARTCI_RUNNER_CHROME_APP_DIR is not configured"
  printf '%s\n' "$CHROME_MOUNT_ARG"
  exit 0
}

case "$RUNNER_VERSION" in
  ''|*[!0-9.]*) die "invalid Actions Runner version: $RUNNER_VERSION";;
esac
[ "$PRINT_RUNNER_VERSION" = 1 ] && { printf '%s\n' "$RUNNER_VERSION"; exit 0; }
case "$RUNNER_SHA256" in
  ''|*[!0-9a-fA-F]*) die "set a 64-character TARTCI_RUNNER_SHA256 when overriding Actions Runner version $RUNNER_VERSION";;
esac
[ "${#RUNNER_SHA256}" -eq 64 ] || die "TARTCI_RUNNER_SHA256 must contain 64 hexadecimal characters"
# Where the pinned archive comes from and the digest it must have. `artifact-cache.sh
# refresh` reads this pair so the host cache holds exactly the bytes a guest verifies.
RUNNER_ARCHIVE_URL="https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-osx-arm64-${RUNNER_VERSION}.tar.gz"
[ "$PRINT_RUNNER_ARCHIVE" = 1 ] && { printf '%s %s\n' "$RUNNER_ARCHIVE_URL" "$(printf '%s' "$RUNNER_SHA256" | tr 'A-F' 'a-f')"; exit 0; }

configure_workflows
configure_workflow_tier_groups
tartci_assignment_v2_configure
# Resolve slot priority's mode once, in this shell (slot-priority.lib.sh).
tartci_slot_priority_load
# Read the fair-share knob into this shell once (vm-lease.lib.sh); a lookup
# made only inside $(...) would be repeated on every call.
tartci_fair_share_enabled || true
# The retarget is a V2 decision: a legacy or observe lane registers with the
# tier labels but never consults it, so those lanes stay byte-for-byte unchanged.
[ "$ASSIGNMENT_MODE" = event-class-v2 ] || ASSIGNMENT_V2_IDLE_RETARGET_SECS=0
CURRENT_LABELS="$LABELS"
[ -z "$PRINT_RUNNER_CONTRACT" ] || {
  contract_group="$(runner_group_id_for_tier "$PRINT_RUNNER_CONTRACT")" \
    || die "no workflow-tier registration contract at index $PRINT_RUNNER_CONTRACT"
  printf '%s\t%s\n' "$contract_group" "$(runner_api_root_for_group "$contract_group")"
  exit 0
}

IDENTITY_JSON="$(python3 "$TARTCI_ROOT/scripts/macos_runner_identity.py" \
  --name "$RUNNER_NAME" \
  --name-prefix "$RUNNER_NAME_PREFIX" \
  --slot "$SLOT" \
  --labels "$LABELS" \
  --state-dir "$STATE_DIR" \
  --home "$HOME" \
  --hostname "$HOST_NAME")" \
  || die "could not derive macOS runner identity"
RUNNER_NAME="$(printf '%s' "$IDENTITY_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["runner_name"])')"
STATE_DIR="$(printf '%s' "$IDENTITY_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["state_dir"])')"
[ "$EVENT_LOG_EXPLICIT" = 1 ] || EVENT_LOG="$STATE_DIR/events.jsonl"
[ "$PRINT_IDENTITY" = 1 ] && { printf '%s\n' "$IDENTITY_JSON"; exit 0; }
[ "$PRINT_NAME" = 1 ] && { printf '%s\n' "$RUNNER_NAME"; exit 0; }
[ "$PRINT_EVENT_LOG" = 1 ] && { printf '%s\n' "$EVENT_LOG"; exit 0; }
[ -n "${PRINT_BOOT_NAME:-}" ] && { printf '%s\n' "$(ephemeral_boot_name "$PRINT_BOOT_NAME")"; exit 0; }
if [ -n "${TARTCI_LAUNCHD_LABEL:-}" ]; then
  identity_guard_rc=2
  identity_guard_attempt=1
  while [ "$identity_guard_attempt" -le 3 ]; do
    identity_guard_rc=0
    python3 "$TARTCI_ROOT/scripts/macos_runner_identity_guard.py" \
      --current-label "$TARTCI_LAUNCHD_LABEL" \
      --runner-name "$RUNNER_NAME" \
      --state-dir "$STATE_DIR" || identity_guard_rc=$?
    [ "$identity_guard_rc" -ne 2 ] && break
    if [ "$identity_guard_attempt" -lt 3 ]; then
      identity_guard_backoff=$((identity_guard_attempt * ${TARTCI_IDENTITY_GUARD_RETRY_BACKOFF_SECS:-5}))
      sleep "$identity_guard_backoff"
    fi
    identity_guard_attempt=$((identity_guard_attempt + 1))
  done
  [ "$identity_guard_rc" -eq 0 ] || {
    [ "$identity_guard_rc" -eq 1 ] && die "another loaded LaunchAgent resolves to this runner/state identity"
    die "could not enumerate loaded LaunchAgents after 3 attempts"
  }
fi
command -v tart >/dev/null 2>&1 || die "tart not installed"
command -v "$GH_CLI" >/dev/null 2>&1 || die "GitHub CLI '$GH_CLI' (TARTCI_GH_CLI) not installed / authed (need repo admin to mint JIT config)"
command -v "$JIT_GH_CLI" >/dev/null 2>&1 || die "GitHub CLI '$JIT_GH_CLI' (TARTCI_JIT_GH_CLI) not installed / authed"
mkdir -p "$STATE_DIR"

jit_denial_file_for(){
  local runner_group_id="$1" labels="$2" key
  key="$(printf '%s' "$REPO|$runner_group_id|$labels|$JIT_GH_CLI" | shasum -a 256 | awk '{print $1}')"
  printf '%s/jit-admission-denied.%s\n' "$STATE_DIR" "$key"
}
# A receipt records WHY it was written (`cause=`). Only `repository_access`
# (the runner-group repository-access precheck answered "deny") is a condition
# the lane may re-read; `credential` (GitHub rejected the auth route) and any
# receipt without a cause (written before the field existed) stay manual-only.
# One exception: a `credential` receipt whose recorded source error is a rate
# limit was written before rate limits were told apart from auth refusals. It
# is not a credential fault, so it takes the same bounded recheck.
JIT_DENIAL_RECHECK_SECS="${TARTCI_JIT_DENIAL_RECHECK_SECS:-900}"
case "$JIT_DENIAL_RECHECK_SECS" in ''|*[!0-9]*) JIT_DENIAL_RECHECK_SECS=900;; esac
jit_denial_cause(){
  sed -n 's/^cause=//p' "$1" 2>/dev/null | head -n 1
}
# The error file a receipt's `detail=` names ("... inspect <path> ..."), if any.
jit_denial_source(){
  sed -n 's/^detail=.*inspect \([^ ]*\).*$/\1/p' "$1" 2>/dev/null | head -n 1
}
# Prints the recheckable cause of a receipt, or fails when it is manual-only.
jit_denial_recheck_cause(){
  local file="$1" cause source
  cause="$(jit_denial_cause "$file")"
  case "$cause" in
    repository_access) printf 'repository_access' ;;
    credential)
      source="$(jit_denial_source "$file")"
      [ -n "$source" ] && tartci_github_rate_limited "$source" || return 1
      printf 'credential_rate_limited' ;;
    *) return 1 ;;
  esac
}
# Re-run the cheap read-only precheck for a repository_access receipt, at most
# once per JIT_DENIAL_RECHECK_SECS (0 disables), and remove the receipt only
# when the precheck now passes. The stamp is written BEFORE the check, so a
# failing or hanging check is still spaced by the interval. Returns 0 when the
# receipt was cleared.
jit_denial_recheck(){
  local runner_group_id="$1" file="$2" stamp last now_s verdict recheck_json rc cause
  [ "$JIT_DENIAL_RECHECK_SECS" -gt 0 ] || return 1
  cause="$(jit_denial_recheck_cause "$file")" || return 1
  stamp="$file.recheck"
  now_s="$(now_epoch)"
  last="$(cat "$stamp" 2>/dev/null)"
  case "$last" in ''|*[!0-9]*) last=0;; esac
  [ $((now_s - last)) -ge "$JIT_DENIAL_RECHECK_SECS" ] || return 1
  printf '%s\n' "$now_s" >"$stamp"
  if recheck_json="$(SHIPYARD_GH_APP_REPO="$REPO" GH_REPO="$REPO" \
      python3 "$TARTCI_ROOT/scripts/runner_group_repository_access.py" \
      --repo "$REPO" --runner-group-id "$runner_group_id" \
      --gh-cli "$JIT_GH_CLI" 2>/dev/null)"; then
    rc=0
  else
    rc=$?
  fi
  if [ "$rc" -ne 0 ]; then
    event jit_denial_recheck_still_denied \
      "repo=$REPO group=$runner_group_id rc=$rc next_in=${JIT_DENIAL_RECHECK_SECS}s"
    return 1
  fi
  verdict="$(printf '%s' "$recheck_json" | tr '\n' ' ' | cut -c1-300)"
  event jit_denial_cleared \
    "repo=$REPO group=$runner_group_id cause=$cause evidence=$verdict"
  note "JIT denial receipt cleared: repository access now passes for repo=$REPO group=$runner_group_id ($verdict)"
  rm -f "$file" "$stamp"
  return 0
}
jit_admission_denied(){
  local runner_group_id="$1" labels="$2"
  JIT_DENIAL_FILE="$(jit_denial_file_for "$runner_group_id" "$labels")"
  [ -f "$JIT_DENIAL_FILE" ] || return 1
  jit_denial_recheck "$runner_group_id" "$JIT_DENIAL_FILE" && return 1
  return 0
}
record_jit_admission_denied(){
  local runner_group_id="$1" labels="$2" detail="$3" cause="${4:-credential}"
  JIT_DENIAL_FILE="$(jit_denial_file_for "$runner_group_id" "$labels")"
  umask 077
  printf 'repo=%s\nrunner_group_id=%s\nlabels=%s\ngh_cli=%s\ncause=%s\ndetail=%s\n' \
    "$REPO" "$runner_group_id" "$labels" "$JIT_GH_CLI" "$cause" "$detail" >"$JIT_DENIAL_FILE"
  rm -f "$JIT_DENIAL_FILE.recheck"
}
clear_jit_admission_denied(){
  local runner_group_id="$1" labels="$2" file
  file="$(jit_denial_file_for "$runner_group_id" "$labels")"
  rm -f "$file" "$file.recheck"
}

# A GitHub rate limit on the JIT boundary is transient: it never writes a
# denial receipt. It holds the lane off booting VMs for a doubling interval
# (TARTCI_GITHUB_RATE_LIMIT_BACKOFF_SECS, capped at ..._MAX_SECS, raised to any
# Retry-After the error carries) and is cleared by the next proof GitHub answers.
GITHUB_RATE_LIMIT_FILE="$STATE_DIR/github-rate-limited"
GITHUB_RATE_LIMIT_BACKOFF_SECS="${TARTCI_GITHUB_RATE_LIMIT_BACKOFF_SECS:-120}"
case "$GITHUB_RATE_LIMIT_BACKOFF_SECS" in ''|*[!0-9]*) GITHUB_RATE_LIMIT_BACKOFF_SECS=120;; esac
GITHUB_RATE_LIMIT_BACKOFF_MAX_SECS="${TARTCI_GITHUB_RATE_LIMIT_BACKOFF_MAX_SECS:-1800}"
case "$GITHUB_RATE_LIMIT_BACKOFF_MAX_SECS" in ''|*[!0-9]*) GITHUB_RATE_LIMIT_BACKOFF_MAX_SECS=1800;; esac
record_github_rate_limited(){
  local error_file="$1" hits secs retry_after now_s
  hits="$(sed -n 's/^hits=//p' "$GITHUB_RATE_LIMIT_FILE" 2>/dev/null | head -n 1)"
  case "$hits" in ''|*[!0-9]*) hits=0;; esac
  hits=$((hits + 1))
  secs="$GITHUB_RATE_LIMIT_BACKOFF_SECS"
  local n=1
  while [ "$n" -lt "$hits" ] && [ "$secs" -lt "$GITHUB_RATE_LIMIT_BACKOFF_MAX_SECS" ]; do
    secs=$((secs * 2)); n=$((n + 1))
  done
  [ "$secs" -le "$GITHUB_RATE_LIMIT_BACKOFF_MAX_SECS" ] || secs="$GITHUB_RATE_LIMIT_BACKOFF_MAX_SECS"
  retry_after="$(grep -Eio 'retry-after:? *[0-9]+' "$error_file" 2>/dev/null | head -n 1 | grep -Eo '[0-9]+$')"
  case "$retry_after" in ''|*[!0-9]*) ;; *) [ "$retry_after" -le "$secs" ] || secs="$retry_after" ;; esac
  now_s="$(now_epoch)"
  printf 'until=%s\nhits=%s\nbackoff_secs=%s\nsource=%s\n' \
    "$((now_s + secs))" "$hits" "$secs" "$error_file" >"$GITHUB_RATE_LIMIT_FILE"
  GITHUB_RATE_LIMIT_SECS="$secs"
}
# 0 while a recorded rate-limit backoff has not yet elapsed.
github_rate_limit_backoff_active(){
  local until_s
  until_s="$(sed -n 's/^until=//p' "$GITHUB_RATE_LIMIT_FILE" 2>/dev/null | head -n 1)"
  case "$until_s" in ''|*[!0-9]*) return 1;; esac
  GITHUB_RATE_LIMIT_REMAINING=$((until_s - $(now_epoch)))
  [ "$GITHUB_RATE_LIMIT_REMAINING" -gt 0 ]
}
clear_github_rate_limited(){
  rm -f "$GITHUB_RATE_LIMIT_FILE"
}

# A retired Actions Runner makes every minted listener exit at start. Record it
# against the pinned version so the lane backs off instead of booting a fresh
# VM per second; bumping the pin ends the backoff at once.
RUNNER_VERSION_DEPRECATED_FILE="$STATE_DIR/runner-version-deprecated"
runner_version_note_deprecated(){
  local runner_log="$1" secs="${TARTCI_RUNNER_DEPRECATED_BACKOFF_SECS:-900}"
  grep -qE 'Runner version v?[0-9.]+ is deprecated and cannot receive messages' "$runner_log" 2>/dev/null || return 0
  printf 'until=%s\nrequired=%s\n' "$(( $(now_epoch) + secs ))" "$RUNNER_VERSION" >"$RUNNER_VERSION_DEPRECATED_FILE" 2>/dev/null || true
  event runner_version_deprecated "pinned runner v$RUNNER_VERSION is deprecated and cannot receive messages; backing off ${secs}s" "required=$RUNNER_VERSION" "backoff_secs=$secs"
}
# 0 while a recorded retirement backoff applies to the CURRENT pin.
runner_version_backoff_active(){
  local until_s req
  until_s="$(sed -n 's/^until=//p' "$RUNNER_VERSION_DEPRECATED_FILE" 2>/dev/null | head -n 1)"
  req="$(sed -n 's/^required=//p' "$RUNNER_VERSION_DEPRECATED_FILE" 2>/dev/null | head -n 1)"
  case "$until_s" in ''|*[!0-9]*) return 1;; esac
  [ "$req" = "$RUNNER_VERSION" ] || return 1
  RUNNER_VERSION_BACKOFF_REMAINING=$((until_s - $(now_epoch)))
  [ "$RUNNER_VERSION_BACKOFF_REMAINING" -gt 0 ]
}

# -- Scan diagnostics -------------------------------------------------------
# A queue/assignment scanner reports WHY it failed on stderr; its stdout is only
# a count. Discarding that stderr leaves the supervisor able to report that it is
# blind but never why, which is what turned a one-line interpreter fault into a
# multi-hour outage. Keep the last diagnostic so the blind path can print it.
SCAN_ERROR_FILE="$STATE_DIR/$RUNNER_NAME.scan-last-error"

# Keep BOTH ends of a diagnostic stream, with an explicit elision marker.
#
# A wrapper prints the underlying CAUSE first and its own summary last, so any
# "keep the last N lines" rule drops the cause the moment the wrapper is more
# verbose than N. Deepening the tail does not fix last-line-wins — it only moves
# the cliff: `tail -n 3` keeps a two-line wrapper's cause and loses a four-line
# one's, and nothing lets a caller predict how chatty a wrapper will be. Keeping
# the head as well is what makes the cause survive at any length, and the marker
# means an elided middle is never mistaken for the whole stream.
scan_diagnostic_digest(){
  awk -v head_n="${2:-3}" -v tail_n="${3:-3}" -v max_col="${4:-240}" '
    /^[[:space:]]*$/ { next }
    {
      lines[++count] = (length($0) > max_col) \
        ? substr($0, 1, max_col) "..." : $0
    }
    END {
      if (count == 0) exit 0
      if (count <= head_n + tail_n) {
        for (i = 1; i <= count; i++) print lines[i]
        exit 0
      }
      for (i = 1; i <= head_n; i++) print lines[i]
      printf "[... %d line(s) elided ...]\n", count - head_n - tail_n
      for (i = count - tail_n + 1; i <= count; i++) print lines[i]
    }
  ' "$1"
}

run_scan_capture(){
  local err rc
  err="$(mktemp "${TMPDIR:-/tmp}/tartci-scan-err.XXXXXX")" || { "$@"; return $?; }
  "$@" 2>"$err"
  rc=$?
  if [ -s "$err" ]; then
    mkdir -p "$STATE_DIR" 2>/dev/null || true
    scan_diagnostic_digest "$err" >"$SCAN_ERROR_FILE" 2>/dev/null || true
  fi
  rm -f "$err"
  return $rc
}

# Most recent scanner diagnostic, flattened to a single line for the log.
scan_last_error(){
  [ -r "$SCAN_ERROR_FILE" ] || return 0
  tr '\n' '|' <"$SCAN_ERROR_FILE" 2>/dev/null | sed 's/|$//'
}

clear_scan_error(){ rm -f "$SCAN_ERROR_FILE" 2>/dev/null || true; }

read_blind_restarts(){
  local v=0
  [ -r "${BLIND_RESTART_FILE:-}" ] && read -r v <"$BLIND_RESTART_FILE" 2>/dev/null
  case "$v" in ''|*[!0-9]*) v=0;; esac
  printf '%s' "$v"
}

write_blind_restarts(){
  [ -n "${BLIND_RESTART_FILE:-}" ] || return 0
  mkdir -p "$STATE_DIR" 2>/dev/null || true
  printf '%s\n' "$1" >"$BLIND_RESTART_FILE" 2>/dev/null || true
}

reset_blind_restarts(){
  [ -n "${BLIND_RESTART_FILE:-}" ] && rm -f "$BLIND_RESTART_FILE" 2>/dev/null
  [ -n "${BLIND_ESCALATION_FILE:-}" ] && rm -f "$BLIND_ESCALATION_FILE" 2>/dev/null
  return 0
}

# True while a recent escalation notice still stands, so the alert is raised
# once per window rather than on every poll.
blind_escalation_is_fresh(){
  local window="${TARTCI_SCAN_BLIND_ESCALATION_REPEAT_SECS:-900}" mtime now
  [ -n "${BLIND_ESCALATION_FILE:-}" ] || return 1
  [ -r "$BLIND_ESCALATION_FILE" ] || return 1
  # GNU `stat -f` means "filesystem", not "format": it prints a block of fs
  # detail AND fails, so chaining the two dialects with `||` concatenates that
  # dump onto the real answer. Try each independently and accept only a number.
  mtime="$(stat -c %Y "$BLIND_ESCALATION_FILE" 2>/dev/null)"
  case "$mtime" in ''|*[!0-9]*) mtime="";; esac
  if [ -z "$mtime" ]; then
    mtime="$(stat -f %m "$BLIND_ESCALATION_FILE" 2>/dev/null)"
    case "$mtime" in ''|*[!0-9]*) return 1;; esac
  fi
  now="$(date +%s)"
  [ $((now - mtime)) -lt "$window" ]
}

# A file a human (or `tartci status`) can find without reading a log tail.
write_blind_escalation(){
  [ -n "${BLIND_ESCALATION_FILE:-}" ] || return 0
  mkdir -p "$STATE_DIR" 2>/dev/null || true
  printf '{"ts":"%s","runner":"%s","host":"%s","restarts":"%s","detail":"%s"}\n' \
    "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$RUNNER_NAME" "$HOST_NAME" \
    "$(json_sanitize "$1")" "$(json_sanitize "${2:-no diagnostic captured}")" \
    >"$BLIND_ESCALATION_FILE" 2>/dev/null || true
}

# Publish a diagnostic captured by a caller that runs its own scanner.
record_scan_error(){
  [ -n "${1:-}" ] || return 0
  mkdir -p "$STATE_DIR" 2>/dev/null || true
  printf '%s\n' "$1" >"$SCAN_ERROR_FILE" 2>/dev/null || true
}

# Quarantine structurally invalid direct-mode manifests (zero include files)
# in the shared host ccache before a VM reads it. Such a manifest matches every
# lookup and can serve another source's object: on 2026-09-26 it linked the
# wrong object into every m3 gate build (undefined symbol at link). Fail-open
# by design: the guard only renames entries into <cache>-quarantine, a guard
# failure is an event, never a failed job. TARTCI_CCACHE_GUARD=0 disables it.
tartci_ccache_guard(){
  local cache="$1" out rc=0 budget
  [ "${TARTCI_CCACHE_GUARD:-1}" = 0 ] && { event ccache_guard "status=disabled"; return 0; }
  budget="${TARTCI_CCACHE_GUARD_BUDGET_SECS:-120}"
  out="$(python3 "$TARTCI_ROOT/scripts/ccache_guard.py" quarantine \
    --cache "$cache" --budget "$budget" --json 2>&1)" || rc=$?
  out="$(printf '%s' "$out" | tail -1 | python3 -c '
import json, sys
try:
    r = json.load(sys.stdin)
except Exception:
    print("unparsed"); sys.exit(0)
c = r.get("counts", {})
print("status=%s quarantined=%s zero_include=%s suspect=%s consistent=%s uninspectable=%s errors=%s batch=%s" % (
    r.get("status"), c.get("quarantined", 0), c.get("zero_include", 0),
    c.get("zero_include_suspect", 0), c.get("zero_include_consistent", 0),
    c.get("uninspectable", 0), c.get("quarantine_errors", 0), r.get("quarantine_dir", "-")))
' 2>/dev/null || echo unparsed)"
  event ccache_guard "rc=$rc $out"
  case "$out" in
    *"suspect=0 "*) ;;
    *) note "ccache guard: $out" ;;
  esac
  return 0
}

json_sanitize(){ printf '%s' "$1" | tr '\n\r\t"' '    '; }
# event KIND DETAIL [key=value ...]
# DETAIL stays the human-readable line. Each key=value after it is also
# written as a typed member of a "fields" object, so a reader can select on
# a value without parsing DETAIL. A value that is a JSON number is written as
# one; anything else is a string. Keys outside [a-z_][a-z0-9_]* are dropped.
event(){
  local kind="$1" detail="${2:-}" ts fields="" sep="" pair key value
  shift
  [ "$#" -eq 0 ] || shift
  for pair in "$@"; do
    case "$pair" in *=*) ;; *) continue ;; esac
    key="${pair%%=*}"
    value="${pair#*=}"
    [[ "$key" =~ ^[a-z_][a-z0-9_]*$ ]] || continue
    [ -n "$value" ] || continue
    if [[ "$value" =~ ^-?(0|[1-9][0-9]*)(\.[0-9]+)?$ ]]; then
      fields+="$sep\"$key\":$value"
    else
      value="${value//\\/\\\\}"
      fields+="$sep\"$key\":\"$(json_sanitize "$value")\""
    fi
    sep=","
  done
  [ -z "$fields" ] || fields=",\"fields\":{$fields}"
  ts="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  printf '{"ts":"%s","event":"%s","runner":"%s","vm":"%s","detail":"%s"%s}\n' \
    "$ts" "$(json_sanitize "$kind")" "$(json_sanitize "$RUNNER_NAME")" \
    "$(json_sanitize "${CURRENT_VM:-}")" "$(json_sanitize "$detail")" "$fields" >>"$EVENT_LOG"
}

heartbeat(){
  local phase="$1" ts state_file tmp_file
  # A newer phase from the supervisor ends any keepalive refresh of the old one.
  # Without the keepalive library loaded no refresher can have been started.
  ! declare -F tartci_heartbeat_keepalive_stop >/dev/null || tartci_heartbeat_keepalive_stop
  LAST_HEARTBEAT_PHASE="$phase"
  ts="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  state_file="$STATE_DIR/$RUNNER_NAME.state.json"
  # A killed heartbeat can leave its mktemp sibling behind. Sweep only this
  # runner's day-old siblings before creating the next atomic update.
  find "$STATE_DIR" -type f -name "$RUNNER_NAME.state.json.tmp.*" -mtime +1 -delete 2>/dev/null || true
  tmp_file="$(mktemp "$state_file.tmp.XXXXXX")" || return 1
  if cat >"$tmp_file" <<EOF
{"ts":"$ts","provider":"tart-macos","host":"$(json_sanitize "$HOST_NAME")","runner":"$RUNNER_NAME","vm":"${CURRENT_VM:-}","vm_ip":"$(json_sanitize "${CURRENT_IP:-}")","phase":"$(json_sanitize "$phase")","storage_health":"$(json_sanitize "$STORAGE_HEALTH_STATE")","lifecycle":"ephemeral","labels":"$(json_sanitize "$CURRENT_LABELS")","repo":"$(json_sanitize "$REPO")","run_id":"$(json_sanitize "${CURRENT_RUN_ID:-}")","job_id":"$(json_sanitize "${CURRENT_JOB_ID:-}")","assignment_observation":"$(json_sanitize "$CURRENT_JOB_CAPTURE_STATUS")","assignment_quarantine":"$(json_sanitize "$CURRENT_ASSIGNMENT_QUARANTINE")","serving_blocked_since":"$(json_sanitize "$SERVING_BLOCKED_SINCE")","serving_blocked_streak":$SERVING_BLOCKED_STREAK,"serving_blocked_last_phase":"$(json_sanitize "$SERVING_BLOCKED_LAST_PHASE")","serving_blocked_cause":"$(json_sanitize "$SERVING_BLOCKED_CAUSE")","supervisor_pid":"$SUPERVISOR_PID","supervisor_pid_started_at":"$(json_sanitize "$SUPERVISOR_PID_STARTED_AT")"}
EOF
  then
    if ! python3 - "$tmp_file" <<'PY'
import os, sys
fd = os.open(sys.argv[1], os.O_RDONLY)
try:
    os.fsync(fd)
finally:
    os.close(fd)
PY
    then
      rm -f "$tmp_file"
      return 1
    fi
    mv -f "$tmp_file" "$state_file"
    if ! python3 - "$STATE_DIR" <<'PY'
import errno, os, sys
fd = os.open(sys.argv[1], os.O_RDONLY)
try:
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno != errno.EINVAL:
            raise
finally:
    os.close(fd)
PY
    then
      return 1
    fi
  else
    rm -f "$tmp_file"
    return 1
  fi
}

# True when the parent this process started under has exited (it was
# reparented). $PPID is fixed at startup; ps reports the parent now. A
# supervisor launchd starts directly has parent 1 from the start, so it is
# never reported.
tartci_supervisor_orphaned(){
  local now
  now="$(ps -o ppid= -p "$$" 2>/dev/null | tr -d ' ')"
  [ -n "$now" ] && [ "$now" != "$PPID" ]
}

# One supervisor per lane. A lane's claim file names the supervisor serving
# it ("pid start"). A replacement that finds a live incumbent never takes the
# lane from it: it records that it is waiting (.handoff, for pool status),
# admits nothing and writes no heartbeat (the incumbent's state is the lane's),
# and claims only once the incumbent has exited. An incumbent leaves only when
# the lane is no longer its own, between jobs: its launcher exited (it is
# orphaned) or the claim names another live supervisor. So two supervisors
# never admit work for one lane, and two live managers of one lane settle on
# the first instead of trading the lane back and forth.
tartci_proc_start(){ ps -o lstart= -p "$1" 2>/dev/null | sed 's/ *$//'; }
tartci_lane_claim_path(){ printf '%s/%s.supervisor' "$STATE_DIR" "$RUNNER_NAME"; }
tartci_lane_handoff_path(){ printf '%s/%s.handoff' "$STATE_DIR" "$RUNNER_NAME"; }

# The live supervisor named in file $1 ("pid start"), if it is not this one.
tartci_lane_other_supervisor(){
  local line pid start
  line="$(head -n 1 "$1" 2>/dev/null)" || return 1
  pid="${line%% *}"; start="${line#* }"
  case "$pid" in ''|*[!0-9]*) return 1 ;; esac
  [ "$pid" != "$$" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  # A zombie answers kill -0 but has exited: it serves nothing.
  case "$(ps -o stat= -p "$pid" 2>/dev/null)" in Z*) return 1 ;; esac
  [ -n "$start" ] && [ "$(tartci_proc_start "$pid")" = "$start" ] || return 1
  printf '%s' "$pid"
}

# Take the lane once no other live supervisor holds it. After
# TARTCI_LANE_HANDOFF_MAX_WAIT seconds (default 6 h, longer than any job) it
# says so loudly, and keeps waiting: taking a lane from a live supervisor is
# the duplicate this exists to prevent.
tartci_lane_claim(){
  local claim handoff incumbent me waited=0 warned=0
  local max="${TARTCI_LANE_HANDOFF_MAX_WAIT:-21600}" poll="${TARTCI_LANE_HANDOFF_POLL:-$POLL}"
  claim="$(tartci_lane_claim_path)"; handoff="$(tartci_lane_handoff_path)"
  me="$$ $(tartci_proc_start "$$")"
  mkdir -p "$STATE_DIR" 2>/dev/null || true
  if incumbent="$(tartci_lane_other_supervisor "$claim")"; then
    printf '%s\n' "$me" >"$handoff" 2>/dev/null || true
    event supervisor_handoff_wait "incumbent=$incumbent"
    note "supervisor pid $incumbent still serves this lane; waiting for it to exit"
    while tartci_lane_other_supervisor "$claim" >/dev/null; do
      sleep "$poll"
      waited=$((waited + poll))
      if [ "$warned" = 0 ] && [ "$waited" -ge "$max" ]; then
        warned=1
        event supervisor_handoff_timeout "incumbent=$incumbent waited=${waited}s; still waiting"
      fi
    done
    event supervisor_handoff_done "incumbent=$incumbent waited=${waited}s"
  fi
  printf '%s\n' "$me" >"$claim" 2>/dev/null || true
  rm -f "$handoff" 2>/dev/null || true
}

# Rotate the event log between jobs only. Mid-job, the watchdog's mid-job
# guard (open_job_assignment) must still find the job_assigned row; at the
# loop top with no VM the last job is closed. A failed rename is retried on
# the next pass and never stops the lane.
tartci_event_log_rotate(){
  local size
  # A new lane has no log yet. Under set -e a failed `<` redirect would
  # end the lane, so check first.
  [ -f "$EVENT_LOG" ] || return 0
  size="$(wc -c 2>/dev/null <"$EVENT_LOG" | tr -d ' ')" || return 0
  case "$size" in ''|*[!0-9]*) return 0 ;; esac
  [ "$size" -ge "$EVENT_LOG_MAX_BYTES" ] || return 0
  mv -f "$EVENT_LOG" "$EVENT_LOG.1" 2>/dev/null || return 0
  event event_log_rotated "events.jsonl reached $size bytes; the previous rows are in events.jsonl.1" \
    "bytes=$size"
}

# The lane's claim names another live supervisor: this one is not the lane's.
tartci_lane_superseded(){
  tartci_lane_other_supervisor "$(tartci_lane_claim_path)" >/dev/null
}

tartci_storage_health_check(){
  local path="${1:-$TART_HOME}" mode="${2:-state}" result="" rc=0 status="unknown" reason=""
  local -a probe_args=(
    --path "$path"
    --timeout "$STORAGE_HEALTH_TIMEOUT"
    --failure-threshold "${TARTCI_STORAGE_HEALTH_FAILURE_THRESHOLD:-2}"
    --recovery-threshold "${TARTCI_STORAGE_HEALTH_RECOVERY_THRESHOLD:-3}"
    # Hysteresis is per lane: one lane whose own probe keeps timing out must
    # not hold every sibling lane on the host in quarantine. A store-wide
    # failure (an unreapable probe) still quarantines every lane.
    --observer "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}"
  )
  if [ -n "${TARTCI_STORAGE_HEALTH_STATE:-}" ]; then
    probe_args+=(--state "$TARTCI_STORAGE_HEALTH_STATE")
  fi
  [ "$mode" = observe ] && probe_args+=(--observe-only)
  result="$(python3 "$TARTCI_ROOT/scripts/storage_health.py" ${probe_args[@]+"${probe_args[@]}"} 2>&1)" || rc=$?
  rc="${rc:-0}"
  [ "${PRINT_STORAGE_HEALTH:-0}" = 1 ] && printf '%s\n' "$result"
  if [ "$rc" -eq 0 ]; then
    local now
    now="$(date +%s)"
    if [ "$STORAGE_HEALTH_STATE" != ok ] \
        || [ $((now - STORAGE_HEALTH_OK_EVENT_AT)) -ge "$STORAGE_HEALTH_OK_EVENT_SECS" ]; then
      event storage_health "Tart store probe succeeded" \
        "state=ok" "path=$path"
      STORAGE_HEALTH_OK_EVENT_AT="$now"
    fi
    STORAGE_HEALTH_STATE=ok
    return 0
  fi
  reason="$(printf '%s\n' "$result" | tail -1)"
  STORAGE_HEALTH_STATE=unknown
  # The watchdog classifies a hang host-wide (tcc_wedge.py) and records its
  # verdict on the internal volume. When it is a wedged tccd, say so and name
  # the heal outcome, so the lane log, the heartbeat and the fleet check carry
  # the cause instead of "health unknown". The read never touches the store.
  local cause="" heal_outcome=""
  cause="$(python3 "$TARTCI_ROOT/scripts/tcc_wedge.py" --lane-cause 2>/dev/null || true)"
  case "$cause" in
    "tcc_attribution_wedge "*)
      heal_outcome="${cause#tcc_attribution_wedge }"
      event tcc_attribution_wedge "Tart store opens hang on a wedged TCC daemon" \
        "state=unknown" "path=$path" "reason=$reason" "heal=$heal_outcome"
      heartbeat tcc-attribution-wedge
      note "Tart store health is unknown — TCC attribution wedge (sandboxd/tccd not answering Removable Volumes checks; heal: $heal_outcome) — deferring new VM admission"
      ;;
    "tcc_prompt_pending "*)
      # Same blocked heartbeat phase as the wedge: admission waits on TCC.
      heal_outcome="${cause#tcc_prompt_pending }"
      event tcc_prompt_pending "Tart store opens wait behind an unanswered privacy consent alert" \
        "state=unknown" "path=$path" "reason=$reason" "heal=$heal_outcome"
      heartbeat tcc-attribution-wedge
      note "Tart store health is unknown — a macOS privacy consent alert is waiting on the console (owner paged; heal: $heal_outcome) — deferring new VM admission"
      ;;
    *)
      event yielded_storage_health "Tart store probe failed" \
        "state=unknown" "path=$path" "reason=$reason"
      heartbeat yielded-storage-health
      note "Tart store health is unknown — deferring new VM admission"
      ;;
  esac
  return 75
}

runtime_emit_complete(){
  [ "${TARTCI_RUNTIME_MEASURE:-0}" = 1 ] || return 0
  local status="$1" failure_class="$2" exit_code="$3" timing_path="$4" log_dir="$5"
  python3 "$TARTCI_ROOT/scripts/runtime_measure.py" complete \
    --repo "$REPO" \
    --workflow "${CURRENT_WORKFLOW_NAME:-$WORKFLOW_NAME}" \
    --provider tart-macos \
    --platform macos \
    --arch arm64 \
    --runner-name "$RUNNER_NAME" \
    --vm-name "${CURRENT_VM:-$RUNNER_NAME}" \
    --labels "$CURRENT_LABELS" \
    --run-id "${CURRENT_RUN_ID:-}" \
    --job-id "${CURRENT_JOB_ID:-}" \
    --golden "$GOLDEN" \
    --cache-mode unknown \
    --cache-mode-source unknown \
    --status "$status" \
    --failure-class "$failure_class" \
    --exit-code "$exit_code" \
    --timing-path "$timing_path" \
    --log-dir "$log_dir" \
    --json >/dev/null 2>&1 || note "runtime measurement emit failed (ignored)"
}

# Running macOS guests per `tart list`, or `unknown` when the inventory cannot
# be read. A slow or failed listing is not a full host. One bounded retry with
# a longer timeout rides out a transient stall; after that new clones wait for
# inventory to recover. Reservations cannot prove Tart or storage is healthy.
running_macos_vms(){
  local count inventory_timeout retry_timeout
  inventory_timeout="${TARTCI_TART_INVENTORY_TIMEOUT_SECS:-5}"
  retry_timeout="${TARTCI_TART_INVENTORY_RETRY_TIMEOUT_SECS:-15}"
  if count="$(python3 "$TARTCI_ROOT/scripts/tart_inventory.py" \
      --timeout-seconds "$inventory_timeout" 2>/dev/null)" \
    || count="$(python3 "$TARTCI_ROOT/scripts/tart_inventory.py" \
      --timeout-seconds "$retry_timeout" 2>/dev/null)"; then
    printf '%s\n' "$count"
    return 0
  fi
  printf 'unknown\n'
}

queued_work(){
  if [ -n "$WORKFLOW_TIERS" ]; then
    local tier_labels q total=0
    while IFS= read -r tier_labels; do
      [ -n "$tier_labels" ] || continue
      q="$(tier_queued_work "$tier_labels" "${SCAN_FORCE_REFRESH:-0}")" || { printf '%s\n' ERR; return 0; }
      printf '%s' "$q" | grep -qxE '[0-9]+' || { printf '%s\n' ERR; return 0; }
      total=$((total + q))
    done <<< "$TIER_LABELS_CONFIG"
    printf '%s\n' "$total"
    return 0
  fi
  # Slot priority reads the event class and age of what this scan counted.
  local detail_args=()
  if declare -F tartci_slot_priority_enabled >/dev/null && tartci_slot_priority_enabled; then
    detail_args=(--detail-file "$(tartci_slot_priority_detail_file lane)")
  fi
  run_scan_capture python3 "$TARTCI_ROOT/scripts/queue_scan.py" \
    --repo "$REPO" \
    ${WORKFLOW_ARGS[@]+"${WORKFLOW_ARGS[@]}"} \
    ${detail_args[@]+"${detail_args[@]}"} \
    --event-log "${EVENT_LOG:-}" \
    --labels "$LABELS" \
    --provider tart-macos \
    --lane-id "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" \
    --state-file "$STATE_DIR/queue-scan.json" \
    --shared-cache-file "${TARTCI_SHARED_QUEUE_CACHE:-$HOME/.tartci/state/queue-discovery.json}" \
    --max-age-seconds 0 \
    --min-age-seconds "$MIN_QUEUED_AGE" \
    ${SCAN_FORCE_REFRESH:+--force-refresh} \
    --match-labels 1 || echo ERR
}

print_queued_work(){
  if [ "$ASSIGNMENT_MODE" = event-class-v2 ]; then
    tartci_assignment_v2_total_demand
  else
    queued_work
  fi
}

tier_workflow_args(){
  local selected="$1" entry tier_labels workflow
  while IFS= read -r entry; do
    entry="${entry%$'\r'}"
    [ -n "$entry" ] || continue
    tier_labels="${entry%%|*}"
    workflow="${entry#*|}"
    [ "$tier_labels" = "$selected" ] && printf '%s\n' "$workflow"
  done <<< "$WORKFLOW_TIERS"
}

# tier_force_once <forced-sets> <tier labels>: prints `1|<forced-sets>` when the
# tier's workflow set is not yet in <forced-sets> (each set follows a newline,
# so command substitution cannot strip one), else `0|<forced-sets>`. queue_scan.py shares one discovery snapshot per repository
# and workflow set across labels, and a forced scan publishes it, so a later
# tier of the same set reads that fresh snapshot instead of spending another
# uncached discovery on the fleet's API budget. Workflow names hold no newline.
tier_force_once(){
  local forced="$1" set
  set="$(tier_workflow_args "$2" | sort | tr '\n' '|')"
  case "$forced"$'\n' in
    *$'\n'"$set"$'\n'*) printf '0|%s' "$forced" ;;
    *) printf '1|%s' "$forced"$'\n'"$set" ;;
  esac
}

tier_queued_work(){
  local tier_labels="$1" force_refresh="${2:-0}" workflow tier_args=() scan_cmd=()
  while IFS= read -r workflow; do
    [ -n "$workflow" ] && tier_args+=(--workflow "$workflow")
  done < <(tier_workflow_args "$tier_labels")
  [ "${#tier_args[@]}" -gt 0 ] || return 1
  scan_cmd=(python3 "$TARTCI_ROOT/scripts/queue_scan.py" \
    --repo "$REPO" \
    ${tier_args[@]+"${tier_args[@]}"} \
    --labels "$LABELS,$tier_labels" \
    --event-log "${EVENT_LOG:-}" \
    --provider tart-macos-tier \
    --lane-id "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}-$tier_labels" \
    --state-file "$STATE_DIR/queue-scan.json" \
    --shared-cache-file "${TARTCI_SHARED_QUEUE_CACHE:-$HOME/.tartci/state/queue-discovery.json}" \
    --max-age-seconds 0 \
    --min-age-seconds "$MIN_QUEUED_AGE")
  [ "$force_refresh" = 1 ] && scan_cmd+=(--force-refresh)
  # After a served job, read that job's run first: its dependent job (queued as
  # the served one ended) is otherwise visible only when the run's turn in the
  # bounded rotation comes up.
  if [ "$force_refresh" = 1 ] && printf '%s' "${SCAN_PRIORITY_RUN:-}" | grep -qxE '[1-9][0-9]*'; then
    scan_cmd+=(--priority-run "$SCAN_PRIORITY_RUN")
  fi
  if [ "$ASSIGNMENT_MODE" != event-class-v2 ] \
     && declare -F tartci_slot_priority_enabled >/dev/null \
     && tartci_slot_priority_enabled; then
    scan_cmd+=(--detail-file "$(tartci_slot_priority_detail_file "$tier_labels")")
  fi
  run_scan_capture ${scan_cmd[@]+"${scan_cmd[@]}"} --match-labels 1
}

# Print `count|registration labels|zero-based tier`. A scan error at any tier is
# fail-closed: never skip a blind higher class and hand its capacity to a lower
# one. With no tier config this is the legacy single-label queue scan.
# Fair share (vm-lease.lib.sh): while lease_fit holds this lane at not_now
# and its demand clock has not started, scan at most once per
# TARTCI_FAIR_SHARE_PROBE_SECS (default 300) to learn whether it has queued
# work. Off, or with the clock running, this costs nothing.
FAIR_SHARE_PROBE_AT=0
# The scan's slot-demand detail file for a tier (written only while slot
# priority is on), or nothing.
fair_share_detail_file(){
  declare -F tartci_slot_priority_detail_file >/dev/null || return 0
  tartci_slot_priority_detail_file "$(tartci_slot_priority_key "${1:-0}")"
}
fair_share_demand_probe(){
  local now selection fq flabels ftier
  tartci_fair_share_enabled || return 0
  [ "${LEASE_FIT_LAST_VERDICT:-}" = not_now ] || return 0
  [ "$TARTCI_FAIR_DEMAND_SINCE" -eq 0 ] || return 0
  now="$(date +%s)"
  [ $((now - FAIR_SHARE_PROBE_AT)) -ge "${TARTCI_FAIR_SHARE_PROBE_SECS:-300}" ] || return 0
  FAIR_SHARE_PROBE_AT="$now"
  tartci_heartbeat_keepalive_start
  # The first look after a served job skips the scan caches here too: the job
  # that one queued as it ended is newer than the shared snapshot
  # (refresh_after_serve).
  selection="$(SCAN_PRIORITY_RUN="${SCAN_REFRESH_RUN:-}" next_selection "${SCAN_REFRESH_NEXT:-0}")"
  SCAN_REFRESH_NEXT=0
  tartci_heartbeat_keepalive_stop
  LEASE_WAIT_SELECTION="$selection"
  IFS='|' read -r fq flabels ftier <<< "$selection"
  tartci_fair_share_demand_seen "$fq" "$flabels" "$(fair_share_detail_file "$ftier")"
  case "$fq" in ''|*[!0-9]*) ;; *) event fair_share_demand_probe "queued=$fq labels=$flabels tier=$ftier" ;; esac
}

# Fair share would make this lane yield, but its slot-demand detail is stale
# (it was busy running a job), so it cannot tell whether it holds the queue
# head (vm-lease.lib.sh tartci_fair_share_hold_reason). Scan once: when the
# verdict first turns to yield (at most once a minute), then at most once per
# TARTCI_FAIR_SHARE_PROBE_SECS. Returns 0 when it scanned.
FAIR_SHARE_HOLD_PROBE_AT=0
fair_share_hold_probe(){
  local now since selection fq flabels ftier
  now="$(date +%s)"
  since=$((now - FAIR_SHARE_HOLD_PROBE_AT))
  if [ "${LEASE_FIT_LAST_VERDICT:-}" = yield ]; then
    [ "$since" -ge "${TARTCI_FAIR_SHARE_PROBE_SECS:-300}" ] || return 1
  else
    [ "$since" -ge 60 ] || return 1
  fi
  FAIR_SHARE_HOLD_PROBE_AT="$now"
  tartci_heartbeat_keepalive_start
  # The first look after a served job skips the scan caches here too: the job
  # that one queued as it ended is newer than the shared snapshot
  # (refresh_after_serve).
  selection="$(SCAN_PRIORITY_RUN="${SCAN_REFRESH_RUN:-}" next_selection "${SCAN_REFRESH_NEXT:-0}")"
  SCAN_REFRESH_NEXT=0
  tartci_heartbeat_keepalive_stop
  IFS='|' read -r fq flabels ftier <<< "$selection"
  tartci_fair_share_demand_seen "$fq" "$flabels" "$(fair_share_detail_file "$ftier")"
  event fair_share_hold_probe "queued=$fq labels=$flabels tier=$ftier"
  return 0
}

# rank_selection <queued> <labels> <tier>: sets SLOT_RANK_LABELS and
# SLOT_RANK_TIER, the class this lane is ranked (and yields) as while it wants a
# slot for that selection. It is the selected class, with one exception.
#
# A lane that serves a short job's class first (a journey of two minutes ahead
# of a proof of forty) selects that class whenever such a job is queued. When
# the job is not a merge group's, the lane would rank as `other` (or as
# `pull_request`) although its next job is a merge group's, and the merge-group
# job would lose its place on the host to every other repository's. So a lane
# whose selected class holds nothing but declared short jobs, the oldest not a
# merge group's, is ranked as its next class with queued work when that is a
# merge group's. The lane still boots the short job first: that costs the merge
# group minutes, where the reverse would cost the short job, which may gate a
# release, a whole proof. Only the next class counts: with a pull request's
# proof in between, the merge-group job is not what follows.
#
# One more scan, only while such a short job is selected; it shares the
# discovery snapshot. Any doubt keeps the selected class. Must run in the
# supervisor's own shell.
SLOT_RANK_LABELS=""
SLOT_RANK_TIER=0
rank_selection(){
  local q="$1" labels="$2" selected="$3" tier_labels tier=0 next_q was="$SLOT_RANK_LABELS"
  SLOT_RANK_LABELS="$labels"
  SLOT_RANK_TIER="$selected"
  [ -n "${TARTCI_SHORT_JOBS:-}" ] && [ -n "$TIER_LABELS_CONFIG" ] || return 0
  [ "$ASSIGNMENT_MODE" != event-class-v2 ] || return 0
  printf '%s|%s' "$q" "$selected" | grep -qxE '[1-9][0-9]*\|[0-9]+' || return 0
  tartci_slot_priority_enabled || return 0
  case "$(tartci_slot_priority_demand "$selected")" in
    "other short"|"pull_request short") ;;
    *) return 0 ;;
  esac
  while IFS= read -r tier_labels; do
    [ -n "$tier_labels" ] || continue
    if [ "$tier" -gt "$selected" ]; then
      next_q="$(tier_queued_work "$tier_labels" 0)" || return 0
      printf '%s' "$next_q" | grep -qxE '[0-9]+' || return 0
      if [ "$next_q" -gt 0 ]; then
        case "$(tartci_slot_priority_demand "$tier")" in "merge_group "*) ;; *) return 0 ;; esac
        SLOT_RANK_LABELS="$LABELS,$tier_labels"
        SLOT_RANK_TIER="$tier"
        [ "$was" = "$SLOT_RANK_LABELS" ] || event slot_rank_carried \
          "short job selected (labels=$labels tier=$selected); ranked as the waiting merge-group job (labels=$SLOT_RANK_LABELS tier=$tier)"
        return 0
      fi
    fi
    tier=$((tier + 1))
  done <<< "$TIER_LABELS_CONFIG"
}

# A lane whose lease does not fit never reaches the scan, so a lane that began
# waiting for cores straight after a job had no slot-priority intent: the next
# freed slot went to a job queued after its own. While lease_fit says not_now,
# scan at once when the wait begins and then every
# TARTCI_SLOT_PRIORITY_WAIT_SCAN_SECS (default 180, below the 300 s after which
# demand detail reads as unknown), and record the class for
# tartci_slot_priority_lease_wait, which writes the intent with the job's own
# queue time. Only a scan made during the wait proves demand: a detail file left
# by an earlier scan may describe the job this lane has just run. No queued work,
# or a class whose JIT admission is blocked, withdraws the intent; a failed scan
# creates none and is retried after 60 s.
SLOT_WAIT_SCAN_AT=0
LEASE_WAIT_SELECTION=""
slot_priority_wait_scan(){
  local now selection q labels tier group every="${TARTCI_SLOT_PRIORITY_WAIT_SCAN_SECS:-180}"
  tartci_slot_priority_enabled || return 0
  [ "${LEASE_FIT_LAST_VERDICT:-}" = not_now ] || return 0
  case "$every" in ''|*[!0-9]*|0) every=180 ;; esac
  now="$(date +%s)"
  [ $((now - SLOT_WAIT_SCAN_AT)) -ge "$every" ] || return 0
  SLOT_WAIT_SCAN_AT="$now"
  # The fair-share probe may have scanned in this same pass.
  selection="$LEASE_WAIT_SELECTION"
  tartci_heartbeat_keepalive_start
  if [ -z "$selection" ]; then
    selection="$(SCAN_PRIORITY_RUN="${SCAN_REFRESH_RUN:-}" next_selection "${SCAN_REFRESH_NEXT:-0}")"
    SCAN_REFRESH_NEXT=0
  fi
  IFS='|' read -r q labels tier <<< "$selection"
  if ! printf '%s' "$q" | grep -qxE '[0-9]+'; then
    tartci_heartbeat_keepalive_stop
    SLOT_WAIT_SCAN_AT=$((now - every + 60))
    return 0
  fi
  if [ "$q" -gt 0 ]; then
    group="$(runner_group_id_for_tier "$tier")" || group=""
    if [ -n "$group" ] && ! jit_admission_denied "$group" "$labels"; then
      rank_selection "$q" "$labels" "$tier"
      _tartci_slot_priority_mark "$SLOT_RANK_LABELS" "$SLOT_RANK_TIER"
      event slot_priority_wait_scan "queued=$q labels=$labels tier=$tier ranked_tier=$SLOT_RANK_TIER"
      tartci_heartbeat_keepalive_stop
      return 0
    fi
  fi
  tartci_heartbeat_keepalive_stop
  tartci_slot_priority_withdraw
}

select_work(){
  local tier_labels q tier=0 legacy_selection v2_selection
  if [ "$ASSIGNMENT_MODE" = observe ]; then
    legacy_selection="$(ASSIGNMENT_MODE=legacy select_work)"
    v2_selection="$(tartci_assignment_v2_observe)"
    if [ -n "$v2_selection" ]; then
      note "assignment-v2 observe legacy=$legacy_selection v2=$v2_selection"
      event assignment_v2_observe "legacy=$legacy_selection v2=$v2_selection"
    fi
    printf '%s\n' "$legacy_selection"
    return 0
  fi
  if [ "$ASSIGNMENT_MODE" = event-class-v2 ]; then
    tartci_assignment_v2_select
    return 0
  fi
  if [ -z "$WORKFLOW_TIERS" ]; then
    q="$(queued_work)"
    printf '%s|%s|0\n' "$q" "$LABELS"
    return 0
  fi
  # A forced refresh bypasses the cache once per workflow set, not once per
  # tier (tier_force_once).
  local force=0 forced_sets="" verdict
  while IFS= read -r tier_labels; do
    [ -n "$tier_labels" ] || continue
    if [ "${SCAN_FORCE_REFRESH:-0}" = 1 ]; then
      verdict="$(tier_force_once "$forced_sets" "$tier_labels")"
      force="${verdict%%|*}"
      forced_sets="${verdict#*|}"
    fi
    if ! q="$(tier_queued_work "$tier_labels" "$force")"; then
      printf 'ERR|%s|%s\n' "$LABELS" "$tier"
      return 0
    fi
    if ! printf '%s' "$q" | grep -qxE '[0-9]+'; then
      printf 'ERR|%s|%s\n' "$LABELS" "$tier"
      return 0
    fi
    if [ "$q" -gt 0 ]; then
      printf '%s|%s,%s|%s\n' "$q" "$LABELS" "$tier_labels" "$tier"
      return 0
    fi
    tier=$((tier + 1))
  done <<< "$TIER_LABELS_CONFIG"
  printf '0|%s|%s\n' "$LABELS" "$tier"
}

# A queue head can be visible while its VM class is temporarily over the
# host's capacity budget. Check each queued class without taking a lease and
# choose the first class that fits. A fitting higher tier always wins.
select_work_with_capacity_fallback(){
  local selection="$1" q selected_labels selected_tier tier_labels tier=0 candidate_q fit_rc
  IFS='|' read -r q selected_labels selected_tier <<< "$selection"
  [ -n "$TIER_LABELS_CONFIG" ] || { printf '%s\n' "$selection"; return 0; }
  printf '%s' "$q" | grep -qxE '[1-9][0-9]*' || { printf '%s\n' "$selection"; return 0; }
  tartci_lease_fit_enabled || { printf '%s\n' "$selection"; return 0; }
  fit_rc=0
  TARTCI_LEASE_FIT_NO_STAMP=1 TARTCI_LEASE_FIT_NO_RECORD=1 \
    tartci_lease_fit_probe "$selected_labels" >/dev/null 2>&1 || fit_rc=$?
  case "$fit_rc" in
    0) printf '%s\n' "$selection"; return 0 ;;
    3|4) ;;
    *) printf '%s\n' "$selection"; return 0 ;;
  esac
  while IFS= read -r tier_labels; do
    [ -n "$tier_labels" ] || continue
    if [ "$tier" -gt "$selected_tier" ]; then
      candidate_q="$(tier_queued_work "$tier_labels" 0)" || {
        printf '%s\n' "$selection"; return 0;
      }
      printf '%s' "$candidate_q" | grep -qxE '[1-9][0-9]*' || {
        tier=$((tier + 1)); continue;
      }
      selected_labels="$LABELS,$tier_labels"
      fit_rc=0
      TARTCI_LEASE_FIT_NO_STAMP=1 TARTCI_LEASE_FIT_NO_RECORD=1 \
        tartci_lease_fit_probe "$selected_labels" >/dev/null 2>&1 || fit_rc=$?
      if [ "$fit_rc" -eq 0 ]; then
        event capacity_fallback "from_tier=$selected_tier to_tier=$tier labels=$selected_labels"
        printf '%s|%s|%s\n' "$candidate_q" "$selected_labels" "$tier"
        return 0
      fi
      case "$fit_rc" in
        3|4) ;;
        *) printf '%s\n' "$selection"; return 0 ;;
      esac
    fi
    tier=$((tier + 1))
  done <<< "$TIER_LABELS_CONFIG"
  printf '%s\n' "$selection"
}

# refresh_after_serve <served> <labels>: prints 1 when the lane's next
# selection must bypass the scan caches, else 0. A merge-group run can queue a
# dependent job the moment the job this lane served ends (Vellum's
# sterile-consumer waits on its GPU proof and is created seconds before the VM
# tears down). The shared discovery snapshot is up to TARTCI_QUEUE_DISCOVERY_TTL_SECS
# (160 s) old, so the freed lane's first scan does not see that job, finds
# PR-class work instead and boots it: on 2026-11-15..17, 16 of 42 Vellum
# merge-group sterile jobs waited behind a ~35 min PR proof that way. A served
# job of a class whose label ends in -merge-group triggers it. A lane with
# TARTCI_REFRESH_AFTER_EVERY_SERVE=1 (profile `refresh_after_every_serve`)
# triggers it after every served job: Vellum serves sterile-consumer as its own
# first class, and every proof, of any event, queues one as it ends. It costs
# one uncached scan per such job.
refresh_after_serve(){
  if [ "${1:-0}" = 1 ] && [ -n "${2:-}" ]; then
    case ",${2:-}," in *-merge-group,*) printf '%s\n' 1; return 0 ;; esac
    # Not after a journey (a class label ending in -sterile-consumer): that is
    # what the refresh looks for, and nothing is created when one ends. The rule
    # is the class, not its place in the lane: a release tag's proof may be the
    # first class, and it queues a journey like every other proof.
    # Tier loop only, as the profile validator requires; a hand-set env on a
    # single-label or event-class-v2 lane stays off.
    if [ "${TARTCI_REFRESH_AFTER_EVERY_SERVE:-0}" = 1 ] && [ -n "${TIER_LABELS_CONFIG:-}" ] \
       && [ "${ASSIGNMENT_MODE:-legacy}" != event-class-v2 ]; then
      case "${2##*,}" in *-sterile-consumer) ;; *) printf '%s\n' 1; return 0 ;; esac
    fi
  fi
  printf '%s\n' 0
}

# next_selection <force>: the loop's selection. With force=1 it bypasses the
# shared discovery cache (legacy tiers: queue_scan.py --force-refresh) or the
# event-class-v2 selection cache, exactly as claim_delay_gate's live recheck.
next_selection(){
  if [ "${1:-0}" != 1 ]; then
    select_work
  elif [ "$ASSIGNMENT_MODE" = event-class-v2 ]; then
    tartci_assignment_v2_select 1
  else
    SCAN_FORCE_REFRESH=1 select_work
  fi
}

# claim_delay_gate <labels> <tier> <queued> — prints `claim` or `backoff`. Off
# (delay 0): prints `claim` with no sleep and no scan. On: claims at once unless
# the faster hosts' published supply can take every queued job of the class
# (tartci_claim_delay_decision); only then sleeps the delay and re-runs the
# lane's own selection exactly once, live. The selection must be the SAME class
# (labels and tier) the caller chose: a count of 0 means a faster host took the
# work, and a different class (the original tier drained while a lower one
# remains) would boot the wrong class, so both back off and the next poll
# reselects. A scan error claims (fail open).
claim_delay_gate(){
  local orig_labels="${1:-}" orig_tier="${2:-0}" orig_q="${3:-}" selection q labels tier
  local delay decision
  delay="$(tartci_claim_delay_seconds)"
  [ "$delay" -gt 0 ] || { printf '%s\n' claim; return 0; }
  decision="$(tartci_claim_delay_decision "$orig_tier" "$orig_q")"
  case "$decision" in
    sleep\ *) ;;
    *)
      event claim_delay_skipped "delay=${delay}s labels=$orig_labels ${decision#claim }"
      printf '%s\n' claim
      return 0
      ;;
  esac
  event claim_delay_wait "delay=${delay}s labels=$orig_labels ${decision#sleep }"
  # Written here, just before the sleep, so the heartbeat is never older than
  # the delay; CLAIM_DELAY_MAX_SECONDS keeps that below every reader's
  # staleness floor (120 s), so the lane never reads as dead while it waits.
  heartbeat yielding
  sleep "$delay"
  # Again before the live recheck, which can itself take a while.
  heartbeat yielding
  # Bypass every cache: a cached count predates the delay and could not show
  # that a faster host took the work. An event-class-v2 selection keeps its
  # own cache, which only a forced selection skips.
  if [ "$ASSIGNMENT_MODE" = event-class-v2 ]; then
    selection="$(tartci_assignment_v2_select 1)"
  else
    selection="$(SCAN_FORCE_REFRESH=1 select_work)"
  fi
  IFS='|' read -r q labels tier <<< "$selection"
  if printf '%s' "$q" | grep -qxE '[0-9]+'; then
    if [ "$q" -eq 0 ] || [ "$labels" != "$orig_labels" ] || [ "$tier" != "$orig_tier" ]; then
      printf '%s\n' backoff; return 0
    fi
  fi
  printf '%s\n' claim
}

higher_priority_demand(){
  local selected_tier="$1" tier_labels q tier=0 forced_sets="" verdict
  [ "$selected_tier" -gt 0 ] || return 1
  while IFS= read -r tier_labels; do
    [ -n "$tier_labels" ] || continue
    [ "$tier" -lt "$selected_tier" ] || break
    # Live, but one uncached discovery per workflow set (tier_force_once).
    verdict="$(tier_force_once "$forced_sets" "$tier_labels")"
    forced_sets="${verdict#*|}"
    q="$(tier_queued_work "$tier_labels" "${verdict%%|*}")" || return 0
    printf '%s' "$q" | grep -qxE '[0-9]+' || return 0
    [ "$q" -eq 0 ] || return 0
    tier=$((tier + 1))
  done <<< "$TIER_LABELS_CONFIG"
  return 1
}

# priority_demand — how many jobs a higher-priority lane currently has WAITING or
# RUNNING. Used by the opt-in idle gate so a secondary lane yields its VM slot.
#
# Returns 0 (and never calls gh) when the feature is OFF (YIELD_WORKFLOW empty),
# so the primary gate runner / release lane are unaffected. When ON, it counts
# queued + in_progress jobs of the YIELD_WORKFLOW whose requested labels are a
# SUBSET of the priority lane's labels (YIELD_LABELS) — GitHub's assignment rule:
# a runner serves a job iff it advertises every label the job requests. We scan
# BOTH queued and in_progress because a priority run can flip to in_progress
# (its GitHub-hosted resolver/classify job) before its self-hosted leg is queued.
#
# That widening has a cost, which `--exclude-assigned 1` pays back: an
# in_progress job that ALREADY holds a runner_name is being served, and on the
# hosted resolver leg it will never occupy a self-hosted slot at all -- yet it
# still reserved one, for as long as it ran. A host was observed with both VM
# slots free and a release job queued, indefinitely yielding to a priority lane
# whose own supervisors reported nothing queued. Excluding assigned jobs keeps
# the race guard (an unassigned in_progress job still counts) while dropping the
# reservation that cannot be used.
#
# Use the same host-shared discovery cache as queued_work. Priority lanes often
# watch a second workflow (for example Sanitizers yielding to Build and Test);
# queue_scan budgets two shared workflows per host and serializes their refreshes.
# Non-zero output means "a priority job needs a slot — do not boot the secondary
# VM".
# Guest slots already held on this host: running guests or live reservations
# (a reservation covers a sibling between its slot claim and its VM), whichever
# is larger. Unreadable counts as full: yielding is the safe direction.
last_slot_occupancy(){
  local held reserved
  held="${r:-}"
  case "$held" in ''|*[!0-9]*) held="$(running_macos_vms 2>/dev/null)" ;; esac
  case "$held" in ''|*[!0-9]*) printf '%s\n' 99; return 0 ;; esac
  reserved="$(tartci_count_reservations 2>/dev/null)"
  case "$reserved" in ''|*[!0-9]*) printf '%s\n' 99; return 0 ;; esac
  [ "$reserved" -le "$held" ] || held="$reserved"
  printf '%s\n' "$held"
}

# yield_labels_for_selection — the priority labels this poll yields to. A lane
# that set merge_group_labels yields, while its selected class is a merge group,
# only to the priority jobs those labels serve: a Vellum merge group then still
# leaves the last slot to Pulp merge-group and release work, but no longer to a
# Pulp PR head. Without that, Pulp's own PR-head yield to Vellum merge groups
# (yield_pr_head_to) and this yield cancelled out, and the slot went to a Pulp
# supervisor that has no such yield. Any other class, or the key unset, keeps
# YIELD_LABELS.
#
# A merge group is the demanded job's event, not only a class label: a lane
# whose class serves both events (Vellum's sterile-consumer journey, which
# every merge-queue group needs) selected a merge_group job under a label with
# no -merge-group suffix, so it yielded to Pulp PR heads and the merge queue
# stalled behind them (m5s, 2026-12-16T04:06Z). The scan's slot-demand detail
# for the selected class records each job's event; merge_group demand there
# selects the merge-group list too.
#
# A lane that set release_labels yields, while its selected class is a release
# (a label ending in -release), only to the jobs those labels serve: a Vellum
# release tag leaves the last slot to a Pulp merge group, not to a Pulp PR head.
selection_has_merge_group_demand(){
  local detail
  detail="$(fair_share_detail_file "${selected_tier:-0}" 2>/dev/null)" || return 1
  [ -n "$detail" ] && [ -r "$detail" ] || return 1
  [ "$(python3 "$TARTCI_ROOT/scripts/fair_share.py" hold-reason "$detail" 2>/dev/null)" \
    = merge_group_demand ]
}

yield_labels_for_selection(){
  if [ -n "$YIELD_LABELS_RELEASE" ]; then
    case ",${selected_labels:-$LABELS}," in
      *-release,*) printf '%s\n' "$YIELD_LABELS_RELEASE"; return 0 ;;
    esac
  fi
  if [ -n "$YIELD_LABELS_MERGE_GROUP" ]; then
    # SLOT_RANK_LABELS: a short job selected ahead of a waiting merge group's
    # does not widen the yield (rank_selection).
    case ",${selected_labels:-$LABELS},${SLOT_RANK_LABELS:-}," in
      *-merge-group,*) printf '%s\n' "$YIELD_LABELS_MERGE_GROUP"; return 0 ;;
    esac
    if selection_has_merge_group_demand; then
      printf '%s\n' "$YIELD_LABELS_MERGE_GROUP"
      return 0
    fi
  fi
  printf '%s\n' "$YIELD_LABELS"
}

priority_demand(){
  local yield_labels scan_suffix=""
  [ -n "$YIELD_WORKFLOW" ] || { printf '%s\n' 0; return 0; }
  if [ "$YIELD_LAST_SLOT_ONLY" = 1 ] \
     && [ "$(last_slot_occupancy)" -lt "$(( ${cap:-$(tartci_effective_cap)} - 1 ))" ]; then
    printf '%s\n' 0; return 0
  fi
  # FAIL CLOSED. If we cannot read priority-lane demand, assume there IS demand
  # (print 1 → the loop gate yields) rather than booting blind. gh errors
  # (rate-limit / 5xx) cluster during exactly the load spikes when the gate most
  # needs its slot, so a fail-OPEN guard would let the secondary grab the gate's
  # slot precisely when that is most harmful. Worst case of fail-closed is an
  # advisory lane that idles during a gh outage — strictly safer than risking the
  # required gate. (`local x=$(...)` masks the substitution's exit code, so vars
  # are declared first and assigned separately so `||` actually fires.)
  yield_labels="$(yield_labels_for_selection)"
  # Each narrower set keeps its own scan state, so no label set's cached count
  # answers for another.
  case "$yield_labels" in
    "$YIELD_LABELS") ;;
    "$YIELD_LABELS_RELEASE") scan_suffix="-release" ;;
    *) scan_suffix="-merge-group" ;;
  esac
  run_scan_capture python3 "$TARTCI_ROOT/scripts/queue_scan.py" \
    --repo "${YIELD_REPO:-$REPO}" \
    --workflow "$YIELD_WORKFLOW" \
    --labels "$yield_labels" \
    --job-statuses queued,in_progress \
    --provider tart-macos-priority \
    --exclude-assigned 1 \
    --lane-id "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}-priority$scan_suffix" \
    --state-file "$STATE_DIR/priority-queue-scan$scan_suffix.json" \
    --shared-cache-file "${TARTCI_SHARED_QUEUE_CACHE:-$HOME/.tartci/state/queue-discovery.json}" \
    --max-age-seconds 0 \
    --match-labels 1 \
    || { printf '%s\n' 1; return 0; }
}

# yield_demand — priority_demand, except that a lane
# yielding to ANOTHER repository's work (last_slot_yield) stops yielding while
# fair share calls it starved (scripts/fair_share.py). Without this a starved
# Vellum lane whose boot would take m5's last slot still yields whenever any
# Pulp gate job is queued, which is the steady-queue case fair share exists
# for. A yield to this lane's own repository (yield_to_workflow) is untouched:
# fair share never reorders one repository. Prints 0 (and never scans) when
# lifted.
fair_share_lifts_yield(){
  [ -n "$YIELD_WORKFLOW" ] && [ -n "$YIELD_REPO" ] && [ "$YIELD_REPO" != "$REPO" ] \
    && tartci_fair_share_starved
}

yield_demand(){
  if fair_share_lifts_yield; then
    printf '%s\n' 0
    return 0
  fi
  priority_demand
}

# Logs `fair_share_yield_lifted` once per starved stretch. Must run in the
# supervisor's own shell (yield_demand runs in a command substitution).
FAIR_SHARE_YIELD_LIFTED_SINCE=0
fair_share_note_yield_lifted(){
  fair_share_lifts_yield || return 0
  [ "$FAIR_SHARE_YIELD_LIFTED_SINCE" != "$TARTCI_FAIR_DEMAND_SINCE" ] || return 0
  FAIR_SHARE_YIELD_LIFTED_SINCE="$TARTCI_FAIR_DEMAND_SINCE"
  event fair_share_yield_lifted \
    "yield_repo=$YIELD_REPO workflow=$YIELD_WORKFLOW demand_since=$TARTCI_FAIR_DEMAND_SINCE"
}

# yield_bound_reached <selected_labels> — how many of THIS lane's own queued
# jobs, in the class the loop selected, have been queued for at least
# YIELD_MAX_WAIT seconds. Non-zero lifts the priority yield for this poll.
#
# Prints 0 (and never scans) when the bound is off, so an unbounded lane is
# unchanged. FAILS CLOSED: a scan error prints 0, so the lane keeps yielding
# rather than preempting the priority lane blind -- the same direction as
# priority_demand. Age comes from queue_scan's --min-age-seconds, which reads
# each job's created_at. The scan uses its OWN state file: queue_scan records a
# run with no qualifying job in a short negative cache, and sharing the plain
# queued-work state would let a "not old enough yet" verdict hide that run from
# the next ordinary poll.
yield_bound_reached(){
  local selected_labels="$1" min_age count tier_labels workflow scan_args=()
  [ "$YIELD_MAX_WAIT" -gt 0 ] || { printf '%s\n' 0; return 0; }
  [ "$ASSIGNMENT_MODE" != event-class-v2 ] || { printf '%s\n' 0; return 0; }
  min_age="$YIELD_MAX_WAIT"
  [ "$MIN_QUEUED_AGE" -le "$min_age" ] || min_age="$MIN_QUEUED_AGE"
  if [ -n "$WORKFLOW_TIERS" ]; then
    tier_labels="${selected_labels#"$LABELS",}"
    [ -n "$tier_labels" ] && [ "$tier_labels" != "$selected_labels" ] \
      || { printf '%s\n' 0; return 0; }
    while IFS= read -r workflow; do
      [ -n "$workflow" ] && scan_args+=(--workflow "$workflow")
    done < <(tier_workflow_args "$tier_labels")
    [ "${#scan_args[@]}" -gt 0 ] || { printf '%s\n' 0; return 0; }
  else
    scan_args=(${WORKFLOW_ARGS[@]+"${WORKFLOW_ARGS[@]}"})
  fi
  if ! count="$(run_scan_capture python3 "$TARTCI_ROOT/scripts/queue_scan.py" \
      --repo "$REPO" \
      ${scan_args[@]+"${scan_args[@]}"} \
      --labels "$selected_labels" \
      --provider tart-macos-yield-bound \
      --lane-id "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}-yield-bound" \
      --state-file "$STATE_DIR/yield-bound-scan.json" \
      --shared-cache-file "${TARTCI_SHARED_QUEUE_CACHE:-$HOME/.tartci/state/queue-discovery.json}" \
      --max-age-seconds 0 \
      --min-age-seconds "$min_age" \
      --match-labels 1)"; then
    printf '%s\n' 0; return 0
  fi
  printf '%s' "$count" | grep -qxE '[0-9]+' || { printf '%s\n' 0; return 0; }
  printf '%s\n' "$count"
}

# A registration GitHub will not delete because it is busy (the VM idled out at
# the instant GitHub assigned it a job) never stops being busy. Retrying it
# forever wedges the lane, so failed deletes of the SAME id are counted in
# STATE_DIR; at TARTCI_STUCK_REGISTRATION_MAX_DELETES the id is declared stuck,
# reported once with the orphaned run and job, and retried only every
# TARTCI_STUCK_REGISTRATION_RETRY_SECS. Callers read STUCK_REGISTRATION_NAME to
# boot under a different name.
STUCK_REGISTRATION_NAME=""
stuck_registration_file(){ printf '%s/stuck-registration-%s' "$STATE_DIR" "$1"; }

# Best effort and bounded: find the unfinished job assigned to runner $1.
stuck_registration_job(){
  local name="$1" rid out
  for rid in $("$GH_CLI" api "repos/$REPO/actions/runs?status=in_progress&per_page=20" \
        --jq '.workflow_runs[].id' 2>/dev/null | head -n 20); do
    out="$("$GH_CLI" api "repos/$REPO/actions/runs/$rid/jobs?filter=latest" \
      --jq ".jobs[] | select(.runner_name==\"$name\" and .status!=\"completed\") | \"run_id=$rid job_id=\\(.id)\"" \
      2>/dev/null | head -n1 || true)"
    [ -z "$out" ] || { printf '%s' "$out"; return 0; }
  done
  printf '%s' "run_id=unknown job_id=unknown"
}

reclaim_runner_name(){
  local name="$1" runner_api_root="${2:-$RUNNER_API_ROOT}" max_attempts="${3:-18}" id attempt
  local max_busy="${TARTCI_STUCK_REGISTRATION_MAX_DELETES:-3}"
  local retry_secs="${TARTCI_STUCK_REGISTRATION_RETRY_SECS:-600}"
  local sf count=0 last=0 now first jobinfo del_out
  # Env knobs must be positive integers; anything else falls back to the default
  # (a bad value must not abort the set -e supervisor in arithmetic). The delete
  # threshold is also capped at max_attempts so it is always reachable.
  case "$max_attempts" in ''|*[!0-9]*|0) max_attempts=18;; esac
  case "$max_busy" in ''|*[!0-9]*|0) max_busy=3;; esac
  case "$retry_secs" in ''|*[!0-9]*) retry_secs=600;; esac
  [ "$max_busy" -le "$max_attempts" ] || max_busy="$max_attempts"
  for attempt in $(seq 1 "$max_attempts"); do
    id="$("$GH_CLI" api "$runner_api_root" --paginate \
          --jq ".runners[] | select(.name==\"$name\") | .id" 2>/dev/null | head -n1 || true)"
    [ -n "$id" ] || break
    sf="$(stuck_registration_file "$id")"
    count=0; last=0; first=0
    [ ! -f "$sf" ] || read -r count first last <"$sf" 2>/dev/null || true
    case "$count$first$last" in *[!0-9]*) count=0; first=0; last=0;; esac
    now="$(date +%s)"
    if [ "$count" -ge "$max_busy" ]; then
      STUCK_REGISTRATION_NAME="$name"
      if [ $((now - last)) -lt "$retry_secs" ]; then
        note "runner registration '$name' (id=$id) is stuck busy; not retrying for $((retry_secs - (now - last)))s"
        break
      fi
      note "retrying stuck runner registration '$name' (id=$id)"
      if "$GH_CLI" api -X DELETE "$runner_api_root/$id" >/dev/null 2>&1; then
        rm -f "$sf"; STUCK_REGISTRATION_NAME=""; id=""
      else
        printf '%s %s %s\n' "$count" "$first" "$now" >"$sf" 2>/dev/null || true
      fi
      break
    fi
    note "reclaiming static name '$name': deleting stale runner registration (id=$id attempt=$attempt)"
    if del_out="$("$GH_CLI" api -X DELETE "$runner_api_root/$id" 2>&1)"; then
      rm -f "$sf"; id=""; break
    fi
    # Only "the runner is busy running a job" marks a registration stuck. A
    # network, 5xx or rate-limit failure is transient: retry, never count.
    if ! printf '%s' "$del_out" | grep -qi 'busy'; then
      sleep 10
      continue
    fi
    count=$((count + 1))
    [ "$first" -gt 0 ] || first="$now"
    printf '%s %s %s\n' "$count" "$first" "$now" >"$sf" 2>/dev/null || true
    if [ "$count" -ge "$max_busy" ]; then
      STUCK_REGISTRATION_NAME="$name"
      jobinfo="$(stuck_registration_job "$name")"
      note "FINDING stuck_runner_registration: '$name' id=$id cannot be deleted after $count tries ($jobinfo); the job is orphaned and needs a force-cancel. Booting a new runner under a fresh name."
      event stuck_registration "name=$name id=$id tries=$count $jobinfo" \
        "name=$name" "registration_id=$id" "tries=$count"
      break
    fi
    sleep 10
  done
  # A registration we found but could not delete becomes a ghost: it stays
  # offline while still advertising this lane's labels. It is not worth failing
  # the boot over, but it must not vanish silently -- a ghost with no
  # provenance is what makes "is this label served?" unanswerable later.
  [ -z "$id" ] || note "runner registration '$name' (id=$id) could not be deleted; it will linger as a ghost"
  tart delete "$name" >/dev/null 2>&1 || true
}

# A per-boot registration name is never reused, so any OFFLINE registration
# carrying this lane's exact per-boot shape, other than the one this boot just
# claimed, belongs to a finished boot. Ghosts are tolerated by design -- a
# never-reused name cannot collide, which is what keeps a SIGKILLed VM from
# wedging the whole gate -- but an offline registration still advertises its
# labels, so a label served only by ghosts reads as served. Reap this lane's
# own residue; the exact-shape match means another lane is never touched.
sweep_lane_ghost_runners(){
  local runner_api_root="$1" keep="$2" id name
  "$GH_CLI" api "$runner_api_root" --paginate \
    --jq ".runners[] | select(.status == \"offline\") | select(.name | test(\"^${RUNNER_NAME}-[0-9]+-[0-9]+(-[0-9]+)?$\")) | \"\\(.id)\\t\\(.name)\"" 2>/dev/null \
  | while IFS="$(printf '\t')" read -r id name; do
      [ -n "$id" ] && [ -n "$name" ] || continue
      [ "$name" = "$keep" ] && continue
      if "$GH_CLI" api -X DELETE "$runner_api_root/$id" >/dev/null 2>&1; then
        note "swept ghost runner registration '$name' (id=$id)"
      else
        note "ghost runner registration '$name' (id=$id) could not be swept"
      fi
    done
}

stop_current_aqua_runner(){
  if [ -n "$CURRENT_IP" ] && [ -n "$CURRENT_AQUA_LABEL" ]; then
    bounded_teardown_command aqua-stop \
      ssh -n ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$CURRENT_IP" \
      "\$HOME/.tartci/bin/guest-aqua-runner.sh stop '$CURRENT_AQUA_LABEL'" \
      >/dev/null 2>&1 || true
  fi
}

bounded_teardown_command(){
  local operation="$1"; shift
  python3 "$TARTCI_ROOT/scripts/bounded_command.py" \
    --timeout "$TEARDOWN_STEP_TIMEOUT" --operation "$operation" -- "$@"
}

terminate_current_guardian(){
  local pid="${CURRENT_RPID:-}"
  [ -n "$pid" ] || return 0
  case "$pid" in *[!0-9]*) return 1 ;; esac
  if kill -0 "$pid" 2>/dev/null; then
    kill -9 "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  fi
  ! kill -0 "$pid" 2>/dev/null
}

discard_current_vm(){
  [ -n "$CURRENT_VM" ] || return 0
  if [ "${SIGNAL_LIVE_ASSIGNMENT:-0}" = 1 ]; then
    # Nonterminal on purpose: the caller keeps owning the lease and the
    # reservation, because the VM really is still consuming that capacity. The
    # janitor reaps the VM once it is genuinely residue; a deleted guest under a
    # live job is not recoverable at all.
    note "refusing teardown of $CURRENT_VM — run ${CURRENT_RUN_ID:-} was still in flight when the supervisor was signalled"
    event teardown_refused "vm=$CURRENT_VM reason=live_assignment run_id=${CURRENT_RUN_ID:-} job_id=${CURRENT_JOB_ID:-}"
    return 1
  fi
  CURRENT_TEARDOWN_PENDING=""
  note "stopping — tearing down in-flight VM $CURRENT_VM"
  stop_current_aqua_runner
  if ! terminate_current_guardian; then
    note "teardown incomplete — exact tart guardian $CURRENT_RPID remains live; preserving capacity ownership"
    event teardown_incomplete "vm=$CURRENT_VM reason=guardian_live pid=$CURRENT_RPID"
    return 1
  fi
  # The guest no longer runs: a layer it never settled is deleted, unpromoted.
  tartci_ccache_layer_abandon "$CURRENT_VM"
  CURRENT_RPID=""
  bounded_teardown_command tart-stop tart stop "$CURRENT_VM" >/dev/null 2>&1 || true
  if ! tartci_tart_delete "$CURRENT_VM" \
    && ! tart_vm_proved_absent "$CURRENT_VM"; then
    note "teardown incomplete — guardian is terminal but VM deletion was not proved"
    event teardown_incomplete "vm=$CURRENT_VM reason=delete_unproved"
    event delete_unproved "vm=$CURRENT_VM site=teardown $TARTCI_DELETE_EVIDENCE"
    # The guardian is terminal, so the guest is not running; only its disk
    # remains unproved. The loop may keep that VM as pending-delete instead of
    # restarting the supervisor (see reconcile_pending_delete).
    CURRENT_TEARDOWN_PENDING=delete
    return 1
  fi
  CURRENT_VM=""
  CURRENT_IP=""
  CURRENT_AQUA_LABEL=""
}

# One bounded `tart delete`. Its output used to go to /dev/null, so an
# unproved delete could not say whether the bound fired or tart refused. On
# failure TARTCI_DELETE_EVIDENCE holds rc, elapsed_ms, bounded, load1 and the
# last stderr lines (scripts/delete_evidence.py) for the delete_unproved event.
TARTCI_DELETE_EVIDENCE=""
# A foreground child would defer the INT/TERM trap until it returns, and the
# pending-delete retry can run for a minute: past launchd's ExitTimeOut, so a
# pool-off, self-update or reload would SIGKILL the supervisor before cleanup.
# Long teardown children run in the background and are waited on instead; the
# trap interrupts `wait` at once and handle_supervisor_signal terminates the
# child (bounded_command.py kills its process group on SIGTERM).
TARTCI_FOREGROUND_CHILD=""
tartci_wait_foreground_child(){
  local rc=0
  TARTCI_FOREGROUND_CHILD="$1"
  wait "$1" || rc=$?
  TARTCI_FOREGROUND_CHILD=""
  return "$rc"
}
tartci_stop_foreground_child(){
  local pid="${TARTCI_FOREGROUND_CHILD:-}"
  [ -n "$pid" ] || return 0
  TARTCI_FOREGROUND_CHILD=""
  kill -TERM "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
}
tartci_tart_delete(){
  local vm="$1" bound="${2:-$TEARDOWN_STEP_TIMEOUT}" status err rc=0
  TARTCI_DELETE_EVIDENCE=""
  status="$(mktemp "${TMPDIR:-/tmp}/tartci-delete-status.XXXXXX")" || return 1
  err="$(mktemp "${TMPDIR:-/tmp}/tartci-delete-stderr.XXXXXX")" || { rm -f "$status"; return 1; }
  python3 "$TARTCI_ROOT/scripts/bounded_command.py" \
    --timeout "$bound" --operation tart-delete --status-file "$status" -- \
    tart delete "$vm" >/dev/null 2>"$err" &
  tartci_wait_foreground_child $! || rc=$?
  if [ "$rc" -ne 0 ]; then
    TARTCI_DELETE_EVIDENCE="$(python3 "$TARTCI_ROOT/scripts/delete_evidence.py" \
      --status "$status" --stderr "$err" 2>/dev/null)" || TARTCI_DELETE_EVIDENCE="evidence=unavailable"
  fi
  rm -f "$status" "$err"
  return "$rc"
}

# A timed-out `tart delete` is killed with its process group, so it is no
# longer mutating anything; a readable local inventory that no longer lists the
# VM is then proof it is gone. When the listing itself cannot be read (it times
# out on a loaded host as readily as the delete does), a missing VM directory
# under a readable store is proof too. An optional second argument re-checks
# that many times with doubling backoff. TARTCI_ABSENCE_VERDICT keeps the last
# verdict (absent, present or unreadable) for events and the self-check.
TARTCI_ABSENCE_VERDICT=""
tart_vm_proved_absent(){
  local attempts="${2:-1}" rc=0 out dir_args=()
  # The directory proof reads the store unbounded, so only a store that the
  # storage-health probe last found healthy may answer for a hung listing.
  [ "${STORAGE_HEALTH_STATE:-unknown}" != ok ] || dir_args=(--tart-home "$TART_HOME")
  out="$(mktemp "${TMPDIR:-/tmp}/tartci-absence.XXXXXX")" || { TARTCI_ABSENCE_VERDICT=unreadable; return 75; }
  python3 "$TARTCI_ROOT/scripts/tart_inventory.py" \
    --timeout-seconds "$TEARDOWN_STEP_TIMEOUT" ${dir_args[@]+"${dir_args[@]}"} \
    --attempts "$attempts" --backoff-seconds "${DELETE_PROOF_BACKOFF_SECS:-2}" \
    --vm-absent "$1" >"$out" 2>/dev/null &
  tartci_wait_foreground_child $! || rc=$?
  TARTCI_ABSENCE_VERDICT="$(cat "$out" 2>/dev/null)"
  rm -f "$out"
  case "$TARTCI_ABSENCE_VERDICT" in absent|present|unreadable) ;; *) TARTCI_ABSENCE_VERDICT=unreadable ;; esac
  return "$rc"
}

# A parked warm VM still owns its slot after a refused hand-off.
tartci_release_unused_macos_slot(){
  [ -z "${CURRENT_VM:-}" ] && [ -n "${CURRENT_RESV:-}" ] || return 0
  if [ -z "${WARM_VM:-}" ] || [ "$CURRENT_RESV" != "${WARM_RESV:-}" ]; then
    rm -f "$CURRENT_RESV" 2>/dev/null || true
  fi
  CURRENT_RESV=""
}

# Release the capacity a pending-delete VM held and forget the VM.
tartci_release_pending_delete(){
  CURRENT_VM=""
  CURRENT_IP=""
  CURRENT_AQUA_LABEL=""
  CURRENT_TEARDOWN_PENDING=""
  PENDING_DELETE_ATTEMPTS=0
  PENDING_DELETE_SINCE=""
  PENDING_DELETE_LAST_SEEN=""
  tartci_release_vm_lease
  [ -n "${CURRENT_RESV:-}" ] && rm -f "$CURRENT_RESV" 2>/dev/null || true
  CURRENT_RESV=""
}

# One line per incident in a host-wide file that any monitor can tail, in
# addition to the lane's own events.jsonl.
tartci_record_incident(){
  local kind="$1" detail file
  # JSON-safe: a double quote or backslash in the detail becomes a single quote.
  detail="$(printf '%s' "$2" | tr '"\\' "''")"
  file="${TARTCI_INCIDENTS_FILE:-$HOME/.tartci/state/incidents.jsonl}"
  mkdir -p "$(dirname "$file")" 2>/dev/null || true
  printf '{"ts":"%s","incident":"%s","host":"%s","runner":"%s","detail":"%s"}\n' \
    "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$kind" "$(hostname -s 2>/dev/null || echo unknown)" \
    "${RUNNER_NAME:-}" "$detail" >>"$file" 2>/dev/null || true
}

# Held-slot self-check. A pending-delete VM keeps this lane's slot until its
# deletion is proved. If no observation has found the VM for
# HELD_SLOT_SELF_CHECK_SECS (not listed by tart, no directory in the store),
# and this lane has queued work it cannot place, the hold is costing real jobs
# for a VM nothing can see: release it and record one held_slot_released
# incident. A VM that is still listed, or whose directory still exists, resets
# the clock, so a real VM never loses its slot here.
tartci_held_slot_self_check(){
  local now held q
  [ -n "$CURRENT_VM" ] && [ "$CURRENT_TEARDOWN_PENDING" = delete ] || return 1
  # An unreadable observation is not an absent VM: only a store the health
  # probe last found readable lets "nothing has seen it" mean anything.
  [ "${STORAGE_HEALTH_STATE:-unknown}" = ok ] || return 1
  now="$(date +%s)"
  held=$(( now - ${PENDING_DELETE_LAST_SEEN:-${PENDING_DELETE_SINCE:-$now}} ))
  [ "$held" -ge "$HELD_SLOT_SELF_CHECK_SECS" ] || return 1
  q="$(queued_work 2>/dev/null)"
  case "$q" in ''|*[!0-9]*) return 1 ;; esac
  [ "$q" -gt 0 ] || return 1
  note "held slot for $CURRENT_VM: no VM seen for ${held}s with $q queued — releasing it"
  event held_slot_released "vm=$CURRENT_VM held_s=$held queued=$q verdict=$TARTCI_ABSENCE_VERDICT" \
    held_s="$held" queued="$q"
  tartci_record_incident held_slot_released \
    "vm=$CURRENT_VM held_s=$held queued=$q verdict=$TARTCI_ABSENCE_VERDICT"
  tartci_release_pending_delete
  return 0
}

# Pending-delete: a teardown whose guardian is terminal but whose deletion was
# not proved. The lane keeps CURRENT_VM, its VM lease and its macOS-slot
# reservation, so host capacity (tartci_active_reservations and the lease
# store) keeps counting the VM as occupied until deletion is proved. The loop
# retries the delete on its next pass instead of paying a full supervisor
# restart. Only when the bound is exhausted does it fall back to the
# fail-closed restart, which is where the launchd process-group cleanup and the
# janitor take over exactly as before.
reconcile_pending_delete(){
  [ -n "$CURRENT_VM" ] && [ "$CURRENT_TEARDOWN_PENDING" = delete ] || return 2
  PENDING_DELETE_ATTEMPTS=$((PENDING_DELETE_ATTEMPTS + 1))
  [ -n "$PENDING_DELETE_SINCE" ] || PENDING_DELETE_SINCE="$(date +%s)"
  TARTCI_ABSENCE_VERDICT=""
  # The retry can outlast the heartbeat-staleness bound readers apply, so a
  # keepalive refreshes the teardown-pending phase while it runs.
  local proved=0
  if declare -F heartbeat >/dev/null && declare -F tartci_heartbeat_keepalive_start >/dev/null; then
    heartbeat teardown-pending
    tartci_heartbeat_keepalive_start
  fi
  if tartci_tart_delete "$CURRENT_VM" "$PENDING_DELETE_TIMEOUT" \
    || tart_vm_proved_absent "$CURRENT_VM" "$DELETE_PROOF_ATTEMPTS"; then
    proved=1
  fi
  ! declare -F tartci_heartbeat_keepalive_stop >/dev/null || tartci_heartbeat_keepalive_stop
  if [ "$proved" = 1 ]; then
    note "pending-delete VM $CURRENT_VM proved gone (attempt $PENDING_DELETE_ATTEMPTS) — releasing its capacity"
    event teardown_reconciled "vm=$CURRENT_VM attempts=$PENDING_DELETE_ATTEMPTS"
    tartci_release_pending_delete
    return 0
  fi
  # Only an observation of the VM keeps the self-check clock from running.
  [ "$TARTCI_ABSENCE_VERDICT" != present ] || PENDING_DELETE_LAST_SEEN="$(date +%s)"
  event delete_unproved "vm=$CURRENT_VM site=pending_delete attempt=$PENDING_DELETE_ATTEMPTS absence=$TARTCI_ABSENCE_VERDICT $TARTCI_DELETE_EVIDENCE"
  tartci_held_slot_self_check && return 0
  if [ "$PENDING_DELETE_ATTEMPTS" -ge "$PENDING_DELETE_MAX_ATTEMPTS" ]; then
    note "pending-delete VM $CURRENT_VM still unproved after $PENDING_DELETE_ATTEMPTS attempts — falling back to a fail-closed restart"
    event delete_unproved_incident "vm=$CURRENT_VM attempts=$PENDING_DELETE_ATTEMPTS absence=$TARTCI_ABSENCE_VERDICT"
    tartci_record_incident delete_unproved \
      "vm=$CURRENT_VM attempts=$PENDING_DELETE_ATTEMPTS absence=$TARTCI_ABSENCE_VERDICT"
    return 2
  fi
  note "pending-delete VM $CURRENT_VM still unproved (attempt $PENDING_DELETE_ATTEMPTS/$PENDING_DELETE_MAX_ATTEMPTS); capacity stays held"
  return 1
}

cleanup(){
  tartci_heartbeat_keepalive_stop
  tartci_interval_guard_stop
  tartci_pool_lock_release
  tartci_boundary_proof_abandon
  tartci_job_claim_release
  tartci_vm_lease_waiter_withdraw
  [ "$CLEANED_UP" = 1 ] && return 0
  [ -z "$CURRENT_SCAN_PID" ] || kill "$CURRENT_SCAN_PID" 2>/dev/null || true
  [ -z "$CURRENT_SCAN_TMP" ] || rm -f "$CURRENT_SCAN_TMP" 2>/dev/null || true
  CURRENT_SCAN_PID=""
  CURRENT_SCAN_TMP=""
  local teardown_terminal=1
  # A parked warm VM is never serving anything: always discard it on exit.
  if [ -n "${WARM_VM:-}" ] && [ -z "$CURRENT_VM" ]; then
    tartci_warm_discard supervisor_exit || teardown_terminal=0
  fi
  discard_current_vm || teardown_terminal=0
  if [ "$teardown_terminal" = 1 ]; then
    tartci_release_vm_lease
    [ -n "${CURRENT_RESV:-}" ] && rm -f "$CURRENT_RESV" 2>/dev/null || true
    CURRENT_RESV=""
  fi
  if [ -n "$CURRENT_REGISTERED_RUNNER" ]; then
    reclaim_runner_name "$CURRENT_REGISTERED_RUNNER" "$CURRENT_RUNNER_API_ROOT" 1 2>/dev/null || true
    CURRENT_REGISTERED_RUNNER=""
  fi
  # The lane's runner name belongs to whichever supervisor holds the lane; one
  # that has stepped aside must not deregister its replacement's runner.
  if ! tartci_lane_superseded; then
    reclaim_runner_name "$RUNNER_NAME" "$CURRENT_RUNNER_API_ROOT" 1 2>/dev/null || true
  fi
  CLEANED_UP=1
  heartbeat stopped
}

handle_supervisor_signal(){
  tartci_stop_foreground_child
  if [ -n "$CURRENT_RUN_ID" ] || [ -n "$CURRENT_SCAN_PID" ] || [ "${assigned:-0}" = 1 ]; then
    CURRENT_ASSIGNMENT_QUARANTINE="signal_teardown_unknown"
    CURRENT_JOB_CAPTURE_STATUS="terminal_unknown"
    CURRENT_JOB_RECEIPT='{"kind":"terminal_unknown","detail":"supervisor_signal"}'
  fi
  # A captured run id is the one signal that positively identifies work we would
  # be destroying. Scan/assignment state alone can outlive a finished job, so it
  # quarantines the observation above without also blocking reclamation.
  [ -z "$CURRENT_RUN_ID" ] || SIGNAL_LIVE_ASSIGNMENT=1
  event supervisor_signal "INT/TERM quarantine=$CURRENT_ASSIGNMENT_QUARANTINE"
  cleanup
  trap - EXIT
  exit 143
}

# The actions runner announces its own job boundaries in its log. The closing
# line is direct local proof that the job reached a terminal state, and it
# costs no API call and no share of the host observation lock.
runner_log_completion_result(){
  local log="${1:-}" line
  [ -n "$log" ] && [ -r "$log" ] || return 1
  line="$(grep -E ': Job .+ completed with result: .+' "$log" 2>/dev/null | tail -1)"
  [ -n "$line" ] || return 1
  printf '%s' "${line##*completed with result: }"
}

record_terminal_job_receipt(){
  local runner_rc="$1" runner_log="${2:-}" local_result
  if [ "$CURRENT_JOB_CAPTURE_STATUS" = terminal ]; then
    CURRENT_ASSIGNMENT_QUARANTINE="none"
    event job_terminal_receipt "runner_rc=$runner_rc observation=terminal evidence=github_api rerun_eligible=false receipt=$CURRENT_JOB_RECEIPT"
    return 0
  fi
  if [ "$CURRENT_JOB_CAPTURE_STATUS" = active ] || [ "$CURRENT_JOB_CAPTURE_STATUS" = terminal_pending_run ]; then
    # A completed observation that still saw the workflow running is positive
    # evidence of live work, so it outranks any local terminal proof and keeps
    # the assignment quarantined.
    CURRENT_ASSIGNMENT_QUARANTINE="listener_exited_workflow_active"
    event job_lifecycle_quarantine "runner_rc=$runner_rc observation=$CURRENT_JOB_CAPTURE_STATUS evidence=github_api quarantine=$CURRENT_ASSIGNMENT_QUARANTINE rerun_eligible=false receipt=$CURRENT_JOB_RECEIPT"
    return 0
  fi
  # The observation never resolved. A measurement that failed is not evidence
  # of a stall, so a clean listener exit plus the runner's own completion line
  # settles terminality instead.
  local_result="$(runner_log_completion_result "$runner_log")" || local_result=""
  if [ "$runner_rc" = 0 ] && [ -n "$local_result" ]; then
    CURRENT_ASSIGNMENT_QUARANTINE="none"
    event job_terminal_receipt "runner_rc=$runner_rc observation=$CURRENT_JOB_CAPTURE_STATUS evidence=runner_local result=$local_result rerun_eligible=false receipt=$CURRENT_JOB_RECEIPT"
    return 0
  fi
  # Nothing proved terminality and nothing observed a stall. The event names
  # the failed measurement so a reader cannot mistake it for an observed one.
  CURRENT_ASSIGNMENT_QUARANTINE="listener_exit_terminal_unknown"
  event job_lifecycle_quarantine "runner_rc=$runner_rc observation=$CURRENT_JOB_CAPTURE_STATUS evidence=measurement_failed quarantine=$CURRENT_ASSIGNMENT_QUARANTINE rerun_eligible=false receipt=$CURRENT_JOB_RECEIPT"
}

finalize_listener_receipt(){
  local runner_rc="$1" listener_assigned="$2" runner_log="${3:-}"
  [ "$listener_assigned" = 1 ] || return 0
  if [ -n "$CURRENT_RUN_ID" ] && [ -n "$CURRENT_JOB_ID" ]; then
    capture_current_job revalidate || true
  fi
  record_terminal_job_receipt "$runner_rc" "$runner_log"
}

tartci_is_canonical_positive_decimal(){
  case "$1" in
    ''|0|0*|*[!0-9]*) return 1 ;;
    *) return 0 ;;
  esac
}

capture_current_job(){
  local mode="${1:-discover}" scan_mode result runner_registration rc previous_status
  local now started elapsed budget remaining attempt_timeout kind backoff scan_spent invalid_parameter
  local budget_parameter
  runner_registration="${CURRENT_REGISTERED_RUNNER:-$RUNNER_NAME}"
  scan_mode="$mode"
  case "$mode" in
    cancel_discover)
      scan_mode=discover
      budget="${TARTCI_CANCEL_DISCOVERY_BUDGET_SECS-30}"
      scan_spent="$CURRENT_CANCEL_DISCOVERY_SCAN_SPENT"
      budget_parameter="cancel_discovery_budget" ;;
    revalidate)
      budget="${TARTCI_CANCEL_REVALIDATION_BUDGET_SECS-30}"
      scan_spent="$CURRENT_CANCEL_REVALIDATION_SCAN_SPENT"
      budget_parameter="cancel_revalidation_budget" ;;
    terminal_revalidate)
      scan_mode=revalidate
      budget="${TARTCI_CANCEL_TERMINAL_OBSERVATION_BUDGET_SECS-30}"
      scan_spent="$CURRENT_CANCEL_TERMINAL_SCAN_SPENT"
      budget_parameter="cancel_terminal_observation_budget" ;;
    *)
      budget="${TARTCI_CAPTURE_CURRENT_JOB_LIFECYCLE_BUDGET_SECS-360}"
      scan_spent="$CURRENT_JOB_SCAN_SPENT"
      budget_parameter="lifecycle_budget" ;;
  esac
  # Discovery walks every in-progress run in the repository one call at a time,
  # so its cost tracks repository concurrency rather than a constant. Sixty
  # concurrent runs measure 93 to 106 seconds, and an attempt that cannot
  # outlast the scan can only ever report a failed measurement. The lifecycle
  # budget stays the larger of the two because the clamp below lowers an
  # attempt to whatever the budget has left.
  attempt_timeout="${TARTCI_CAPTURE_CURRENT_JOB_ATTEMPT_TIMEOUT_SECS-120}"
  invalid_parameter=""
  tartci_is_canonical_positive_decimal "$budget" || invalid_parameter="$budget_parameter"
  if [ -z "$invalid_parameter" ]; then
    tartci_is_canonical_positive_decimal "$attempt_timeout" \
      || invalid_parameter="attempt_timeout"
  fi
  if [ -n "$invalid_parameter" ]; then
    CURRENT_JOB_CAPTURE_STATUS="invalid_budget"
    CURRENT_JOB_RECEIPT="{\"kind\":\"invalid_budget\",\"detail\":\"$invalid_parameter\"}"
    CURRENT_ASSIGNMENT_QUARANTINE="observation_invalid_budget"
    event job_observation_error "kind=invalid_budget mode=$mode parameter=$invalid_parameter"
    return 2
  fi
  now="$(date +%s)"
  remaining=$((budget - scan_spent))
  [ "$remaining" -gt 0 ] || {
    CURRENT_JOB_CAPTURE_STATUS="budget_exhausted"
    CURRENT_JOB_RECEIPT='{"kind":"budget_exhausted"}'
    return 2
  }
  [ "$mode" != discover ] || [ "$now" -ge "$CURRENT_JOB_SCAN_NEXT_AT" ] || return 1
  [ "$attempt_timeout" -le "$remaining" ] || attempt_timeout="$remaining"
  local args=(
    "$TARTCI_ROOT/scripts/current_job_scan.py"
    --repo "$REPO"
    --runner "$runner_registration"
    --gh-cli "$SCAN_GH_CLI"
    --max-pages "${TARTCI_CAPTURE_CURRENT_JOB_MAX_PAGES:-3}"
    --mode "$scan_mode"
    --gh-timeout "${TARTCI_CAPTURE_CURRENT_JOB_GH_TIMEOUT_SECS:-4}"
    --scan-timeout "$attempt_timeout"
    --result-cap "${TARTCI_CAPTURE_CURRENT_JOB_RESULT_CAP:-300}"
    --max-api-calls "${TARTCI_CAPTURE_CURRENT_JOB_MAX_API_CALLS:-310}"
  )
  if [ "$scan_mode" = revalidate ]; then
    [ -n "$CURRENT_RUN_ID" ] && [ -n "$CURRENT_JOB_ID" ] || return 1
    args+=(--run-id "$CURRENT_RUN_ID" --job-id "$CURRENT_JOB_ID")
  fi
  while IFS= read -r workflow; do
    [ -n "$workflow" ] && args+=(--workflow "$workflow")
  done <<<"$WORKFLOW_CONFIG"
  previous_status="$CURRENT_JOB_CAPTURE_STATUS"
  if ! CURRENT_SCAN_TMP="$(mktemp "$STATE_DIR/current-job-scan.XXXXXX")"; then
    CURRENT_JOB_CAPTURE_STATUS="setup_error"
    CURRENT_JOB_RECEIPT='{"kind":"setup_error","detail":"mktemp_failed"}'
    CURRENT_ASSIGNMENT_QUARANTINE="observation_setup_error"
    event job_observation_error "kind=setup_error stage=mktemp"
    return 2
  fi
  started="$(date +%s)"
  python3 ${args[@]+"${args[@]}"} >"$CURRENT_SCAN_TMP" 2>>"$EVENT_LOG" & CURRENT_SCAN_PID=$!
  while kill -0 "$CURRENT_SCAN_PID" 2>/dev/null; do
    heartbeat job-running
    sleep 1
  done
  wait "$CURRENT_SCAN_PID" || rc=$?
  rc="${rc:-0}"
  elapsed=$(( $(date +%s) - started ))
  [ "$elapsed" -gt 0 ] || elapsed=1
  case "$mode" in
    cancel_discover)
      CURRENT_CANCEL_DISCOVERY_SCAN_SPENT=$((CURRENT_CANCEL_DISCOVERY_SCAN_SPENT + elapsed)) ;;
    revalidate)
      CURRENT_CANCEL_REVALIDATION_SCAN_SPENT=$((CURRENT_CANCEL_REVALIDATION_SCAN_SPENT + elapsed)) ;;
    terminal_revalidate)
      CURRENT_CANCEL_TERMINAL_SCAN_SPENT=$((CURRENT_CANCEL_TERMINAL_SCAN_SPENT + elapsed)) ;;
    *)
      CURRENT_JOB_SCAN_SPENT=$((CURRENT_JOB_SCAN_SPENT + elapsed)) ;;
  esac
  result="$(tr -d '\n' <"$CURRENT_SCAN_TMP")"
  rm -f "$CURRENT_SCAN_TMP"
  CURRENT_SCAN_PID=""
  CURRENT_SCAN_TMP=""
  CURRENT_JOB_RECEIPT="$result"
  kind="$(printf '%s' "$result" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("kind", "invalid_receipt"))' 2>/dev/null || printf invalid_receipt)"
  CURRENT_JOB_CAPTURE_STATUS="$kind"
  case "$kind" in
    active)
      CURRENT_RUN_ID="$(printf '%s' "$result" | python3 -c 'import json,sys; print(json.load(sys.stdin)["run_id"])')"
      # Outlives cleanup's reset: the loop's post-serve refresh reads it.
      LAST_SERVED_RUN_ID="$CURRENT_RUN_ID"
      CURRENT_JOB_ID="$(printf '%s' "$result" | python3 -c 'import json,sys; print(json.load(sys.stdin)["job_id"])')"
      CURRENT_WORKFLOW_NAME="$(printf '%s' "$result" | python3 -c 'import json,sys; print(json.load(sys.stdin)["workflow_name"])')"
      CURRENT_JOB_SCAN_FAILURES=0
      return 0 ;;
    no_assignment|terminal|terminal_pending_run|assignment_changed) return 1 ;;
    unexpected_assignment|ambiguous_assignment)
      [ "$previous_status" = "$kind" ] || event job_assignment_violation "receipt=$result"
      return 2 ;;
    *)
      CURRENT_JOB_SCAN_FAILURES=$((CURRENT_JOB_SCAN_FAILURES + 1))
      backoff=$((1 << (CURRENT_JOB_SCAN_FAILURES - 1)))
      [ "$backoff" -le 30 ] || backoff=30
      CURRENT_JOB_SCAN_NEXT_AT=$(( $(date +%s) + backoff ))
      [ "$previous_status" = "$kind" ] || event job_observation_error "scanner_rc=$rc kind=$kind mode=$mode spent=$((scan_spent + elapsed))s budget=${budget}s"
      return 2 ;;
  esac
}

# What a stalled guest (stale heartbeat) or a job past JOB_TIMEOUT does, from
# TARTCI_STALE_ACTION (profile key stale_action):
#   cancel-run   (default) POST the workflow run's cancel, then stop the runner.
#                That cancels every job of the run on every host, fails a
#                merge_group entry and can cancel a release tag run.
#   stop-runner  stop only this host's runner: the caller kills the listener
#                and its rc 124 tears the VM down. Nothing is posted and the
#                assignment receipt is kept. GitHub fails the orphaned job once
#                its runner is gone; re-running it is the steward's call, never
#                tartci's (docs/runbook.md, "A runner stopped mid-job").
# Any value other than stop-runner keeps cancel-run.
tartci_stale_action(){
  case "${TARTCI_STALE_ACTION:-cancel-run}" in
    stop-runner) printf stop-runner ;;
    *) printf cancel-run ;;
  esac
}

handle_stalled_assignment(){
  local reason="$1" action receipt_event
  action="$(tartci_stale_action)"
  if [ "$action" = cancel-run ]; then
    cancel_current_run || true
    return 0
  fi
  receipt_event="$(printf '%s' "${CURRENT_JOB_RECEIPT:-}" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("event") or "unknown")' 2>/dev/null || printf unknown)"
  CURRENT_ASSIGNMENT_QUARANTINE="runner_stopped_$reason"
  event runner_stopped "reason=$reason repo=$REPO run_id=${CURRENT_RUN_ID:-} job_id=${CURRENT_JOB_ID:-} event_type=$receipt_event stale_action=$action run_cancel=none" \
    "reason=$reason" "repo=$REPO" "run_id=${CURRENT_RUN_ID:-}" "job_id=${CURRENT_JOB_ID:-}" \
    "event_type=$receipt_event" "stale_action=$action"
  return 0
}

cancel_current_run(){
  local receipt rc=0 deadline kind terminal_timeout run_conclusion
  terminal_timeout="${TARTCI_CANCEL_TERMINAL_TIMEOUT_SECS-30}"
  if ! tartci_is_canonical_positive_decimal "$terminal_timeout"; then
    CURRENT_JOB_CAPTURE_STATUS="invalid_budget"
    CURRENT_JOB_RECEIPT='{"kind":"invalid_budget","detail":"cancel_terminal_timeout"}'
    CURRENT_ASSIGNMENT_QUARANTINE="pre_cancel_invalid_budget"
    event run_cancel_suppressed "run_id=${CURRENT_RUN_ID:-} job_id=${CURRENT_JOB_ID:-} observation=invalid_budget scanner_rc=config rerun_eligible=false receipt=$CURRENT_JOB_RECEIPT"
    return 1
  fi
  if [ -z "$CURRENT_RUN_ID" ] || [ -z "$CURRENT_JOB_ID" ]; then
    if ! capture_current_job cancel_discover; then
      CURRENT_ASSIGNMENT_QUARANTINE="pre_cancel_discovery_${CURRENT_JOB_CAPTURE_STATUS}"
      event run_cancel_suppressed "run_id=${CURRENT_RUN_ID:-} job_id=${CURRENT_JOB_ID:-} observation=$CURRENT_JOB_CAPTURE_STATUS scanner_rc=discovery rerun_eligible=false receipt=$CURRENT_JOB_RECEIPT"
      return 1
    fi
  fi
  capture_current_job revalidate || rc=$?
  receipt="$CURRENT_JOB_RECEIPT"
  [ "$CURRENT_JOB_CAPTURE_STATUS" = active ] || {
    CURRENT_ASSIGNMENT_QUARANTINE="pre_cancel_${CURRENT_JOB_CAPTURE_STATUS}"
    event run_cancel_suppressed "run_id=${CURRENT_RUN_ID:-} job_id=${CURRENT_JOB_ID:-} observation=$CURRENT_JOB_CAPTURE_STATUS scanner_rc=$rc rerun_eligible=false receipt=$receipt"
    return 1
  }
  if ! "$GH_CLI" api -X POST "repos/$REPO/actions/runs/$CURRENT_RUN_ID/cancel" >/dev/null 2>&1; then
    event run_cancel_failed "run_id=$CURRENT_RUN_ID job_id=$CURRENT_JOB_ID rerun_eligible=false"
    CURRENT_ASSIGNMENT_QUARANTINE="cancel_post_failed"
    return 1
  fi
  event run_cancel_requested "run_id=$CURRENT_RUN_ID job_id=$CURRENT_JOB_ID rerun_eligible=pending-terminal"
  deadline=$(( $(date +%s) + terminal_timeout ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    rc=0
    capture_current_job terminal_revalidate || rc=$?
    receipt="$CURRENT_JOB_RECEIPT"
    kind="$CURRENT_JOB_CAPTURE_STATUS"
    if [ "$kind" = terminal ]; then
      CURRENT_ASSIGNMENT_QUARANTINE="none"
      run_conclusion="$(printf '%s' "$receipt" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("run_conclusion") or "")' 2>/dev/null || true)"
      if [ "$run_conclusion" = cancelled ]; then
        event run_cancel_terminal "run_id=$CURRENT_RUN_ID job_id=$CURRENT_JOB_ID rerun_eligible=true receipt=$receipt"
        return 0
      fi
      event run_terminal_without_cancel "run_id=$CURRENT_RUN_ID job_id=$CURRENT_JOB_ID conclusion=$run_conclusion rerun_eligible=false receipt=$receipt"
      return 1
    fi
    case "$kind" in
      active|terminal_pending_run) ;;
      assignment_changed)
        CURRENT_ASSIGNMENT_QUARANTINE="orphaned_assignment"
        event run_cancel_orphaned "run_id=$CURRENT_RUN_ID job_id=$CURRENT_JOB_ID rerun_eligible=false receipt=$receipt"
        return 1 ;;
      *)
        CURRENT_ASSIGNMENT_QUARANTINE="cancel_terminal_unknown"
        event run_cancel_unknown "run_id=$CURRENT_RUN_ID job_id=$CURRENT_JOB_ID observation=$kind scanner_rc=$rc rerun_eligible=false receipt=$receipt"
        return 1 ;;
    esac
    heartbeat cancel-pending-terminal
    sleep 2
  done
  CURRENT_ASSIGNMENT_QUARANTINE="cancel_terminal_timeout"
  CURRENT_JOB_CAPTURE_STATUS="terminal_unknown"
  CURRENT_JOB_RECEIPT='{"kind":"terminal_unknown","detail":"cancel_poll_timeout"}'
  event run_cancel_unknown "run_id=$CURRENT_RUN_ID job_id=$CURRENT_JOB_ID observation=terminal_unknown rerun_eligible=false receipt=$CURRENT_JOB_RECEIPT"
  return 1
}

ensure_runner_version(){
  local ip="$1" runner_cache_dir=""
  # The host artifact cache, when this VM mounted it, may hold the archive under
  # its digest. The guest re-hashes the copy and downloads when it is absent or wrong.
  [ "$CURRENT_ARTIFACT_CACHE" != 1 ] || runner_cache_dir="$GUEST_ARTIFACT_CACHE"
  ssh ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" \
    "bash -s -- '$RUNNER_VERSION' '$RUNNER_SHA256' '$GUEST_HTTP_PROXY' '$RUNNER_ARCHIVE_URL' '$runner_cache_dir'" <<'GUEST'
set -euo pipefail
desired="$1"
expected_sha256="$(printf '%s' "$2" | tr 'A-F' 'a-f')"
guest_http_proxy="$3"
archive_url="$4"
cache_dir="$5"
if [ -n "$guest_http_proxy" ]; then
  export HTTP_PROXY="$guest_http_proxy" HTTPS_PROXY="$guest_http_proxy"
  export http_proxy="$guest_http_proxy" https_proxy="$guest_http_proxy"
  export NO_PROXY="127.0.0.1,localhost,::1" no_proxy="127.0.0.1,localhost,::1"
fi
runner_dir="$HOME/actions-runner"
listener="$runner_dir/bin/Runner.Listener"
current=""
if [ -x "$listener" ]; then
  current="$($listener --version 2>/dev/null | head -n1 || true)"
fi

if [ "$current" != "$desired" ]; then
  update_dir="$(mktemp -d "$HOME/actions-runner.update.XXXXXX")"
  backup_dir="$HOME/actions-runner.tartci-backup"
  cleanup_update(){ rm -rf "$update_dir"; }
  trap cleanup_update EXIT
  have_archive=0
  cached="$cache_dir/sha256/$expected_sha256"
  if [ -n "$cache_dir" ] && [ -f "$cached" ] \
     && cp "$cached" "$update_dir/runner.tar.gz" 2>/dev/null \
     && [ "$(shasum -a 256 "$update_dir/runner.tar.gz" | awk '{print $1}')" = "$expected_sha256" ]; then
    have_archive=1
    printf 'TARTCI_DIAG actions-runner-archive=cache\n'
  else
    rm -f "$update_dir/runner.tar.gz"
  fi
  if [ "$have_archive" != 1 ]; then
    curl -fsSL --retry 3 --retry-all-errors --connect-timeout 15 --max-time 300 \
      "$archive_url" -o "$update_dir/runner.tar.gz"
    printf 'TARTCI_DIAG actions-runner-archive=download\n'
  fi
  actual_sha256="$(shasum -a 256 "$update_dir/runner.tar.gz" | awk '{print $1}')"
  [ "$actual_sha256" = "$expected_sha256" ] || {
    printf 'Actions Runner archive SHA-256 %s does not match expected %s\n' "$actual_sha256" "$expected_sha256" >&2
    exit 1
  }
  tar -xzf "$update_dir/runner.tar.gz" -C "$update_dir"
  rm "$update_dir/runner.tar.gz"
  installed="$($update_dir/bin/Runner.Listener --version 2>/dev/null | head -n1 || true)"
  [ "$installed" = "$desired" ] || {
    printf 'downloaded Actions Runner version %s, expected %s\n' "$installed" "$desired" >&2
    exit 1
  }

  rm -rf "$backup_dir"
  if [ -d "$runner_dir" ]; then
    mv "$runner_dir" "$backup_dir"
    for preserved in .env; do
      [ ! -f "$backup_dir/$preserved" ] || cp "$backup_dir/$preserved" "$update_dir/$preserved"
    done
  fi
  mv "$update_dir" "$runner_dir"
  update_dir=""
  rm -rf "$backup_dir"
  trap - EXIT
fi

actual="$($runner_dir/bin/Runner.Listener --version 2>/dev/null | head -n1 || true)"
[ "$actual" = "$desired" ] || {
  printf 'Actions Runner version %s does not match required %s\n' "$actual" "$desired" >&2
  exit 1
}
rm -f "$runner_dir/.runner" "$runner_dir/.credentials" \
  "$runner_dir/.credentials_rsaparams" "$runner_dir/.path" "$runner_dir/jit.cfg"
printf 'TARTCI_DIAG actions-runner-version=%s\n' "$actual"
GUEST
}

# The per-job ccache write layer (ccache-layer.lib.sh) brackets the listener:
# wired into the guest as the job starts, and when the job ends its verdict is
# decided and a green guest's entries are pulled over ssh (the VM is still up)
# and settled. Every hook is a no-op unless TARTCI_CCACHE_WRITE_ISOLATION=1.
run_runner_until_done(){
  local layer_rc=0
  # A VM booted without the shared store (a release tier, or a layers root
  # the boot could not use) has no layer.
  if [ "${CURRENT_SHARED_CACHE:-1}" = 1 ]; then
    tartci_ccache_layer_attach "$1" || return 1
  else
    tartci_ccache_layer_guest_fragments_clear
  fi
  run_runner_until_done_unlayered "$@" || layer_rc=$?
  tartci_ccache_layer_settle "$1" "$layer_rc" "$STATE_DIR/$1.actions-runner.log" "$2"
  return "$layer_rc"
}

# Delete this boot's JIT runner registration before an idle teardown, to close
# the race where GitHub assigns it a job just as the idle timeout fires (a job
# that then fails with 0 steps after ~10 min: 10 Vellum GPU jobs in 4.4 days).
# GitHub refuses to delete a runner that is running a job (HTTP 422), so:
#   deleted <name>   the runner is gone and can no longer be assigned: kill the VM
#   absent <name>    GitHub has no such runner: nothing can be assigned to it
#   busy <name>      422, the runner was assigned a job: keep the VM
#   error <detail>   any other failure: today's behaviour (kill), logged
# Uses the same App identity and repo as the JIT mint.
tartci_idle_delete_runner(){
  local name="$1" root="${CURRENT_RUNNER_API_ROOT:-}" err id out rc
  [ -n "$name" ] && [ -n "$root" ] || { echo "error no runner name or api root"; return 0; }
  err="$(mktemp "${TMPDIR:-/tmp}/tartci-idle-del.XXXXXX")" || { echo "error mktemp failed"; return 0; }
  id="$(SHIPYARD_GH_APP_REPO="$REPO" GH_REPO="$REPO" "$JIT_GH_CLI" api "$root" --paginate \
        --jq ".runners[] | select(.name==\"$name\") | .id" 2>"$err")" || {
    echo "error list failed: $(tr '\n' ' ' <"$err" | cut -c1-160)"; rm -f "$err"; return 0
  }
  id="$(printf '%s\n' "$id" | head -n1)"
  if [ -z "$id" ]; then rm -f "$err"; echo "absent $name"; return 0; fi
  out="$(SHIPYARD_GH_APP_REPO="$REPO" GH_REPO="$REPO" "$JIT_GH_CLI" api -X DELETE "$root/$id" 2>&1)"; rc=$?
  rm -f "$err"
  if [ "$rc" -eq 0 ]; then echo "deleted $name id=$id"
  elif printf '%s' "$out" | grep -qE 'HTTP 422|still running a job|is currently running'; then echo "busy $name id=$id"
  elif printf '%s' "$out" | grep -q 'HTTP 404'; then echo "absent $name id=$id"
  else echo "error delete failed: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-160)"
  fi
  return 0
}

# A listener ssh session can drop while the guest keeps working (m1: every
# host-to-guest session ended in `client_loop: send disconnect: Broken pipe`
# while GitHub step timings kept moving). Before acting on a stale beat, or
# a dead stream, look at the guest over a FRESH connection. Prints `alive` when
# the guest still runs the job's process (Runner.Worker once a job is assigned,
# Runner.Listener while idle), `dead` when it answers and it is gone, and
# `unreachable` when no connection could be made within the bounded retries.
tartci_guest_fresh_probe(){
  local ip="$1" assigned="$2" tries="${TARTCI_GUEST_PROBE_TRIES:-3}" wait_s="${TARTCI_GUEST_PROBE_RETRY_SECS:-5}" n=0 out proc
  case "$tries" in ''|*[!0-9]*|0) tries=3 ;; esac
  case "$wait_s" in ''|*[!0-9]*) wait_s=5 ;; esac
  proc="Runner.Listener"; [ "$assigned" != 1 ] || proc="Runner.Worker"
  while [ "$n" -lt "$tries" ]; do
    n=$((n + 1))
    if out="$(ssh -n ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" \
         "if pgrep -f '$proc' >/dev/null 2>&1; then echo TARTCI_PROBE alive; else echo TARTCI_PROBE dead; fi" 2>/dev/null)"; then
      case "$out" in
        *"TARTCI_PROBE alive"*) printf 'alive\n'; return 0 ;;
        *"TARTCI_PROBE dead"*) printf 'dead\n'; return 0 ;;
      esac
    fi
    [ "$n" -ge "$tries" ] || sleep "$wait_s"
  done
  printf 'unreachable\n'
}

# Reattach to the guest's runner log over a new ssh session, replacing the
# dropped one; the new pid is left in REATTACH_SSH_PID (a command substitution
# would make it a non-child the caller cannot wait on). The stream ends when the guest's launcher records its exit.
tartci_guest_reattach_stream(){
  local ip="$1" aqua_label="$2" runner_log="$3"
  # shellcheck disable=SC2016 # expands in the guest
  ssh ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" \
    "root=\"\$HOME/.tartci/aqua-runner/$aqua_label\"; tail -n +1 -F \"\$root/runner.log\" & t=\$!; n=0; rc=0; \
     while [ ! -s \"\$root/exit\" ] && kill -0 \$t 2>/dev/null; do \
       if ! launchctl print \"gui/\$(id -u)/$aqua_label\" >/dev/null 2>&1; then sleep 1; [ -s \"\$root/exit\" ] || rc=78; break; fi; \
       n=\$((n + 1)); if [ \$n -ge 10 ]; then n=0; printf 'TARTCI_GUEST_HEARTBEAT %s\\n' \"\$(date +%s)\" || true; fi; sleep 1; done; \
     kill \$t 2>/dev/null; [ \$rc -ne 0 ] || rc=\$(head -n1 \"\$root/exit\" 2>/dev/null); exit \"\${rc:-0}\"" \
    >>"$runner_log" 2>&1 &
  REATTACH_SSH_PID=$!
}

run_runner_until_done_unlayered(){
  local vm="$1" ip="$2" jit="$3" selected_tier="${4:-0}"
  local runner_log="$STATE_DIR/$vm.actions-runner.log"
  local aqua_label="com.tartci.aqua.$vm"
  local ssh_pid start assigned_at=0 now idle_elapsed job_elapsed assigned=0 warned=0 rc=0
  local retarget_next=0 probe probe_assigned reattaches=0 MAX_REATTACHES="${TARTCI_GUEST_MAX_REATTACHES:-20}"
  : >"$runner_log"
  # Claim the guest secret/service cleanup target before the first byte crosses
  # SSH, so a failed stream or pending signal cannot leave an unowned JIT file.
  CURRENT_AQUA_LABEL="$aqua_label"
  if ! printf '%s' "$jit" | ssh ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" \
    "umask 077; root=\"\$HOME/.tartci/aqua-runner/$aqua_label\"; mkdir -p \"\$root\"; cat >\"\$root/jit.cfg\""; then
    note "[$vm] failed to stream JIT config into the guest"
    stop_current_aqua_runner
    return 1
  fi
  jit=""
  # Without the shared mounts (a release tier) the links made below would
  # dangle; the guest replaces them with its own empty directories.
  local guest_cache_prep=""
  # shellcheck disable=SC2016 # $HOME expands in the guest
  [ "${CURRENT_SHARED_CACHE:-1}" = 1 ] \
    || guest_cache_prep='rm -f ~/Library/Caches/ccache "$HOME/Library/Caches/Pulp/configure-checks" && mkdir -p ~/Library/Caches/ccache "$HOME/Library/Caches/Pulp/configure-checks" && printf "TARTCI_DIAG shared-cache=off\n" && '
  # Writable share: link it. Read-only share (write isolation): seed a local
  # directory from it, so nothing the guest writes reaches the host.
  local guest_configure_checks_prep
  # shellcheck disable=SC2016 # $HOME expands in the guest
  if [ "${CURRENT_SHARED_CACHE:-1}" = 1 ] && [ "${CCACHE_LAYER_ENABLED:-0}" = 1 ]; then
    guest_configure_checks_prep='rm -rf "$HOME/Library/Caches/Pulp/configure-checks" && mkdir -p "$HOME/Library/Caches/Pulp/configure-checks" && { rsync -a "/Volumes/My Shared Files/configure-checks/" "$HOME/Library/Caches/Pulp/configure-checks/" || true; } &&'
  else
    # shellcheck disable=SC2016
    guest_configure_checks_prep='ln -sfn "/Volumes/My Shared Files/configure-checks" "$HOME/Library/Caches/Pulp/configure-checks" &&'
  fi
  # ccache reads its config from CCACHE_CONFIGPATH instead of the shared
  # cache directory any guest can write (see lane-cache-root.lib.sh).
  ssh ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" \
    "mkdir -p ~/.ccache-tmp && \
     mkdir -p \"\$HOME/Library/Caches/Pulp\" && ${guest_configure_checks_prep} \
     ln -sfn '/Volumes/My Shared Files/ccache' ~/Library/Caches/ccache && \
     ${CCACHE_LAYER_GUEST_PREP}export CCACHE_NODEPEND=true CCACHE_COMPILERCHECK=content CCACHE_MAXSIZE='$CCACHE_MAX_SIZE' && unset CCACHE_DEPEND && \
     ${guest_cache_prep}mkdir -p ~/.config/ccache && touch ~/.config/ccache/tartci.conf && \
     export CCACHE_CONFIGPATH=\"\$HOME/.config/ccache/tartci.conf\" && \
     mkdir -p \"\$HOME/Library/Caches/Pulp/fetchcontent-src\" && \
     fetchcontent_hydrated=false && \
     for attempt in 1 2 3; do if rsync -a '/Volumes/My Shared Files/fetchcontent/' \"\$HOME/Library/Caches/Pulp/fetchcontent-src/\"; then fetchcontent_hydrated=true; break; fi; [ \"\$attempt\" -eq 3 ] || sleep 1; done && \
     if [ \"\$fetchcontent_hydrated\" != true ]; then echo 'tartci: FetchContent seed changed during three hydration attempts' >&2; exit 1; fi && \
     cd ~/actions-runner && touch .env && \
     awk -F= '\$1 !~ /^(CCACHE_DEPEND|CCACHE_NODEPEND|CCACHE_COMPILERCHECK|CCACHE_CONFIGPATH|CCACHE_MAXSIZE|PULP_SHARED_FETCHCONTENT_SOURCE_DIR|FETCHCONTENT_BASE_DIR|PULP_CONFIGURE_CHECK_CACHE_DIR|HTTP_PROXY|HTTPS_PROXY|NO_PROXY|http_proxy|https_proxy|no_proxy|TARTCI_GUEST_CORES|TARTCI_GUEST_MEM_MB|TARTCI_PIP_WHEELHOUSE|TARTCI_ARTIFACT_CACHE)$/' .env > .env.tartci && \
     printf '%s\n' 'CCACHE_NODEPEND=true' 'CCACHE_COMPILERCHECK=content' 'CCACHE_MAXSIZE=$CCACHE_MAX_SIZE' >> .env.tartci && \
     printf 'CCACHE_CONFIGPATH=%s\n' \"\$HOME/.config/ccache/tartci.conf\" >> .env.tartci && \
     printf 'PULP_SHARED_FETCHCONTENT_SOURCE_DIR=%s\n' \"\$HOME/Library/Caches/Pulp/fetchcontent-src\" >> .env.tartci && \
     printf 'PULP_CONFIGURE_CHECK_CACHE_DIR=%s\n' \"\$HOME/Library/Caches/Pulp/configure-checks\" >> .env.tartci && \
     if [ -n '$GUEST_HTTP_PROXY' ]; then printf '%s\n' 'HTTP_PROXY=$GUEST_HTTP_PROXY' 'HTTPS_PROXY=$GUEST_HTTP_PROXY' 'http_proxy=$GUEST_HTTP_PROXY' 'https_proxy=$GUEST_HTTP_PROXY' 'NO_PROXY=127.0.0.1,localhost,::1' 'no_proxy=127.0.0.1,localhost,::1' >> .env.tartci; fi && \
     if [ -n '$CURRENT_GUEST_CORES' ]; then printf 'TARTCI_GUEST_CORES=%s\n' '$CURRENT_GUEST_CORES' >> .env.tartci; fi && \
     if [ -n '$CURRENT_GUEST_MEM_MB' ]; then printf 'TARTCI_GUEST_MEM_MB=%s\n' '$CURRENT_GUEST_MEM_MB' >> .env.tartci; fi && \
     if [ '$CURRENT_PIP_WHEELHOUSE' = 1 ]; then printf 'TARTCI_PIP_WHEELHOUSE=%s\n' '$GUEST_PIP_WHEELHOUSE' >> .env.tartci; fi && \
     if [ '$CURRENT_ARTIFACT_CACHE' = 1 ]; then printf 'TARTCI_ARTIFACT_CACHE=%s\n' '$GUEST_ARTIFACT_CACHE' >> .env.tartci; fi && \
     printf 'ACTIONS_RUNNER_HOOK_JOB_STARTED=%s/.tartci/bin/guest-signing-preflight.sh\n' \"\$HOME\" >> .env.tartci && \
     ${CCACHE_LAYER_GUEST_ENV}mv .env.tartci .env && \
     export PULP_SHARED_FETCHCONTENT_SOURCE_DIR=\"\$HOME/Library/Caches/Pulp/fetchcontent-src\" && \
     \$HOME/.tartci/bin/guest-aqua-runner.sh run '$aqua_label'" \
    >"$runner_log" 2>&1 & ssh_pid=$!
  if ! tartci_pool_lock_handoff_to_listener "$ssh_pid"; then
    note "[$vm] listener exited before pool transition handoff"
    kill "$ssh_pid" 2>/dev/null || true
    wait "$ssh_pid" 2>/dev/null || true
    return 1
  fi
  # From here a runner that exits without connecting is breaker evidence.
  ! declare -F tartci_runner_breaker_launched >/dev/null || tartci_runner_breaker_launched
  start="$(date +%s)"
  [ "$ASSIGNMENT_V2_IDLE_RETARGET_SECS" -le 0 ] \
    || retarget_next=$((start + ASSIGNMENT_V2_IDLE_RETARGET_SECS))
  local guest_beat_seen=0 guest_silent listening_at=0 idle_gate idle_busy=0
  local startup_cap startup_connected
  while :; do
  while kill -0 "$ssh_pid" 2>/dev/null; do
    now="$(date +%s)"
    idle_elapsed=$((now - start))
    if [ "$guest_beat_seen" = 0 ] && grep -q '^TARTCI_GUEST_HEARTBEAT ' "$runner_log" 2>/dev/null; then
      guest_beat_seen=1
    fi
    if [ "$guest_beat_seen" = 1 ] \
       && guest_silent="$(tartci_guest_silent_secs "$runner_log" "$now")" \
       && [ "$guest_silent" -ge "$GUEST_HEARTBEAT_STALE" ]; then
      # A silent log stream is not proof the guest stopped: the ssh session
      # can drop alone. Look over a fresh connection before acting.
      probe="$(tartci_guest_fresh_probe "$ip" "$assigned")"
      if [ "$probe" = alive ] && [ "$reattaches" -lt "$MAX_REATTACHES" ]; then
        reattaches=$((reattaches + 1))
        kill "$ssh_pid" 2>/dev/null || true
        wait "$ssh_pid" 2>/dev/null || true
        tartci_guest_reattach_stream "$ip" "$aqua_label" "$runner_log"
        ssh_pid="$REATTACH_SSH_PID"
        touch "$runner_log"
        event heartbeat_ssh_reconnected "silent=${guest_silent}s probe=alive reattach=$reattaches assigned=$assigned run_id=${CURRENT_RUN_ID:-} job_id=${CURRENT_JOB_ID:-}" \
          "silent_s=$guest_silent" "assigned=$assigned"
        continue
      fi
      event guest_heartbeat_stale "silent=${guest_silent}s stale_after=${GUEST_HEARTBEAT_STALE}s probe=$probe assigned=$assigned run_id=${CURRENT_RUN_ID:-} job_id=${CURRENT_JOB_ID:-}" \
        "silent_s=$guest_silent" "assigned=$assigned"
      [ "$assigned" = 0 ] || handle_stalled_assignment guest_heartbeat_stale
      kill "$ssh_pid" 2>/dev/null || true
      wait "$ssh_pid" 2>/dev/null || true
      sed '/^TARTCI_GUEST_HEARTBEAT /d; s/^/[actions-runner] /' "$runner_log" >&2 || true
      return 124
    fi
    ! declare -F tartci_runner_breaker_watch >/dev/null || tartci_runner_breaker_watch "$vm" "$runner_log"
    if [ "$listening_at" = 0 ] && grep -q 'Listening for Jobs' "$runner_log" 2>/dev/null; then
      listening_at="$now"
      tartci_lifecycle_mark listening "$now"
    fi
    if [ "$assigned" = 0 ] && grep -q 'Running job:' "$runner_log" 2>/dev/null; then
      assigned=1
      assigned_at="$now"
      # A job can be picked up inside one 5 s look: registration is no later.
      tartci_lifecycle_mark listening "$now"
      tartci_lifecycle_mark assigned "$now"
      for _ in $(seq 1 6); do
        capture_current_job && break
        sleep 2
      done
      CURRENT_SERVED=1
      event job_assigned "$(grep 'Running job:' "$runner_log" | tail -1)"
      # Slot priority's short-job-first: did this VM run the short job it was for?
      if declare -F tartci_slot_priority_short_outcome >/dev/null; then
        tartci_slot_priority_short_outcome "${CURRENT_RUN_ID:-}" "${CURRENT_JOB_ID:-}"
      fi
      # The queued job this claim stood for is gone from the queue now.
      tartci_job_claim_release
      heartbeat job-running
    fi
    startup_cap="${LISTENER_STARTUP_CAP:-180}"
    startup_connected=0
    if [ "$assigned" = 0 ] && [ "$listening_at" = 0 ] && [ "$idle_elapsed" -ge "$startup_cap" ] \
       && grep -q 'Connected to GitHub' "$runner_log" 2>/dev/null; then
      startup_connected=1
      startup_cap=$((startup_cap * 2))
    fi
    if [ "$assigned" = 0 ] && [ "$listening_at" = 0 ] \
       && [ "$idle_elapsed" -ge "$startup_cap" ]; then
      event listener_startup_timeout "elapsed=${idle_elapsed}s cap=${startup_cap}s never_listening=1 connected=${startup_connected} rerun_eligible=false"
      ! declare -F tartci_runner_breaker_startup_timeout >/dev/null || tartci_runner_breaker_startup_timeout
      kill "$ssh_pid" 2>/dev/null || true
      wait "$ssh_pid" 2>/dev/null || true
      sed '/^TARTCI_GUEST_HEARTBEAT /d; s/^/[actions-runner] /' "$runner_log" >&2 || true
      return 124
    fi
    if [ "$assigned" = 0 ] && [ "$listening_at" != 0 ] \
       && [ $((now - listening_at)) -ge "$IDLE_TIMEOUT" ]; then
      # A job can land between the check above and now: look once more, then
      # delete the registration, which GitHub refuses (422) while it is busy.
      if grep -q 'Running job:' "$runner_log" 2>/dev/null; then
        continue
      fi
      idle_gate="$(tartci_idle_delete_runner "${CURRENT_REGISTERED_RUNNER:-$vm}")"
      case "$idle_gate" in
        busy*)
          idle_busy=$((idle_busy + 1))
          event idle_timeout_overtaken "runner was assigned a job at the idle deadline; keeping the VM ($idle_gate) try=$idle_busy"
          if [ "$idle_busy" -le 24 ]; then
            sleep 2
            continue
          fi
          ;;
        deleted*|absent*) event idle_runner_deleted "$idle_gate" ;;
        *) event idle_delete_failed "$idle_gate; tearing down as before" ;;
      esac
      event idle_timeout "elapsed=$((now - listening_at))s since=listening listen_after=$((listening_at - start))s rerun_eligible=false"
      kill "$ssh_pid" 2>/dev/null || true
      wait "$ssh_pid" 2>/dev/null || true
      sed '/^TARTCI_GUEST_HEARTBEAT /d; s/^/[actions-runner] /' "$runner_log" >&2 || true
      return 124
    fi
    if [ "$assigned" = 0 ] && [ "$retarget_next" -gt 0 ] && [ "$now" -ge "$retarget_next" ]; then
      heartbeat idle-retarget-check
      if tartci_assignment_v2_idle_retarget "$selected_tier" "$idle_elapsed"; then
        # The observation took real time. A job assigned to this runner while
        # it ran is exactly the work the retarget exists to protect, so the
        # log is re-read at the last moment and an assigned runner is kept.
        if grep -q 'Running job:' "$runner_log" 2>/dev/null; then
          event assignment_v2_idle_retarget_overtaken "elapsed=${idle_elapsed}s"
        else
          # Same race as the idle timeout: delete the registration first.
          # GitHub refuses (422) while a job is assigned, and that runner stays.
          idle_gate="$(tartci_idle_delete_runner "${CURRENT_REGISTERED_RUNNER:-$vm}")"
          case "$idle_gate" in
            busy*) event assignment_v2_idle_retarget_overtaken "elapsed=${idle_elapsed}s runner was assigned a job ($idle_gate)" ;;
            *)
              case "$idle_gate" in
                error*) event idle_delete_failed "$idle_gate; retargeting as before" ;;
                *) event idle_runner_deleted "$idle_gate" ;;
              esac
              kill "$ssh_pid" 2>/dev/null || true
              wait "$ssh_pid" 2>/dev/null || true
              sed '/^TARTCI_GUEST_HEARTBEAT /d; s/^/[actions-runner] /' "$runner_log" >&2 || true
              return "$IDLE_RETARGET_RC"
              ;;
          esac
        fi
      fi
      # Rearmed from after the scan, never from before it, so a slow
      # observation cannot make the next check due the instant this one ends.
      retarget_next=$(( $(date +%s) + ASSIGNMENT_V2_IDLE_RETARGET_SECS ))
    fi
    if [ "$assigned" = 1 ]; then
      job_elapsed=$((now - assigned_at))
      # A lane's limit may be longer than a reservation's lifetime.
      ! declare -F tartci_renew_macos_slot >/dev/null || tartci_renew_macos_slot "${CURRENT_RESV:-}"
      [ -n "$CURRENT_RUN_ID" ] || capture_current_job || true
      if [ "$warned" = 0 ] && [ "$job_elapsed" -ge "$JOB_WARN" ]; then
        warned=1
        # scripts/job_limit_alarm.py reads both events and tells the lead.
        event job_warn "elapsed=${job_elapsed}s limit=${JOB_TIMEOUT}s run_id=${CURRENT_RUN_ID:-} job_id=${CURRENT_JOB_ID:-}" \
          "elapsed_s=$job_elapsed" "limit_s=$JOB_TIMEOUT" "repo=$REPO" \
          "run_id=${CURRENT_RUN_ID:-}" "job_id=${CURRENT_JOB_ID:-}"
      fi
      if [ "$job_elapsed" -ge "$JOB_TIMEOUT" ]; then
        event job_timeout "elapsed=${job_elapsed}s run_id=${CURRENT_RUN_ID:-} job_id=${CURRENT_JOB_ID:-} rerun_eligible=pending-revalidation observation=$CURRENT_JOB_CAPTURE_STATUS stale_action=$(tartci_stale_action) limit=${JOB_TIMEOUT}s" \
          "elapsed_s=$job_elapsed" "limit_s=$JOB_TIMEOUT" "repo=$REPO" \
          "run_id=${CURRENT_RUN_ID:-}" "job_id=${CURRENT_JOB_ID:-}"
        handle_stalled_assignment job_timeout
        # A cancelled run gives the listener something to exit on; a stopped
        # runner has nothing to wait for.
        if [ "$(tartci_stale_action)" = cancel-run ]; then
          for _ in $(seq 1 30); do
            kill -0 "$ssh_pid" 2>/dev/null || break
            sleep 2
          done
        fi
        kill -0 "$ssh_pid" 2>/dev/null && kill "$ssh_pid" 2>/dev/null || true
        wait "$ssh_pid" 2>/dev/null || true
        sed '/^TARTCI_GUEST_HEARTBEAT /d; s/^/[actions-runner] /' "$runner_log" >&2 || true
        return 124
      fi
    fi
    heartbeat "$([ "$assigned" = 1 ] && printf job-running || printf idle-wait)"
    sleep 5
  done
  rc=0
  wait "$ssh_pid" || rc=$?
  # ssh exits 255 when the session itself dies (keepalive timeout, broken
  # pipe), not when the runner does. Reattach if the guest still runs the job.
  if [ "$rc" = 255 ] && grep -q '^TARTCI_GUEST_HEARTBEAT ' "$runner_log" 2>/dev/null; then
    if [ "$reattaches" -ge "$MAX_REATTACHES" ]; then
      probe=capped
    else
      grep -q 'Running job:' "$runner_log" 2>/dev/null && probe_assigned=1 || probe_assigned="$assigned"
      probe="$(tartci_guest_fresh_probe "$ip" "$probe_assigned")"
    fi
    if [ "$probe" = alive ]; then
      reattaches=$((reattaches + 1))
      tartci_guest_reattach_stream "$ip" "$aqua_label" "$runner_log"
      ssh_pid="$REATTACH_SSH_PID"
      touch "$runner_log"
      event heartbeat_ssh_reconnected "stream_died=1 probe=alive reattach=$reattaches assigned=$assigned run_id=${CURRENT_RUN_ID:-} job_id=${CURRENT_JOB_ID:-}" \
        "assigned=$assigned"
      continue
    fi
    # The stream died and the guest could not be shown alive: say so before the
    # teardown that follows, so the cause is in the lane's events.
    event listener_ssh_lost "probe=$probe reattaches=$reattaches assigned=$assigned run_id=${CURRENT_RUN_ID:-} job_id=${CURRENT_JOB_ID:-}" \
      "assigned=$assigned"
  fi
  break
  done
  [ "$rc" = 0 ] || [ "$assigned" = 1 ] || runner_version_note_deprecated "$runner_log"
  finalize_listener_receipt "$rc" "$assigned" "$runner_log"
  sed '/^TARTCI_GUEST_HEARTBEAT /d; s/^/[actions-runner] /' "$runner_log" >&2 || true
  return "$rc"
}

# Seconds since the listener's log last changed. The guest writes a heartbeat
# line into it every TARTCI_GUEST_HEARTBEAT_SECS, so a long silence means the
# guest stopped, not that the job is quiet.
tartci_guest_silent_secs(){
  local log="$1" now="$2" mtime
  mtime="$(stat -f %m "$log" 2>/dev/null)" || mtime=""
  case "$mtime" in ''|*[!0-9]*) mtime="$(stat -c %Y "$log" 2>/dev/null)" || return 1 ;; esac
  case "$mtime" in ''|*[!0-9]*) return 1 ;; esac
  printf '%s\n' $(( now > mtime ? now - mtime : 0 ))
}

install_and_preflight_aqua_runner(){
  local ip="$1" vm="$2" aqua_label
  aqua_label="com.tartci.aqua.$vm"
  if ! ssh ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" \
    'umask 077; mkdir -p ~/.tartci/bin; cat > ~/.tartci/bin/guest-aqua-runner.sh; chmod 700 ~/.tartci/bin/guest-aqua-runner.sh' \
    <"$TARTCI_ROOT/providers/tart-macos/guest-aqua-runner.sh"; then
    note "[$vm] failed to install Aqua runner launcher"
    return 1
  fi
  if ! ssh ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" \
    'umask 077; cat > ~/.tartci/bin/guest-signing-preflight.sh; chmod 700 ~/.tartci/bin/guest-signing-preflight.sh' \
    <"$TARTCI_ROOT/providers/tart-macos/guest-signing-preflight.sh"; then
    note "[$vm] failed to install guest signing preflight"
    return 1
  fi
  if ! ssh -n ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" \
    "\$HOME/.tartci/bin/guest-aqua-runner.sh preflight '$aqua_label'"; then
    note "[$vm] console Aqua session preflight failed — refusing to mint JIT config"
    return 1
  fi
}

# Lease, clone, size and boot one VM, and wait until it answers SSH. Shared by
# the per-job boot and the warm-VM park. On success CURRENT_VM, CURRENT_RPID,
# CURRENT_IP and CURRENT_GUEST_{CORES,MEM_MB} describe the VM and its lease is
# active; on failure nothing is left behind and BOOT_LEASE_DENIED says whether
# the lease store refused it. TARTCI_VM_LEASE_MEMORY_ONLY=1 in the caller's
# environment makes the lease memory-only (a parked warm VM).
boot_vm_to_ssh(){
  local i="$1" vm="$2" labels="$3" lease_priority="$4" logdir="${5:-}" boot_phase="${6:-booting}"
  local proof_group="${7:-}"
  local lease_cores lease_mem lease_rc boot_log rpid ip="" inventory audio_option
  BOOT_LEASE_DENIED=0
  # This is the shared cold-boot boundary, including --once, warm parking and
  # a cold fallback after warm handoff. The loop's pool check can be stale
  # after a slow queue scan; refuse before touching Tart or taking a lease.
  if ! tartci_pool_admission_open || ! tartci_pool_lock_absent; then
    note "[$i] pool $(tartci_pool_read_state) — deferring new macOS VM clone"
    heartbeat draining
    return 75
  fi
  inventory="$(running_macos_vms)"
  case "$inventory" in
    ''|*[!0-9]*)
      note "[$i] Tart inventory unavailable — deferring new macOS VM clone"
      event inventory_unknown "phase=pre_clone"
      heartbeat inventory-unavailable
      return 75 ;;
  esac
  audio_option="$(tartci_tart_run_options)" || return 1
  # Before the lease, the clone and the runner's registration, so a refusal
  # costs a retry and not a machine.
  local snapshot_rc=0
  if tartci_prepare_disk_root "$FETCHCONTENT_SOURCE_ROOT"; then
    tartci_fetchcontent_snapshot "$FETCHCONTENT_SOURCE_ROOT" || snapshot_rc=$?
  else
    snapshot_rc=1
  fi
  if [ "$snapshot_rc" -ne 0 ]; then
    note "[$i] no stable FetchContent snapshot (rc=$snapshot_rc) — deferring new macOS VM clone"
    event fetchcontent_snapshot_failed "phase=pre_clone rc=$snapshot_rc"
    heartbeat fetchcontent-snapshot-failed
    return 75
  fi
  if ! lease_cores="$(tartci_vm_lease_cores tart-macos)"; then
    note "[$i] VM size unavailable (gate-reserve rule could not be computed) — not booting"
    return 1
  fi
  lease_mem="$(tartci_vm_lease_mem_mb tart-macos)"
  lease_rc=0
  tartci_acquire_vm_lease "$vm" "$lease_cores" "tart-macos-vm" "$lease_priority" "$labels" "$lease_mem" "$TART_HOME" \
    tart-macos "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" "$RUNNER_NAME" || lease_rc=$?
  if [ "$lease_rc" -ne 0 ]; then
    BOOT_LEASE_DENIED=1
    return "$lease_rc"
  fi
  lease_cores="${TARTCI_ACTIVE_VM_LEASE_CORES:-$lease_cores}"
  lease_mem="${TARTCI_ACTIVE_VM_LEASE_MEM_MB:-$lease_mem}"
  # The admission verdict and the repository-access proof do not read the VM,
  # so a job boot (proof_group set) runs them beside the clone and boot and the
  # boundary consumes them. See providers/tart-macos/boundary-proof.lib.sh for
  # why this cannot admit anything the sequential boundary would have refused.
  # A warm-VM park has no job and no class yet, so it starts none.
  [ -z "$proof_group" ] || tartci_boundary_proof_start "$vm" "$labels" "$proof_group"

  # Inventory and lease admission may have taken time. Drain can close while
  # they run, so check again before a clone writer or VM ownership exists.
  if ! tartci_pool_admission_open || ! tartci_pool_lock_absent; then
    tartci_boundary_proof_abandon
    tartci_release_vm_lease
    note "[$i] pool $(tartci_pool_read_state) before clone — deferring new macOS VM"
    heartbeat draining
    return 75
  fi

  note "[$i] clone $GOLDEN → $vm (CoW) + boot with host ccache mounted"
  event clone_start "golden=$GOLDEN"
  heartbeat cloning
  CLONE_STARTED_AT="$(date +%s)"
  # Own the unique per-boot name before the foreground clone so signal cleanup
  # cannot miss a clone completed immediately before the trap is delivered.
  CURRENT_VM="$vm"
  if ! tartci_vm_lease_guard_run tart clone "$GOLDEN" "$vm"; then
    discard_current_vm
    tartci_release_vm_lease
    runtime_emit_complete fail boot_failed 1 "" "$logdir"
    return 1
  fi
  if ! tartci_set_tart_vm_mac "$vm" "$(tartci_slot_mac "${HOSTNAME:-$(hostname -s)}" "${RUNNER_NAME}-${SLOT}")"; then
    note "[$i] failed to persist deterministic MAC for $vm"
    discard_current_vm
    tartci_release_vm_lease
    runtime_emit_complete fail boot_failed 1 "" "$logdir"
    return 1
  fi
  if ! tartci_set_tart_vm_size "$vm" "$lease_cores" "$lease_mem"; then
    note "[$i] failed to size $vm to lease cores=$lease_cores mem_mb=${lease_mem:-golden}"
    discard_current_vm
    tartci_release_vm_lease
    runtime_emit_complete fail boot_failed 1 "" "$logdir"
    return 1
  fi
  tartci_lifecycle_mark clone_start "${CLONE_STARTED_AT:-0}"
  tartci_lifecycle_mark cloned
  # Every directory the VM mounts from the cache root is checked and prepared
  # before boot (lane-cache-root.lib.sh); a refusal or a failed preparation
  # stops the boot.
  CURRENT_SHARED_CACHE=1
  tartci_labels_mount_shared_cache "$labels" || CURRENT_SHARED_CACHE=0
  if ! tartci_prepare_lane_cache_mounts "$CACHE_ROOT" "$HOST_CACHE_ROOT" "$FETCHCONTENT_SOURCE_ROOT" "$CURRENT_SHARED_CACHE" "$CCACHE_LAYER_ENABLED"; then
    [ -z "$TARTCI_LANE_CACHE_REFUSAL" ] || note "[$i] $TARTCI_LANE_CACHE_REFUSAL; refusing to boot"
    discard_current_vm
    tartci_release_vm_lease
    runtime_emit_complete fail cache_setup_failed 1 "" "$logdir"
    return 1
  fi
  # The supervisor may have been alive while the host CFT tree changed. Recheck
  # at the shared per-VM boot boundary so the mount never exposes unverified
  # bytes, including for a warm-VM parking boot.
  if ! verify_cft_mount; then
    note "[$i] Chrome for Testing tree changed after configuration — refusing to boot"
    event cft_digest_failed "phase=boot unregistered=true"
    discard_current_vm
    tartci_release_vm_lease
    runtime_emit_complete fail cft_digest_failed 1 "" "$logdir"
    return 1
  fi
  CURRENT_GUEST_CORES="$lease_cores"
  CURRENT_GUEST_MEM_MB="$lease_mem"
  boot_log="$(mktemp -t "tart-run-$vm")"
  local tart_dirs=()
  # Write isolation (ccache-layer.lib.sh) replaces the legacy read-write
  # ccache mount with the shared store, read-only; the guest's new entries stay
  # in the guest until a green job's are pulled. A layers root the boot cannot
  # use boots the VM with no shared cache at all, never the legacy writable
  # mount.
  if [ "$CURRENT_SHARED_CACHE" = 1 ] && [ "$CCACHE_LAYER_ENABLED" = 1 ]; then
    if tartci_ccache_layer_boot "$vm"; then
      tart_dirs+=(${CCACHE_LAYER_TART_DIRS[@]+"${CCACHE_LAYER_TART_DIRS[@]}"})
    else
      note "[$i] ccache layer could not be attached — booting $vm without the shared cache"
      CURRENT_SHARED_CACHE=0
    fi
  elif [ "$CURRENT_SHARED_CACHE" = 1 ]; then
    tart_dirs+=(--dir="ccache:$CACHE_ROOT/ccache")
  fi
  tart_dirs+=(--dir="fetchcontent:$FETCHCONTENT_MOUNT_ROOT:ro")
  # Under write isolation configure-checks is read-only too: a writable share
  # beside the read-only ccache store could be used to hard-link a shared
  # entry and write through it. The guest seeds a local copy instead.
  if [ "$CURRENT_SHARED_CACHE" = 1 ] && [ "$CCACHE_LAYER_ENABLED" = 1 ]; then
    tart_dirs+=(--dir="configure-checks:$CACHE_ROOT/configure-checks:ro")
  elif [ "$CURRENT_SHARED_CACHE" = 1 ]; then
    tart_dirs+=(--dir="configure-checks:$CACHE_ROOT/configure-checks")
  fi
  [ "$CURRENT_SHARED_CACHE" = 1 ] || event shared_cache_skipped "labels=$labels"
  [ -z "$CHROME_MOUNT_ARG" ] || tart_dirs+=(--dir="$CHROME_MOUNT_ARG")
  [ -z "$CFT_MOUNT_ARG" ] || tart_dirs+=(--dir="$CFT_MOUNT_ARG")
  refused="$(pip_wheelhouse_policy_refusal "$PIP_WHEELHOUSE_ROOT")"
  if [ -n "$refused" ]; then
    note "[$i] pip-wheelhouse mount refused: $PIP_WHEELHOUSE_ROOT: $refused; booting without it"
    event host_dir_refused "mount=pip-wheelhouse path=$PIP_WHEELHOUSE_ROOT reason=$refused"
  fi
  CURRENT_PIP_WHEELHOUSE=0
  if pip_wheelhouse_ready "$PIP_WHEELHOUSE_ROOT"; then
    tart_dirs+=(--dir="pip-wheelhouse:$PIP_WHEELHOUSE_ROOT:ro")
    CURRENT_PIP_WHEELHOUSE=1
  fi
  refused="$(artifact_cache_policy_refusal "$ARTIFACT_CACHE_ROOT")"
  if [ -n "$refused" ]; then
    note "[$i] artifact-cache mount refused: $ARTIFACT_CACHE_ROOT: $refused; booting without it"
    event host_dir_refused "mount=artifact-cache path=$ARTIFACT_CACHE_ROOT reason=$refused"
  fi
  CURRENT_ARTIFACT_CACHE=0
  if artifact_cache_ready "$ARTIFACT_CACHE_ROOT"; then
    tart_dirs+=(--dir="artifact-cache:$ARTIFACT_CACHE_ROOT:ro")
    CURRENT_ARTIFACT_CACHE=1
  fi
  tartci_vm_lease_guard_exec tart run --no-graphics ${audio_option:+"$audio_option"} ${tart_dirs[@]+"${tart_dirs[@]}"} \
    "$vm" >"$boot_log" 2>&1 & rpid=$!
  CURRENT_RPID="$rpid"
  heartbeat "$boot_phase"

  for _ in $(seq 1 60); do ip="$(tart ip "$vm" 2>/dev/null || true)"; [ -n "$ip" ] && break; sleep 2; done
  if [ -z "$ip" ]; then
    note "[$i] no IP after 120s — last tart run lines:"; tail -10 "$boot_log" >&2 2>/dev/null || true
    rm -f "$boot_log"; event boot_failed "no_ip"; runtime_emit_complete fail boot_failed 1 "" "$logdir"
    tartci_vm_dhcp_record "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" no_ip "$vm"
    VM_DHCP_PROBE_REPORTED=1
    discard_current_vm
    tartci_release_vm_lease
    return 1
  fi
  CURRENT_IP="$ip"
  # The moment the VM network answered: clone_start -> boot_ip is the time a
  # VM-DHCP probe takes to report success.
  local clone_to_ip_s=$(( $(date +%s) - ${CLONE_STARTED_AT:-$(date +%s)} ))
  event boot_ip "ip=$ip clone_to_ip_s=$clone_to_ip_s" "clone_to_ip_s=$clone_to_ip_s"
  tartci_vm_dhcp_record "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" ip "$vm"
  VM_DHCP_PROBE_REPORTED=1
  tartci_lifecycle_mark ip
  rm -f "$boot_log"
  BOOT_SSH_HEARTBEAT_PHASE="$boot_phase"
  if ! tartci_vm_ssh_wait "$VM_USER@$ip"; then
    note "[$i] no SSH after ${BOOT_SSH_WAITED_SECS}s (${BOOT_SSH_ATTEMPTS} attempts, deadline ${TARTCI_BOOT_SSH_DEADLINE_SECS:-180}s) — discarding unregistered VM"
    event boot_failed "no_ssh" \
      "waited_s=$BOOT_SSH_WAITED_SECS" "attempts=$BOOT_SSH_ATTEMPTS"
    runtime_emit_complete fail ssh_failed 1 "" "$logdir"
    discard_current_vm
    tartci_release_vm_lease
    return 1
  fi
  tartci_lifecycle_mark ssh
  return 0
}

# Wait for a booted VM's sshd, bounded by WALL-CLOCK time, not by attempts.
#
# ConnectTimeout bounds only the TCP connect. A guest whose network answers but
# whose sshd never completes the handshake holds each `ssh ... true` for about
# 60 s, so a loop of 90 attempts meant to last 180 s ran for about 93 minutes,
# writing no heartbeat: m1's pulp-gate.slot2 sat in `booting` for 71+ minutes
# on 2026-10-09 while readiness reported only `heartbeat_stale`. Each attempt
# is now killed at TARTCI_BOOT_SSH_ATTEMPT_SECS (default 15) and the whole wait
# ends at TARTCI_BOOT_SSH_DEADLINE_SECS (default 180). Each failed attempt
# refreshes the boot phase's heartbeat: the supervisor is alive and the wait
# has a hard end, so this cannot hide a wedge longer than the deadline.
# Sets BOOT_SSH_WAITED_SECS and BOOT_SSH_ATTEMPTS for the caller's receipt.
tartci_vm_ssh_wait(){
  local dest="$1" deadline="${TARTCI_BOOT_SSH_DEADLINE_SECS:-180}"
  local per="${TARTCI_BOOT_SSH_ATTEMPT_SECS:-15}" started="$SECONDS" left bound
  case "$deadline" in ''|*[!0-9]*|0) deadline=180 ;; esac
  case "$per" in ''|*[!0-9]*|0) per=15 ;; esac
  BOOT_SSH_ATTEMPTS=0
  BOOT_SSH_WAITED_SECS=0
  while :; do
    left=$(( deadline - (SECONDS - started) ))
    [ "$left" -gt 0 ] || break
    bound="$per"; [ "$left" -lt "$bound" ] && bound="$left"
    BOOT_SSH_ATTEMPTS=$((BOOT_SSH_ATTEMPTS + 1))
    if python3 "$TARTCI_ROOT/scripts/bounded_command.py" --timeout "$bound" \
         --operation boot_ssh_probe -- \
         ssh -n ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$dest" true >/dev/null 2>&1; then
      BOOT_SSH_WAITED_SECS=$(( SECONDS - started ))
      return 0
    fi
    [ -z "${BOOT_SSH_HEARTBEAT_PHASE:-}" ] || heartbeat "$BOOT_SSH_HEARTBEAT_PHASE"
    left=$(( deadline - (SECONDS - started) ))
    [ "$left" -gt 2 ] || break
    sleep 2
  done
  BOOT_SSH_WAITED_SECS=$(( SECONDS - started ))
  return 1
}

# A VM booted for a class the pre-mint check just denied serves whichever class
# is waiting now, when one is; it is discarded only when none is. A retarget
# stays inside the runner group whose repository access was just proven, and
# keeps the VM lease: every gate class holds a gate-priority lease, which the
# lease store treats alike, and releasing it would let another lane take the
# slot. Runs inside run_one under the mint lock and rewrites its selected_tier
# and selected_labels; returns 1 after discarding the VM.
#
# When no class is waiting at all, the VM is held for one more scan first. On
# m3 slot 1 on 2026-10-25 five booted VMs were discarded for no_class_waiting,
# each after a full clone and boot. The hold releases the host-global mint
# lock while it waits, so it never stalls another lane's mint, and takes it
# again before the rescan. That rescan is the same live pre-mint check, so the
# hold can only delay a discard; it never admits what the check would refuse.
# After a hold the lane's job claim moves to the class it will serve, and a
# class another lane already covers is discarded (demand_covered).
retarget_after_pre_mint_denial(){
  local i="$1" group_id="$2" tier="" label="" labels="" reason="no_class_waiting"
  local hold="${TARTCI_ASSIGNMENT_V2_PRE_MINT_HOLD_SECS:-25}" held=0 pass claim_rc
  tartci_assignment_v2_pre_mint_denied_event "$selected_tier" "$selected_labels"
  # The second pass runs only after one hold.
  for pass in 1 2; do
    reason="no_class_waiting"
    if tier="$(tartci_assignment_v2_pre_mint_retarget)" \
       && label="$(tartci_assignment_v2_tier_label_at "$tier")"; then
      labels="$(tartci_assignment_v2_tier_labels "$label")"
      if [ "$(runner_group_id_for_tier "$tier")" != "$group_id" ]; then
        reason="runner_group_differs"
      elif jit_admission_denied "$group_id" "$labels"; then
        reason="jit_admission_denied"
      elif [ "${CURRENT_SHARED_CACHE:-1}" = 1 ] && ! tartci_labels_mount_shared_cache "$labels"; then
        # Booted with the shared cache mounted; a release tier boots cold.
        reason="release_tier_no_shared_cache"
      else
        reason=""
      fi
    fi
    if [ "$reason" != no_class_waiting ] || [ "$pass" = 2 ] || [ "$hold" -eq 0 ]; then
      break
    fi
    held=1
    tartci_pool_lock_release
    note "[$i] V2 assignment demand gone before JIT mint — holding the booted VM ${hold}s for one more demand scan"
    event assignment_v2_pre_mint_hold \
      "selected_tier=$selected_tier labels=$selected_labels hold_seconds=$hold" \
      "selected_tier=$selected_tier" "hold_seconds=$hold"
    heartbeat pre-mint-hold
    sleep "$hold"
    if ! tartci_pool_lock_acquire; then
      reason="pool_transition_busy"
      break
    fi
  done
  # Another lane may have booted or minted for the class that appeared while
  # this VM was held. Move this lane's job claim to the class it now serves,
  # so the claim store counts both, and discard when the other lane already
  # covers every queued job of that class rather than mint a second runner.
  if [ -z "$reason" ] && [ "$held" = 1 ]; then
    tartci_job_claim_release
    claim_rc=0
    tartci_job_claim_acquire "$vm" "$labels" "$tier" 1 \
      "${selected_runner_api_root:-$RUNNER_API_ROOT}" || claim_rc=$?
    [ "$claim_rc" -ne 75 ] || reason="demand_covered"
  fi
  if [ -n "$reason" ]; then
    tartci_pool_lock_release
    note "[$i] V2 assignment demand changed or became uncertain before JIT mint — discarding unassigned VM ($reason)"
    event assignment_v2_pre_mint_discard \
      "selected_tier=$selected_tier labels=$selected_labels reason=$reason held=$held" \
      "selected_tier=$selected_tier" "reason=$reason" "held=$held"
    discard_current_vm
    tartci_release_vm_lease
    return 1
  fi
  if [ "$tier" = "$selected_tier" ]; then
    note "[$i] V2 assignment demand for tier $tier returned before JIT mint — keeping the booted VM ($label)"
    event assignment_v2_pre_mint_kept \
      "selected_tier=$tier labels=$labels held=$held" "selected_tier=$tier" "held=$held"
    return 0
  fi
  note "[$i] V2 assignment demand moved before JIT mint — retargeting the booted VM from tier $selected_tier to tier $tier ($label)"
  event assignment_v2_pre_mint_retarget \
    "from_tier=$selected_tier to_tier=$tier labels=$labels held=$held" \
    "from_tier=$selected_tier" "to_tier=$tier" "held=$held"
  selected_tier="$tier"
  selected_labels="$labels"
}

# disk_refusal_visible ITER RC ROOT: a disk-floor refusal in run_one used to
# return without a note, event or heartbeat cause. Say which root, volume, free
# bytes and floor, and mark the lane's blocked cause as disk.
disk_refusal_visible(){
  local iter="$1" rc="$2" root="$3" detail="" volume="" free="" floor=""
  DISK_FLOOR_REFUSED=1
  if [ -n "${TARTCI_LAST_DISK_ADMISSION_ATTEMPT_JSON:-}" ]; then
    detail="$(printf '%s' "$TARTCI_LAST_DISK_ADMISSION_ATTEMPT_JSON" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin).get("disk", {})
except Exception:
    d = {}
print("\t".join(str(d.get(k, "")) for k in ("volume_path", "free_bytes", "floor_bytes")))
' 2>/dev/null)" || detail=""
  fi
  IFS=$'\t' read -r volume free floor <<<"$detail"
  note "[$iter] disk: refusing to boot, $root root below its floor (rc=$rc volume=${volume:-unknown} free_bytes=${free:-unknown} floor_bytes=${floor:-unknown})"
  event disk_floor_refused "root=$root rc=$rc volume=${volume:-unknown}" \
    "root=$root" "volume=${volume:-}" "free_bytes=${free:-}" "floor_bytes=${floor:-}" "cause=disk"
  heartbeat vm-lease-denied
}

run_one(){
  # Per-boot EPHEMERAL registration name (see ephemeral_boot_name) — never the bare
  # static $RUNNER_NAME, which would collide with an orphaned registration and wedge
  # the gate. $RUNNER_NAME stays the stable lane identity for state/heartbeat.
  local i="$1" selected_labels="${2:-$LABELS}" selected_tier="${3:-0}" vm
  # Test harnesses can execute this function without sourcing the optional
  # DHCP library. Production sources the real implementation before entering.
  if ! declare -F tartci_vm_dhcp_cancel >/dev/null; then
    tartci_vm_dhcp_cancel(){ :; }
  fi
  if ! declare -F tartci_vm_dhcp_refusal_reason >/dev/null; then
    tartci_vm_dhcp_refusal_reason(){ :; }
  fi
  # The same for the runner breaker library (runner-breaker.lib.sh).
  if ! declare -F tartci_runner_breaker_check >/dev/null; then
    tartci_runner_breaker_check(){ :; }
  fi
  if ! declare -F tartci_runner_breaker_listener_done >/dev/null; then
    tartci_runner_breaker_listener_done(){ :; }
  fi
  # Before the first early return, not beside the other CURRENT_* resets: the
  # pre-clone admission bail below returns above those.
  CURRENT_SERVED=0
  LAST_SERVED_RUN_ID=""
  JOB_CLAIM_CONTENDED=0
  PRE_CLONE_DEMAND_GONE=0
  VM_DHCP_BACKOFF=0
  VM_DHCP_BLOCKED_BY=""
  DISK_FLOOR_REFUSED=0
  # shellcheck disable=SC2034 # read by tartci_vm_dhcp_cancel (vm-dhcp.lib.sh)
  VM_DHCP_PROBE_BLOCKED_BY=""
  LAST_RUN_LEASE_DENIED=0
  tartci_lifecycle_reset
  vm="$(ephemeral_boot_name "$i")"
  local jit="" label_args=() labels_split=() l ip="" rc=0
  local selected_group_id selected_runner_api_root access_json access_rc access_error
  local lease_priority lease_rc
  local t_start t_booted t_runner_done t_done logdir=""
  t_start="$(now_epoch)"
  selected_group_id="$(runner_group_id_for_tier "$selected_tier")" \
    || { note "[$i] no runner-group contract for workflow tier $selected_tier"; return 1; }
  selected_runner_api_root="$(runner_api_root_for_group "$selected_group_id")"
  CURRENT_RUNNER_API_ROOT="$selected_runner_api_root"
  if jit_admission_denied "$selected_group_id" "$selected_labels"; then
    note "[$i] JIT admission remains blocked for this exact repository/group/class contract — no VM will boot; inspect $JIT_DENIAL_FILE"
    return 75
  fi
  if github_rate_limit_backoff_active; then
    note "[$i] GitHub rate limit backoff — no VM will boot for another ${GITHUB_RATE_LIMIT_REMAINING}s; inspect $GITHUB_RATE_LIMIT_FILE"
    heartbeat github-rate-limited
    return 75
  fi
  if runner_version_backoff_active; then
    note "[$i] pinned Actions Runner v$RUNNER_VERSION is deprecated. Boots resume in ${RUNNER_VERSION_BACKOFF_REMAINING}s. Update providers/common/actions-runner-pin.lib.sh or set TARTCI_RUNNER_VERSION"
    heartbeat runner-version-deprecated
    return 75
  fi
  if ! tartci_pool_lock_absent; then
    note "[$i] pool transition lock exists before VM allocation — deferring without boot"
    return 75
  fi
  # Storage liveness is a separate admission axis.  A healthy SSH/control
  # plane does not prove that Tart's store can answer open/fstat; unknown or
  # timed-out storage yields before a job claim, clone, or VM lease is taken.
  tartci_storage_health_check "$TART_HOME" observe || return $?
  # The host's VM DHCP breaker comes first: while the host's DHCP server is
  # not answering no boot can succeed, so nothing else is worth doing, and a
  # lane that backs off here has taken no job claim. Order of the pre-boot
  # checks: this breaker, then the job claim, then (after the admission
  # precheck) the pre-clone demand check. See vm-dhcp.lib.sh.
  if ! tartci_vm_dhcp_check "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" "$selected_labels"; then
    if [ -n "${VM_DHCP_BLOCKED_BY:-}" ]; then
      # Not DHCP: the verification probe cannot clone because VM admission
      # refuses it. Name the refusal, as a refused lease does.
      heartbeat vm-lease-denied
      note "[$i] VM admission on this host refuses VMs ($VM_DHCP_BLOCKED_BY) — capacity admission is blocked; this is not a VM-network verification failure"
    elif [ "${VM_DHCP_BREAKER_OPEN:-0}" = 1 ]; then
      heartbeat vm-dhcp-breaker-open
      note "[$i] VM DHCP on this host is not answering (breaker open) — not cloning; one probe every ${TARTCI_VM_DHCP_PROBE_SECS:-300}s"
    else
      heartbeat vm-dhcp-breaker-open
      note "[$i] VM network verification in progress on another lane — not cloning until it reports"
    fi
    return 75
  fi
  # The host's runner-unreachable breaker: guest runners on this host have
  # stopped reaching GitHub, so a boot only spends a VM. Checked before the
  # job claim, so a lane that backs off here publishes no claim for peers to
  # wait on. See runner-breaker.lib.sh.
  if ! tartci_runner_breaker_check; then
    tartci_vm_dhcp_cancel "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" runner_breaker
    heartbeat runner-unreachable
    note "[$i] guest runners on this host are not reaching GitHub (runner breaker open) — not booting; the pool's status subcommand shows the evidence, \`tartci pool undrain\` resets it"
    return 75
  fi
  # One booting VM per queued job: a lane whose class's queued jobs are all
  # covered by another lane (on this host, or already minted in the fleet)
  # does not clone. See providers/tart-macos/job-claim.lib.sh.
  # Only the explicit "covered" answer (75) stops the boot; anything else,
  # including a failure of the claim machinery itself, boots as before.
  local claim_rc=0
  tartci_job_claim_acquire "$vm" "$selected_labels" "$selected_tier" \
    "${CURRENT_SELECTED_QUEUED:-}" "$selected_runner_api_root" || claim_rc=$?
  if [ "$claim_rc" -eq 75 ]; then
    tartci_vm_dhcp_cancel "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" job_claim_covered
    heartbeat job-claim-covered
    return 75
  fi
  # This lane now wants a VM lease for this class. With ranked waiters on, it
  # says so before the admission precheck below, so a lower-priority lane
  # whose acquire lands during that precheck yields the cores instead of
  # winning them first-come. Off, this is a no-op. See vm-lease.lib.sh.
  tartci_vm_lease_waiter_register "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" \
    "$(tartci_vm_lease_cores tart-macos)" tart-macos-vm \
    "$(tartci_vm_lease_priority "$selected_labels")" "$selected_labels" \
    "$(tartci_vm_lease_mem_mb tart-macos)"
  # The verdict is a function of (repo, labels) alone — see
  # providers/common/admission-clean.lib.sh, which forwards exactly those two
  # plus the lane's static base branch — so it can be asked BEFORE the CoW
  # clone instead of only after a full clone and boot. A refusal here skips the
  # clone, the disk reservation and the VM lease entirely, so a lane whose
  # admission authority is down backs off cheaply instead of minting and
  # discarding a VM every cycle.
  #
  # This is an early bail, not the gate. The authoritative check still runs at
  # the JIT boundary below, where freshness is what matters; nothing here can
  # admit a VM that the boundary check would refuse.
  #
  # Opt-in overlap (boundary-proof.lib.sh): skip this serial precheck so the
  # parallel proof, started once the lease is held, answers the same question
  # beside the clone and boot. The boundary below still refuses exactly as
  # before; a refusal there opens a backoff that brings this precheck back.
  PRECHECK_OVERLAP_RUN=0
  # shellcheck disable=SC2034 # read by tartci_precheck_overlap_note_unconsumed
  PRECHECK_OVERLAP_NOTED=0
  # Without a runner group the cold boot starts no proof; skipping the
  # precheck would then save nothing and lose its early bail.
  if tartci_admission_clean_enabled && [ -n "$selected_group_id" ] \
     && tartci_precheck_overlap_active; then
    PRECHECK_OVERLAP_RUN=1
    # Same in-flight phase every reader already knows (gate_supply, lane_busy,
    # the launchd watchdog): this lane is reaching for a job before its clone.
    heartbeat admission-precheck
    event admission_precheck_overlap "repo=$REPO labels=$selected_labels"
  fi
  if tartci_admission_clean_enabled && [ "$PRECHECK_OVERLAP_RUN" = 0 ]; then
    local precheck_json="" precheck_rc=0
    heartbeat admission-precheck
    event admission_precheck "repo=$REPO labels=$selected_labels"
    if precheck_json="$(tartci_admission_clean_macos "$REPO" "$selected_labels")"; then
      precheck_rc=0
    else
      precheck_rc=$?
      tartci_release_unused_macos_slot
    fi
    # One rolling envelope per lane: the reason now travels in the event, so
    # this is a fallback copy and must not grow a file per attempt.
    [ -z "$precheck_json" ] \
      || printf '%s\n' "$precheck_json" >"$STATE_DIR/$RUNNER_NAME.admission-precheck.json"
    tartci_admission_contention_event "$precheck_json" precheck
    tartci_admission_reuse_event "$precheck_json" precheck
    if [ "$precheck_rc" -ne 0 ]; then
      local precheck_detail
      precheck_detail="$(tartci_admission_clean_detail "$precheck_json")" \
        || precheck_detail="reason=unreadable"
      heartbeat "$([ "$precheck_rc" -eq 3 ] && printf admission-precheck-deferred || printf admission-precheck-error)"
      event "$([ "$precheck_rc" -eq 3 ] && printf admission_precheck_deferred || printf admission_precheck_error)" \
        "rc=$precheck_rc pre_clone=true $precheck_detail"
      tartci_vm_dhcp_cancel "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" admission_precheck
      # With the overlap on, a serial refusal keeps the lane's backoff open:
      # only an admit may re-enable the overlap.
      [ "${TARTCI_ADMISSION_PRECHECK_OVERLAP:-0}" != 1 ] \
        || tartci_precheck_overlap_note_refusal "$precheck_rc" serial
      note "[$i] Shipyard admission $([ "$precheck_rc" -eq 3 ] && printf deferred || printf failed) before clone — no VM will be cloned; backing off ($precheck_detail)"
      return "$precheck_rc"
    fi
    tartci_precheck_overlap_clear
  fi
  if [ "${TARTCI_RUNTIME_MEASURE:-0}" = 1 ]; then
    logdir="$MACOS_LOGROOT/$vm"
    # The log directory is not where the clone grows: judge it on its own
    # volume with the small log floor, never the 25 GiB VM floor.
    local logdir_rc=0
    tartci_prepare_and_check_disk_root_observed "$logdir" "" "" tart-macos \
      "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" "$RUNNER_NAME" \
      TARTCI_LOG_DISK_FREE_FLOOR_GB 2 || logdir_rc=$?
    if [ "$logdir_rc" -ne 0 ]; then
      disk_refusal_visible "$i" "$logdir_rc" log
      return "$logdir_rc"
    fi
  fi
  local floor_rc=0
  # The VM floor applies to the volume the clone lives on (the Tart store).
  tartci_check_macos_disk_floor_with_cleanup_once "$TART_HOME" \
    "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" "$RUNNER_NAME" || floor_rc=$?
  if [ "$floor_rc" -ne 0 ]; then
    disk_refusal_visible "$i" "$floor_rc" tart_store
    # shellcheck disable=SC2034 # read by tartci_vm_dhcp_cancel (vm-dhcp.lib.sh)
    VM_DHCP_PROBE_BLOCKED_BY="$(tartci_vm_dhcp_refusal_reason "${TARTCI_LAST_DISK_ADMISSION_ATTEMPT_JSON:-}")"
    return "$floor_rc"
  fi
  local cache_rc=0
  tartci_prepare_and_check_disk_root_observed "$CACHE_ROOT" "" "" tart-macos \
    "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" "$RUNNER_NAME" \
    TARTCI_LOG_DISK_FREE_FLOOR_GB 2 || cache_rc=$?
  if [ "$cache_rc" -ne 0 ]; then
    disk_refusal_visible "$i" "$cache_rc" cache
    return "$cache_rc"
  fi
  CLEANED_UP=0
  CURRENT_REGISTERED_RUNNER=""
  CURRENT_RUN_ID=""
  CURRENT_JOB_ID=""
  CURRENT_WORKFLOW_NAME=""
  CURRENT_JOB_CAPTURE_STATUS="not-attempted"
  CURRENT_JOB_RECEIPT=""
  CURRENT_JOB_SCAN_SPENT=0
  CURRENT_JOB_SCAN_FAILURES=0
  CURRENT_JOB_SCAN_NEXT_AT=0
  CURRENT_CANCEL_DISCOVERY_SCAN_SPENT=0
  CURRENT_CANCEL_REVALIDATION_SCAN_SPENT=0
  CURRENT_CANCEL_TERMINAL_SCAN_SPENT=0
  CURRENT_ASSIGNMENT_QUARANTINE="none"
  CURRENT_LABELS="$selected_labels"
  lease_priority="$(tartci_vm_lease_priority "$selected_labels")"
  # A parked warm VM (opt-in, warm-vm.lib.sh) replaces the lease, clone and
  # boot below: its memory-only lease is upgraded to this class's core lease
  # in place, and the admission check and JIT mint that follow run exactly as
  # for a cold VM. 75 means the upgrade was denied and the VM stays parked;
  # any other failure has discarded it and the cold path boots instead.
  if [ -n "$WARM_VM" ]; then
    local handoff_rc=0
    tartci_warm_handoff "$i" "$selected_labels" "$lease_priority" "$selected_runner_api_root" \
      || handoff_rc=$?
    if [ "$handoff_rc" -eq 75 ]; then
      LAST_RUN_LEASE_DENIED=1
      [ -n "$SERVING_BLOCKED_SINCE" ] \
        || SERVING_BLOCKED_SINCE="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
      tartci_vm_dhcp_cancel "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" warm_lease_denied \
        "$(tartci_vm_dhcp_refusal_reason "${TARTCI_LAST_VM_LEASE_DENIAL:-}")"
      heartbeat vm-lease-denied
      return 75
    fi
    if [ "$handoff_rc" -eq 0 ]; then
      vm="$CURRENT_VM"
      tartci_lifecycle_mark warm
      # No clone or boot to overlap with; start the boundary proofs now so the
      # boundary consumes them exactly as for a cold VM.
      tartci_boundary_proof_start "$vm" "$selected_labels" "$selected_group_id"
    fi
  fi
  if [ -z "$CURRENT_VM" ]; then
    # Opt-in: re-ask the pre-mint question live right before the clone, after
    # the admission precheck above has spent its time, so demand that another
    # lane or host took meanwhile costs a scan instead of a clone, a boot and
    # a discard. Fail-open; see tartci_assignment_v2_pre_clone_skip.
    if tartci_assignment_v2_pre_clone_check_enabled \
       && tartci_assignment_v2_pre_clone_skip "$selected_tier" "$selected_labels"; then
      PRE_CLONE_DEMAND_GONE=1
      tartci_vm_dhcp_cancel "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" demand_gone
      note "[$i] selected class demand is gone or a preferred class is waiting (${ASSIGNMENT_V2_PRE_MINT_BLOCKER}) — not cloning"
      return 75
    fi
    STUCK_REGISTRATION_NAME=""
    reclaim_runner_name "$vm" "$selected_runner_api_root"
    if [ "$STUCK_REGISTRATION_NAME" = "$vm" ]; then
      # The old name is held by an undeletable busy registration; boot under a
      # fresh one so the lane serves jobs again.
      vm="$(ephemeral_boot_name "$i")-$(date +%s)"
      STUCK_REGISTRATION_NAME=""
      note "booting under fresh runner name $vm"
    fi
    sweep_lane_ghost_runners "$selected_runner_api_root" "$vm"
    lease_rc=0
    boot_vm_to_ssh "$i" "$vm" "$selected_labels" "$lease_priority" "$logdir" booting \
      "$selected_group_id" || lease_rc=$?
    if [ "$lease_rc" -ne 0 ] && [ "$BOOT_LEASE_DENIED" = 1 ]; then
      LAST_RUN_LEASE_DENIED=1
      # The only loop path that reaches work and then fails before any heartbeat.
      # Without this the supervisor is silent while healthy, and a checker that
      # can only see heartbeat age has no choice but to call it stale.
      [ -n "$SERVING_BLOCKED_SINCE" ] \
        || SERVING_BLOCKED_SINCE="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
      tartci_vm_dhcp_cancel "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" lease_denied \
        "$(tartci_vm_dhcp_refusal_reason "${TARTCI_LAST_VM_LEASE_DENIAL:-}")"
      heartbeat vm-lease-denied
      tartci_warm_note_lease_denial
      return "$lease_rc"
    fi
    if [ "$lease_rc" -ne 0 ]; then
      tartci_vm_dhcp_cancel "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" pre_clone_error
      return "$lease_rc"
    fi
  fi
  if ! verify_cft_mount; then
    note "[$i] Chrome for Testing tree changed before warm handoff or preflight — discarding unregistered VM"
    event cft_digest_failed "phase=handoff unregistered=true"
    runtime_emit_complete fail cft_digest_failed 1 "" "$logdir"
    discard_current_vm
    tartci_release_vm_lease
    return 1
  fi
  ip="$CURRENT_IP"
  t_booted="$(now_epoch)"
  if [ "$ASSIGNMENT_MODE" != event-class-v2 ] && higher_priority_demand "$selected_tier"; then
    note "[$i] higher-priority workflow demand appeared during boot — discarding unregistered tier-$selected_tier VM"
    event yielded_to_workflow_tier "selected_tier=$selected_tier labels=$selected_labels"
    discard_current_vm
    tartci_release_vm_lease
    CURRENT_LABELS="$LABELS"
    return 75
  fi
  # Opt-in ([guest_network] dns_servers); fail-open. Before the runner exists,
  # so every download the job makes resolves through the configured resolvers.
  tartci_apply_guest_dns "$ip"
  heartbeat guest-proxy-probe
  local proxy_rc=0
  tartci_guest_proxy_prepare "$ip" "$GUEST_HTTP_PROXY_CONFIGURED" || proxy_rc=$?
  if [ "$proxy_rc" -ne 0 ]; then
    if [ "$proxy_rc" -eq 2 ]; then
      note "[$i] guest stopped answering ssh before the proxy probe — discarding unregistered VM"
      runtime_emit_complete fail guest_probe_ssh_failed 1 "" "$logdir"
    else
      note "[$i] guest cannot reach GitHub through the host relay — discarding unregistered VM"
      runtime_emit_complete fail guest_proxy_unreachable 1 "" "$logdir"
    fi
    discard_current_vm
    tartci_release_vm_lease
    return 1
  fi
  heartbeat ensuring-runner
  event runner_version "required=$RUNNER_VERSION"
  if ! ensure_runner_version "$ip"; then
    note "[$i] Actions Runner v$RUNNER_VERSION install/verification failed — discarding unregistered VM"
    event runner_version_failed "required=$RUNNER_VERSION"
    runtime_emit_complete fail runner_install_failed 1 "" "$logdir"
    discard_current_vm
    tartci_release_vm_lease
    return 1
  fi

  heartbeat aqua-preflight
  event aqua_preflight "uid=501 vm=$vm"
  if ! install_and_preflight_aqua_runner "$ip" "$vm"; then
    event aqua_preflight_failed "uid=501 unregistered=true"
    runtime_emit_complete fail aqua_preflight_failed 1 "" "$logdir"
    discard_current_vm
    tartci_release_vm_lease
    return 1
  fi

  if [ -n "$CHROME_MOUNT_ARG" ]; then
    heartbeat chrome-preflight
    if ! install_and_preflight_chrome "$ip"; then
      note "[$i] governed read-only Google Chrome mount failed preflight — discarding unregistered VM"
      event chrome_preflight_failed "unregistered=true"
      runtime_emit_complete fail chrome_preflight_failed 1 "" "$logdir"
      discard_current_vm
      tartci_release_vm_lease
      return 1
    fi
  fi

  if [ -n "$CFT_MOUNT_ARG" ]; then
    heartbeat cft-preflight
    if ! install_and_preflight_cft "$ip"; then
      note "[$i] governed read-only Chrome for Testing mount failed preflight — discarding unregistered VM"
      event cft_preflight_failed "unregistered=true"
      runtime_emit_complete fail cft_preflight_failed 1 "" "$logdir"
      discard_current_vm
      tartci_release_vm_lease
      return 1
    fi
  fi

  if tartci_admission_clean_enabled; then
    local admission_json="" admission_rc=0
    heartbeat admission-check
    if tartci_boundary_proof_take_admission; then
      admission_json="$BOUNDARY_ADMISSION_JSON"
      admission_rc="$BOUNDARY_ADMISSION_RC"
      event admission_check "repo=$REPO labels=$selected_labels source=parallel age=${BOUNDARY_ADMISSION_AGE}s"
    else
      event admission_check "repo=$REPO labels=$selected_labels source=boundary"
      if admission_json="$(tartci_admission_clean_macos "$REPO" "$selected_labels")"; then
        admission_rc=0
      else
        admission_rc=$?
      fi
    fi
    [ -z "$admission_json" ] \
      || printf '%s\n' "$admission_json" >"$STATE_DIR/$vm.admission-clean.json"
    tartci_admission_contention_event "$admission_json" boundary
    tartci_admission_reuse_event "$admission_json" boundary
    # The boundary has its answer, from whichever source; an unconsumed
    # parallel refusal must not open the overlap backoff after an admit.
    # shellcheck disable=SC2034 # read by tartci_precheck_overlap_note_unconsumed
    PRECHECK_OVERLAP_NOTED=1
    if [ "$admission_rc" -ne 0 ]; then
      local admission_detail
      admission_detail="$(tartci_admission_clean_detail "$admission_json")" \
        || admission_detail="reason=unreadable"
      heartbeat "$([ "$admission_rc" -eq 3 ] && printf admission-deferred || printf admission-error)"
      event "$([ "$admission_rc" -eq 3 ] && printf admission_deferred || printf admission_error)" \
        "rc=$admission_rc unregistered=true $admission_detail"
      [ "${PRECHECK_OVERLAP_RUN:-0}" != 1 ] || tartci_precheck_overlap_note_refusal "$admission_rc" boundary
      note "[$i] Shipyard admission $([ "$admission_rc" -eq 3 ] && printf deferred || printf failed) at the JIT boundary — discarding unregistered VM and backing off ($admission_detail)"
      if discard_current_vm; then
        tartci_release_unused_macos_slot
        tartci_release_vm_lease
      fi
      return "$admission_rc"
    fi
  fi

  access_error="$STATE_DIR/$vm.repository-access-error"
  access_rc=0
  if tartci_boundary_proof_take_access "$access_error"; then
    access_json="$BOUNDARY_ACCESS_JSON"
    access_rc="$BOUNDARY_ACCESS_RC"
  elif access_json="$(SHIPYARD_GH_APP_REPO="$REPO" GH_REPO="$REPO" \
      python3 "$TARTCI_ROOT/scripts/runner_group_repository_access.py" \
      --repo "$REPO" --runner-group-id "$selected_group_id" \
      --gh-cli "$JIT_GH_CLI" 2>"$access_error")"; then
    access_rc=0
  else
    access_rc=$?
  fi
  tartci_boundary_proof_abandon
  # A proof that could not be answered (a GitHub call that timed out, a 5xx)
  # is not a denial, and the VM is already booted: ask once more before
  # throwing it away. A denial is never retried. On m1 on 2026-09-27 eight
  # booted forge VMs were discarded in a day on a single 20-second timeout.
  # A rate limit is not retried at once: another call spends the same exhausted
  # quota. It backs off below instead.
  if [ "$access_rc" -ne 0 ] && ! tartci_repository_access_denied "$access_rc" "$access_error" \
     && ! tartci_github_rate_limited "$access_error"; then
    event jit_repository_access_retry \
      "repo=$REPO group=$selected_group_id rc=$access_rc $(tartci_repository_access_reason "$access_error")"
    if access_json="$(SHIPYARD_GH_APP_REPO="$REPO" GH_REPO="$REPO" \
        python3 "$TARTCI_ROOT/scripts/runner_group_repository_access.py" \
        --repo "$REPO" --runner-group-id "$selected_group_id" \
        --gh-cli "$JIT_GH_CLI" 2>"$access_error")"; then
      access_rc=0
    else
      access_rc=$?
    fi
  fi
  [ -z "$access_json" ] \
    || printf '%s\n' "$access_json" >"$STATE_DIR/$vm.repository-access.json"
  if [ "$access_rc" -ne 0 ]; then
    if tartci_repository_access_denied "$access_rc" "$access_error"; then
      # rc 3 is the precheck's own policy verdict (runner-group boundary), the
      # only cause the lane may later re-read; an HTTP 401/403/404 stays manual.
      access_cause=credential
      [ "$access_rc" -eq 3 ] && access_cause=repository_access
      record_jit_admission_denied "$selected_group_id" "$selected_labels" \
        "repository access denied before JIT registration; inspect $access_error" \
        "$access_cause"
      event jit_repository_access_denied \
        "repo=$REPO group=$selected_group_id labels=$selected_labels"
    elif tartci_github_rate_limited "$access_error"; then
      record_github_rate_limited "$access_error"
      event jit_github_rate_limited \
        "repo=$REPO group=$selected_group_id stage=repository_access backoff=${GITHUB_RATE_LIMIT_SECS}s"
    else
      # Every discard of a booted VM names its cause in the event log.
      event jit_repository_access_error \
        "repo=$REPO group=$selected_group_id rc=$access_rc $(tartci_repository_access_reason "$access_error")"
    fi
    note "[$i] runner group cannot prove repository access — refusing JIT registration and discarding VM"
    discard_current_vm
    tartci_release_vm_lease
    return "$access_rc"
  fi
  rm -f "$access_error"

  heartbeat minting-jit
  if ! tartci_pool_lock_acquire; then
    note "[$i] pool transition busy before JIT mint — discarding unassigned VM"
    discard_current_vm
    tartci_release_vm_lease
    return 75
  fi
  if [ "$ASSIGNMENT_MODE" = event-class-v2 ] \
     && ! tartci_assignment_v2_pre_mint_admit "$selected_tier"; then
    retarget_after_pre_mint_denial "$i" "$selected_group_id" || return 75
  fi
  # Re-check emergency admission at the last possible boundary.
  if ! tartci_pool_admission_open; then
    tartci_pool_lock_release
    note "[$i] pool $(tartci_pool_read_state) after repository-access proof — discarding unassigned VM"
    discard_current_vm
    tartci_release_vm_lease
    return 75
  fi
  event mint_jit "labels=$selected_labels tier=$selected_tier"
  tartci_lifecycle_mark minted
  # Claim the exact per-boot registration name before minting. Cleanup can then
  # reclaim it even when a signal lands immediately after GitHub creates it.
  CURRENT_REGISTERED_RUNNER="$vm"
  IFS=',' read -r -a labels_split <<< "$selected_labels"
  for l in ${labels_split[@]+"${labels_split[@]}"}; do label_args+=(-f "labels[]=$l"); done
  local jit_error="$STATE_DIR/$vm.jit-error"
  jit="$(SHIPYARD_GH_APP_REPO="$REPO" GH_REPO="$REPO" \
        "$JIT_GH_CLI" api -X POST "$selected_runner_api_root/generate-jitconfig" \
        -f "name=$vm" -F "runner_group_id=$selected_group_id" ${label_args[@]+"${label_args[@]}"} \
        --jq '.encoded_jit_config' 2>"$jit_error")" || {
    tartci_pool_lock_release
    if tartci_github_rate_limited "$jit_error"; then
      record_github_rate_limited "$jit_error"
      event jit_github_rate_limited \
        "repo=$REPO group=$selected_group_id stage=mint backoff=${GITHUB_RATE_LIMIT_SECS}s"
      note "[$i] GitHub rate limit at JIT mint — backing off ${GITHUB_RATE_LIMIT_SECS}s, no denial recorded"
    elif tartci_github_auth_rejected "$jit_error"; then
      record_jit_admission_denied "$selected_group_id" "$selected_labels" \
        "GitHub rejected JIT registration; inspect $jit_error and change the explicit JIT auth route before retrying"
      event jit_admission_denied "repo=$REPO group=$selected_group_id gh_cli=$JIT_GH_CLI"
      note "[$i] JIT admission denied — blocking this exact auth/runner contract before another VM boots"
    fi
    note "[$i] JIT config mint failed — discarding VM"
    cleanup
    return 1
  }
  rm -f "$jit_error"
  clear_github_rate_limited
  clear_jit_admission_denied "$selected_group_id" "$selected_labels"
  if [ -z "$jit" ]; then
    tartci_pool_lock_release
    note "[$i] empty JIT config — discarding VM"
    cleanup
    return 1
  fi
  note "[$i] vm $vm up at $ip — launching JIT runner (idle_timeout=${IDLE_TIMEOUT}s idle_retarget=${ASSIGNMENT_V2_IDLE_RETARGET_SECS}s job_timeout=${JOB_TIMEOUT}s)"
  event boot_ok "ip=$ip"
  heartbeat idle-wait

  run_runner_until_done "$vm" "$ip" "$jit" "$selected_tier" || rc=$?
  tartci_pool_lock_release
  # Connected or not, recorded while the log is fresh; a trip drains the host
  # only after this VM is gone (tartci_runner_breaker_after_run).
  tartci_runner_breaker_listener_done "$vm" "$STATE_DIR/$vm.actions-runner.log"
  # The guest is the only witness to a tool the runner could not start; read
  # it before the VM is discarded. Bounded, and silent when there is nothing.
  tartci_capture_guest_spawn_errors "$vm" "$ip"
  t_runner_done="$(now_epoch)"
  if [ "$rc" -eq "$IDLE_RETARGET_RC" ]; then
    # The cached selection is what booted this class; a fresh live selection
    # is what lets the next pass serve the class that is actually waiting.
    tartci_assignment_v2_invalidate_selection
    note "[$i] idle tier-$selected_tier runner retargeted — discarding it so this slot can serve the waiting class"
  elif [ "$rc" -ne 0 ]; then note "[$i] runner exited non-zero rc=$rc — VM will be discarded"; fi

  note "[$i] discarding ephemeral VM $vm"
  event teardown "rc=$rc"
  if tartci_debug_hold_current_vm; then
    :
  elif ! discard_current_vm; then
    note "[$i] teardown ownership could not be proved — capacity stays held (pending-delete when the guardian is terminal, fail-closed restart otherwise)"
    return 75
  fi
  tartci_release_vm_lease
  t_done="$(now_epoch)"
  tartci_lifecycle_emit "$t_start" "$t_runner_done" "$t_done" "$rc"
  if [ "${TARTCI_RUNTIME_MEASURE:-0}" = 1 ]; then
    {
      printf 'phase\tseconds\n'
      printf 'boot_to_ssh\t%s\n' "$(elapsed "$t_start" "$t_booted")"
      printf 'runner_process\t%s\n' "$(elapsed "$t_booted" "$t_runner_done")"
      printf 'cleanup\t%s\n' "$(elapsed "$t_runner_done" "$t_done")"
      tartci_lifecycle_tsv_rows "$t_start" "$t_runner_done" "$t_done"
      printf 'total\t%s\n' "$(elapsed "$t_start" "$t_done")"
    } >"$logdir/timing.tsv"
    if [ "$rc" -eq 0 ]; then
      runtime_emit_complete pass unknown 0 "$logdir/timing.tsv" "$logdir"
    elif [ "$rc" -eq 124 ]; then
      runtime_emit_complete fail runner_timeout "$rc" "$logdir/timing.tsv" "$logdir"
    elif [ "$rc" -eq "$IDLE_RETARGET_RC" ]; then
      runtime_emit_complete fail idle_retarget "$rc" "$logdir/timing.tsv" "$logdir"
    else
      runtime_emit_complete fail source_failure "$rc" "$logdir/timing.tsv" "$logdir"
    fi
  fi
  CURRENT_RUN_ID=""
  CURRENT_JOB_ID=""
  CURRENT_WORKFLOW_NAME=""
  CURRENT_LABELS="$LABELS"
  reclaim_runner_name "$vm" "$selected_runner_api_root"
  CURRENT_REGISTERED_RUNNER=""
  CURRENT_RUNNER_API_ROOT="$RUNNER_API_ROOT"
  heartbeat stopped
  CLEANED_UP=1
  return 0
}

i=0
# One-shot: set after this lane serves a merge-group job, or any job on a lane
# with refresh_after_every_serve (refresh_after_serve).
SCAN_REFRESH_NEXT=0
# The served job's run id and class label, for that refresh (--priority-run).
SCAN_REFRESH_RUN=""
SCAN_REFRESH_CLASS=""
[ "$PRINT_QUEUE" = 1 ] && { print_queued_work; exit 0; }
[ "$PRINT_SELECTION" = 1 ] && { select_work | tr '|' '\t'; exit 0; }
[ "$PRINT_ASSIGNMENT_PARITY" = 1 ] && {
  [ "$ASSIGNMENT_MODE" != legacy ] \
    || die "--print-assignment-parity requires TARTCI_RUNNER_ASSIGNMENT_MODE=observe or event-class-v2"
  tartci_assignment_v2_parity
  exit 0
}
[ -n "$PRINT_PRE_MINT_SELECTION" ] && {
  if tartci_assignment_v2_pre_mint_admit "$PRINT_PRE_MINT_SELECTION"; then printf '1\n'
  else printf '0\n'; printf '%s\n' "$ASSIGNMENT_V2_PRE_MINT_BLOCKER" >&2; fi
  exit 0
}
[ -n "$PRINT_PRE_MINT_RETARGET" ] && {
  # The pre-mint decision for a VM booted for this tier: "keep" when its class
  # still admits, the tier it would be retargeted to, or "discard".
  if tartci_assignment_v2_pre_mint_admit "$PRINT_PRE_MINT_RETARGET"; then printf 'keep\n'
  elif tier="$(tartci_assignment_v2_pre_mint_retarget)"; then
    printf '%s\n' "$tier"
  else printf 'discard\n'; fi
  exit 0
}
[ -n "$PRINT_PRE_CLONE_SELECTION" ] && {
  # The pre-clone decision as a safe preflight, independent of the opt-in knob:
  # 1 means the lane would clone for this tier now, 0 means it would not.
  if tartci_assignment_v2_pre_clone_skip "$PRINT_PRE_CLONE_SELECTION"; then printf '0\n'
    printf '%s\n' "$ASSIGNMENT_V2_PRE_MINT_BLOCKER" >&2
  else printf '1\n'; fi
  exit 0
}
[ -n "$PRINT_IDLE_RETARGET" ] && {
  # The same decision the idle-wait loop makes, minus its interval gating: 1
  # means an idle runner of this tier would be discarded to serve another
  # class, 0 means it would be held. With the knob off it is 0 and makes no
  # GitHub call, which is the control every enabled-path test compares against.
  if [ "$ASSIGNMENT_V2_IDLE_RETARGET_SECS" -gt 0 ] \
     && tartci_assignment_v2_idle_retarget "$PRINT_IDLE_RETARGET" "$ASSIGNMENT_V2_IDLE_RETARGET_SECS"; then
    printf '1\n'
  else
    printf '0\n'
  fi
  exit 0
}
[ -n "$PRINT_FALLBACK_DECISION" ] && {
  # The decision a selection pass would make for this zero-based tier's young
  # demand: `grant`, `hold` or `unknown`, then its detail. Off prints `off`
  # and makes no GitHub or SSH call.
  tartci_fallback_decision_for_tier "$PRINT_FALLBACK_DECISION"
  exit 0
}
[ -n "$PRINT_HIGHER_PRIORITY" ] && {
  if higher_priority_demand "$PRINT_HIGHER_PRIORITY"; then printf '1\n'; else printf '0\n'; fi
  exit 0
}
# The slot-count helpers (macos-vm-cap.lib.sh) load below, after this hook;
# last_slot_yield needs them here too.
# shellcheck source=providers/tart-macos/macos-vm-cap.lib.sh
[ "$PRINT_PRIORITY" = 1 ] && { source "${BASH_SOURCE[0]%/*}/macos-vm-cap.lib.sh"; priority_demand; exit 0; }
[ "$PRINT_YIELD_BOUND" = 1 ] && {
  selection="$(select_work)"
  IFS='|' read -r _ selected_labels _ <<< "$selection"
  yield_bound_reached "$selected_labels"
  exit 0
}
[ "$PRINT_CLAIM_DELAY" = 1 ] && {
  # Preflight: the class selected now is the one the delay must still see.
  if [ "$(tartci_claim_delay_seconds)" -gt 0 ]; then
    selection="$(select_work)"
    IFS='|' read -r q selected_labels selected_tier <<< "$selection"
    claim_delay_gate "$selected_labels" "$selected_tier" "$q"
  else
    claim_delay_gate
  fi
  exit 0
}
[ "$PRINT_HOST_HEALTH" = 1 ] && { tartci_host_health_yield; exit 0; }
[ "$PRINT_STORAGE_HEALTH" = 1 ] && { tartci_storage_health_check "$TART_HOME"; exit $?; }
trap 'handle_supervisor_signal' INT TERM
trap 'cleanup' EXIT
tartci_validate_admission_clean_config "$REPO" "$LABELS" \
  || die "invalid required Shipyard admission-clean configuration"
tartci_boundary_proof_validate \
  || die "invalid parallel boundary-proof configuration"
tartci_precheck_overlap_validate \
  || die "invalid admission precheck overlap configuration"
tartci_job_claim_validate || die "invalid job-claim configuration"
tartci_vm_dhcp_validate || die "invalid VM DHCP breaker configuration"
tartci_runner_breaker_validate || die "invalid runner breaker configuration"
tartci_lease_fit_validate || die "invalid lease-fit configuration"
tartci_heartbeat_keepalive_validate || die "invalid heartbeat keepalive configuration"

# Part F — host-wide macOS VM cap (live, GUI-adjustable) + cross-lane mutex.
# shellcheck source=providers/tart-macos/macos-vm-cap.lib.sh
source "${BASH_SOURCE[0]%/*}/macos-vm-cap.lib.sh"
# Warm pre-booted VM (opt-in, TARTCI_WARM_VM=1; off by default).
# shellcheck source=providers/tart-macos/warm-vm.lib.sh
source "${BASH_SOURCE[0]%/*}/warm-vm.lib.sh"
tartci_warm_configure

if [ "$LOOP" = 1 ]; then
  note "ephemeral macOS runner LOOP; golden=$GOLDEN labels=$LABELS workflows=$WORKFLOW_DISPLAY tiers=${TIER_LABELS_CONFIG:-<off>} assignment_mode=$ASSIGNMENT_MODE assignment_v2_base=${ASSIGNMENT_V2_BASE_LABELS:-<off>} tier_order=${ASSIGNMENT_V2_TIER_ORDER:-<configured>} cap=$CAP yield_to=${YIELD_WORKFLOW:-<off>} yield_max_wait=${YIELD_MAX_WAIT}s claim_delay=${CLAIM_DELAY}s host_vitals_yield=${TARTCI_HOST_VITALS_YIELD:-<off>}"
  # Scan-blindness self-heal: `queued_work` prints `ERR` (not a count) when the gh queue scan fails.
  # Treating that as 0 silently idles the supervisor while jobs pile up (the observed multi-hour
  # wedge). Count consecutive blind polls; after ~this many seconds of continuous blindness,
  # self-restart so launchd (KeepAlive) respawns a fresh process with fresh gh auth — the exact
  # manual recovery, automated. A blip self-heals on the next successful poll (blind resets to 0).
  blind=0
  BLIND_MAX="${TARTCI_SCAN_BLIND_MAX:-$(( (180 + POLL - 1) / POLL ))}"
  # The restart remedy is bounded. It survives the restart it triggers, so it
  # must live on disk rather than in this process.
  BLIND_RESTART_MAX="${TARTCI_SCAN_BLIND_RESTART_MAX:-3}"
  BLIND_RESTART_FILE="$STATE_DIR/$RUNNER_NAME.scan-blind-restarts"
  BLIND_ESCALATION_FILE="$STATE_DIR/$RUNNER_NAME.scan-blind-escalated"
  # Starts launchd timer jobs if launchd stops starting them (interval-guard.lib.sh).
  tartci_interval_guard_start
  # The proof that this lane's loop started: self-update verify and the
  # watchdog's crash-loop signature (lane_crash_loop.py) read it.
  event supervisor_start "pid=$$ runner=$RUNNER_NAME"
  tartci_lane_claim
  tartci_publish_startup_macos_cap || note "could not publish macOS startup cap"
  heartbeat loop
  while true; do
    if [ -n "$CURRENT_VM" ]; then
      # Only a pending-delete VM can survive to the loop top (anything else
      # exits below). Reconcile it before any new admission; while it is
      # pending, this lane's lease and reservation keep the capacity occupied.
      pending_rc=0
      reconcile_pending_delete || pending_rc=$?
      if [ "$pending_rc" -eq 2 ]; then
        event teardown_restart "vm=$CURRENT_VM rc=75 pending_delete_attempts=$PENDING_DELETE_ATTEMPTS"
        exit 75
      fi
      if [ "$pending_rc" -ne 0 ]; then
        heartbeat teardown-pending
        sleep "$PENDING_DELETE_RETRY_SECS"
        continue
      fi
      heartbeat loop
    fi
    # Step aside, between jobs, when this supervisor is no longer the lane's:
    # its parent (the TartCI Launcher, or launchd) has exited, so a
    # replacement is coming, or the lane's claim names another supervisor.
    # Two supervisors on one lane double-book its VM slot, and one cut off
    # from the launcher loses its Removable Volumes grant, so its store probes
    # hang and it yields forever (m5studio slot2, 2026-10-22, about 2 h).
    if [ -z "$CURRENT_VM" ]; then
      step_aside=""
      if tartci_supervisor_orphaned; then
        step_aside="parent $PPID exited"
      elif tartci_lane_superseded; then
        step_aside="another supervisor holds the lane"
      fi
      if [ -n "$step_aside" ]; then
        [ -n "${CURRENT_RESV:-}" ] && rm -f "$CURRENT_RESV" 2>/dev/null
        CURRENT_RESV=""
        event supervisor_step_aside "$step_aside; released the lane"
        note "stepping aside ($step_aside) so the lane has one supervisor"
        exit 0
      fi
      tartci_event_log_rotate
    fi
    # Prove the Tart store is usable before reconciling a parked warm VM. Warm
    # expiry/teardown can mutate the store, so it must not run while the
    # storage gate is degraded or quarantined. A pending delete from an
    # already-active VM was reconciled above and remains the only exception.
    if ! tartci_storage_health_check "$TART_HOME"; then
      tartci_slot_priority_withdraw
      sleep "$POLL"
      continue
    fi
    # A parked warm VM expires, yields or follows the pool after storage is
    # proven healthy. A warm teardown that did not complete is now CURRENT_VM,
    # which the block above reconciles (pending delete) or exits on, on the
    # next pass.
    tartci_warm_tick || true
    [ -z "$CURRENT_VM" ] || continue
    # `tartci host mode home|away|auto`, re-read every poll: away makes every
    # lane overflow-only (host-mode.lib.sh).
    ! declare -F tartci_host_mode_apply >/dev/null || tartci_host_mode_apply
    if ! tartci_pool_admission_open; then
      tartci_slot_priority_withdraw
      note "pool $(tartci_pool_read_state) — no new macOS admission; waiting ${POLL}s"
      heartbeat draining
      # A drain the runner breaker made lifts itself for one probe VM once its
      # cooldown is over; any other drain is left alone.
      ! declare -F tartci_runner_breaker_tick >/dev/null || tartci_runner_breaker_tick
      sleep "$POLL"
      continue
    fi
    heartbeat loop
    # A lane whose VM lease cannot be granted right now (or ever) has nothing
    # to boot, so it neither scans the queue nor asks Shipyard. Local and
    # read-only; fails open. See providers/tart-macos/lease-fit.lib.sh.
    if ! tartci_lease_fit_gate; then
      # A lane whose acquire was denied is still waiting for exactly this
      # capacity: keep its ranked waiter alive (bounded; no-op when off).
      tartci_vm_lease_waiter_hold
      LEASE_WAIT_SELECTION=""
      # Fair share: a lane held off by the lease budget never scans, so its
      # clock could never start; one throttled scan starts it. A starved lane
      # then stays visible to other repositories.
      fair_share_demand_probe
      tartci_fair_share_wait "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" tart-macos-vm tart-macos
      # Waiting for lease capacity it still wants the next slot: scan for the
      # job it wants one for, then write or refresh its slot priority intent. A
      # lease that never fits withdraws it.
      slot_priority_wait_scan
      tartci_slot_priority_lease_wait
      sleep "$POLL"
      continue
    fi
    # The next lease wait is a new one: it scans at once.
    SLOT_WAIT_SCAN_AT=0
    # The scan can outlast the heartbeat staleness window; keep this lane's
    # current phase fresh until the next heartbeat (heartbeat-keepalive.lib.sh).
    tartci_heartbeat_keepalive_start
    if [ "$SCAN_REFRESH_NEXT" = 1 ]; then
      SCAN_REFRESH_NEXT=0
      selection="$(SCAN_PRIORITY_RUN="$SCAN_REFRESH_RUN" next_selection 1)"
      event scan_refresh_after_serve "served_class=$SCAN_REFRESH_CLASS run_id=${SCAN_REFRESH_RUN:-unknown} selection=$selection"
    else
      selection="$(next_selection 0)"
    fi
    selection="$(select_work_with_capacity_fallback "$selection")"
    IFS='|' read -r q selected_labels selected_tier <<< "$selection"
    if printf '%s' "$q" | grep -qxE '[1-9][0-9]*'; then
      selected_group_id="$(runner_group_id_for_tier "$selected_tier")" || selected_group_id=""
      if [ -z "$selected_group_id" ]; then
        q=ERR
      elif jit_admission_denied "$selected_group_id" "$selected_labels"; then
        note "JIT admission remains blocked for repository=$REPO group=$selected_group_id class=$selected_labels — no VM will boot; inspect $JIT_DENIAL_FILE"
        tartci_slot_priority_withdraw
        heartbeat jit-admission-denied
        sleep "$POLL"
        continue
      fi
    fi
    cap="$(tartci_effective_cap)"; r="$(running_macos_vms)"
    if [ "$r" = unknown ]; then
      event inventory_unknown "reservations=$(tartci_active_reservations) cap=$cap"
    fi
    # Blind-aware: a non-numeric `q` (ERR) means the gh queue scan FAILED — do NOT treat it as an
    # empty queue. Count consecutive blind polls; after a sustained window, self-restart for fresh
    # gh auth (the supervisor is idle at the loop top — run_one blocks — so cleanup discards no live
    # VM). Any successful poll resets the counter, so a transient blip costs nothing.
    if ! printf '%s' "$q" | grep -qxE '[0-9]+'; then
      tartci_slot_priority_withdraw
      blind=$((blind + 1))
      scan_detail="$(scan_last_error)"
      # Report WHAT was observed. The old text named `gh`, a component this code
      # never observed failing, and sent every reader to audit a healthy CLI.
      note "SCAN BLIND ${blind}/${BLIND_MAX} — queue scan failed: ${scan_detail:-no diagnostic captured} — NOT idling as empty (running_macos_vms=$r/$cap)"
      event scan_blind "consecutive=$blind running=$r/$cap detail=${scan_detail:-no diagnostic captured}"
      heartbeat scan_blind
      if [ "$blind" -ge "$BLIND_MAX" ]; then
        blind_restarts="$(read_blind_restarts)"
        if [ "$blind_restarts" -ge "$BLIND_RESTART_MAX" ]; then
          # Restarting buys a fresh process. Causes that a fresh process cannot
          # clear (a broken interpreter, a revoked credential, an API change)
          # are unaffected, so repeating it forever hides a stuck host behind a
          # log that looks like it is recovering. Stay up and fail-closed — the
          # lane must still recover by itself when the cause clears — but stop
          # pretending a remedy is being applied, and make it visible.
          # Escalate loudly, then throttle: the condition is re-evaluated every
          # poll, and an alert repeated every ${POLL}s is one a human filters out.
          if ! blind_escalation_is_fresh; then
          note "SCAN BLIND UNRESOLVED after $blind_restarts supervisor restarts — restarting again will not help. Last diagnostic: ${scan_detail:-none captured}. This host is serving NOTHING for this lane; a human needs to look. Details: $SCAN_ERROR_FILE"
          event scan_blind_escalated \
            "restarts=$blind_restarts seconds=$((blind * POLL)) detail=${scan_detail:-no diagnostic captured}"
          heartbeat scan_blind_escalated
          write_blind_escalation "$blind_restarts" "$scan_detail"
          fi
          sleep "$POLL"; continue
        fi
        note "SCAN BLIND ~$((blind * POLL))s — restarting the supervisor (attempt $((blind_restarts + 1))/$BLIND_RESTART_MAX; launchd KeepAlive respawns)"
        event scan_blind_restart "seconds=$((blind * POLL)) restart=$((blind_restarts + 1))/$BLIND_RESTART_MAX detail=${scan_detail:-no diagnostic captured}"
        write_blind_restarts "$((blind_restarts + 1))"
        exit 75
      fi
      sleep "$POLL"; continue
    fi
    if [ "$blind" -ne 0 ]; then
      note "scan recovered after ${blind} blind poll(s)"
      event scan_recovered "after=$blind"
    fi
    blind=0
    reset_blind_restarts
    clear_scan_error
    tartci_fair_share_demand_seen "$q" "$selected_labels" "$(fair_share_detail_file "$selected_tier")"
    if [ "$r" = unknown ]; then
      tartci_vm_lease_waiter_withdraw
      tartci_slot_priority_withdraw
      note "Tart inventory unavailable — deferring new macOS VM clones; retrying in ${POLL}s"
      [ "${q:-0}" -le 0 ] || event demand_waiting \
        "queued=$q running=unknown/$cap reason=inventory_unknown" \
        queued="$q" running=unknown cap="$cap" poll="$POLL" reason=inventory_unknown
      heartbeat inventory-unavailable
      sleep "$POLL"
      continue
    fi
    # Only probe priority demand when THIS lane actually has work — no point
    # spending a gh round-trip (and the API quota the secondary-rate-limit cares
    # about) to decide whether to yield a slot we wouldn't use anyway. Stays 0
    # when there's no work, and the feature is off entirely for the gate runner.
    p=0
    rank_selection "$q" "$selected_labels" "$selected_tier"
    if [ "${q:-0}" -gt 0 ]; then
      p="$(yield_demand)"
      fair_share_note_yield_lifted
    fi
    # Bounded yield: only consulted when we would otherwise yield to priority
    # demand, so it costs no scan on a lane with the bound off or no demand.
    yb=0
    if [ "${q:-0}" -gt 0 ] && [ "${p:-0}" -gt 0 ] && [ "$YIELD_MAX_WAIT" -gt 0 ]; then
      yb="$(yield_bound_reached "$selected_labels")"
      if [ "${yb:-0}" -gt 0 ]; then
        note "yield bound reached: $yb job(s) of class $selected_labels queued >= ${YIELD_MAX_WAIT}s while priority lane '${YIELD_WORKFLOW}' demand=$p; taking the slot"
        event yield_bound_reached "workflow=$YIELD_WORKFLOW aged=$yb bound=${YIELD_MAX_WAIT}s priority_demand=$p labels=$selected_labels"
      fi
    fi
    # Host-health yield: only worth probing when we actually have work to boot.
    # Cheap local check (no gh call), fail-open, and 0 when the feature is off.
    hh=0
    [ "${q:-0}" -gt 0 ] && hh="$(tartci_host_health_yield)"
    # A sibling supervisor's parked warm VM serves this repository's next job:
    # defer this poll and ask it to hand off, rather than boot a second VM.
    ws=0
    if [ "${q:-0}" -gt 0 ] && [ -z "$WARM_VM" ] && tartci_warm_sibling_defer; then
      ws=1
    fi
    # Claim delay (opt-in): a slower host waits, re-checks once, and backs off
    # if a faster host took the work. Only when this poll would otherwise claim,
    # and only when a faster host's free slots can take the work (see
    # claim_delay_gate). Re-read every poll so it changes without a drain.
    claim_delay_now="$(tartci_claim_delay_seconds)"
    # A slot a sibling has reserved (claimed, not yet a guest) is not free:
    # asking peers and sleeping for it would only end in a refused claim.
    slots_held="$r"
    if [ "$claim_delay_now" -gt 0 ] && [ "${q:-0}" -gt 0 ]; then
      reserved="$(tartci_count_reservations)"
      [ "${reserved:-0}" -le "$slots_held" ] || slots_held="$reserved"
    fi
    if [ "$claim_delay_now" -gt 0 ] && [ "${q:-0}" -gt 0 ] \
       && { [ "${p:-0}" -eq 0 ] || [ "${yb:-0}" -gt 0 ]; } \
       && [ "${hh:-0}" -eq 0 ] && [ "$ws" -eq 0 ] && [ "$slots_held" -lt "$cap" ]; then
      if [ "$(claim_delay_gate "$selected_labels" "$selected_tier" "$q")" = backoff ]; then
        tartci_slot_priority_withdraw
        note "claim delay ${claim_delay_now}s: queued work (class $selected_labels) was taken by another host — not claiming"
        event claim_delay_backoff "delay=${claim_delay_now}s labels=$selected_labels"
        sleep "$POLL"
        continue
      fi
    fi
    # Slot priority (opt-in, slot-priority.lib.sh): a lane about to claim a
    # free slot asks whether a higher-ranked lane on this host (a merge-group
    # job ahead of a PR-head one, then the longest-waiting job) can take it
    # now. Off, the gate returns at once and sp stays 0; shadow only logs.
    # A parked warm VM already holds its slot, so it is never ranked.
    sp=0
    if [ "${q:-0}" -gt 0 ] && { [ "${p:-0}" -eq 0 ] || [ "${yb:-0}" -gt 0 ]; } \
       && [ "${hh:-0}" -eq 0 ] && [ "$ws" -eq 0 ] && [ -z "$WARM_VM" ]; then
      tartci_slot_priority_gate "$cap" "$r" "$SLOT_RANK_LABELS" "$SLOT_RANK_TIER" || sp=1
    fi
    # PR-class yield (opt-in, pr-class-yield.lib.sh): a PR-class claim makes one
    # fresh read for the repository's queued merge-group runs and, when one is
    # queued, yields and holds the free slot for a grace period. Unset, the gate
    # returns at once and nothing is read. The merge-group tier releases a hold.
    pc=0
    if [ "$sp" -eq 0 ] && [ "${q:-0}" -gt 0 ] && { [ "${p:-0}" -eq 0 ] || [ "${yb:-0}" -gt 0 ]; } \
       && [ "${hh:-0}" -eq 0 ] && [ "$ws" -eq 0 ] && [ -z "$WARM_VM" ]; then
      tartci_pr_class_yield_gate "$selected_labels" "$selected_tier" "$cap" "$r" || pc=1
    fi
    # PR-head yield (opt-in, pr-head-yield.lib.sh): a PR-head claim waits while
    # another repository on this host has queued merge-group work and this
    # repository has none of merge-group or release class. Unset, or any
    # unknown, claims as before. No GitHub call.
    ph=0
    if [ "$sp" -eq 0 ] && [ "$pc" -eq 0 ] && [ "${q:-0}" -gt 0 ] \
       && { [ "${p:-0}" -eq 0 ] || [ "${yb:-0}" -gt 0 ]; } \
       && [ "${hh:-0}" -eq 0 ] && [ "$ws" -eq 0 ] && [ -z "$WARM_VM" ]; then
      tartci_pr_head_yield_gate "$selected_labels" || ph=1
    fi
    # Idle gate: boot only when (1) this lane has work, (2) a VM slot is free,
    # (3) no higher-priority lane is waiting/running, and (4) the host is healthy.
    # (3) is always satisfied when the priority feature is off (priority_demand
    # returns 0) and (4) when host-health yield is off (host_health_yield returns
    # 0), so this is a no-op for a runner with neither feature enabled.
    if [ "${q:-0}" -gt 0 ] && { [ "${p:-0}" -eq 0 ] || [ "${yb:-0}" -gt 0 ]; } && [ "${hh:-0}" -eq 0 ] && [ "$ws" -eq 0 ] && [ "$ph" -eq 0 ] && [ "$pc" -eq 0 ] && [ "$sp" -eq 0 ] && resv="$(tartci_warm_or_claim_slot "$cap" "$r")" && [ -n "$resv" ]; then
      CURRENT_RESV="$resv"
      # Holding a slot now; this lane no longer competes for one.
      tartci_slot_priority_withdraw
      # last_slot_yield: two supervisors can both read "a slot to spare" and
      # claim; whichever claim filled the last slot asks the priority queue
      # now (the claim is atomic, the count before it was not).
      if [ "$YIELD_LAST_SLOT_ONLY" = 1 ] && [ "${p:-0}" -eq 0 ] \
         && [ "$(last_slot_occupancy)" -ge "$cap" ] \
         && [ "$(YIELD_LAST_SLOT_ONLY=0 yield_demand)" -gt 0 ]; then
        note "last slot: priority work for '${YIELD_WORKFLOW}' is queued — releasing the slot just claimed"
        event last_slot_yield_after_claim "workflow=$YIELD_WORKFLOW running=$r/$cap"
        rm -f "$resv" 2>/dev/null || true
        CURRENT_RESV=""
        tartci_job_claim_release 2>/dev/null || true
        sleep "$POLL"
        continue
      fi
      i=$((i+1)); note "[$i] queued=$q running_macos_vms=$r/$cap priority_demand=$p yield_bound=$yb workflow_tier=$selected_tier labels=$selected_labels host_health_yield=$hh → booting ephemeral VM"
      run_rc=0
      CURRENT_SELECTED_QUEUED="$q"
      VM_DHCP_PROBE_REPORTED=0
      # shellcheck disable=SC2034 # read by tartci_vm_dhcp_cancel (vm-dhcp.lib.sh)
      VM_DHCP_PROBE_BLOCKED_BY=""
      run_one "$i" "$selected_labels" "$selected_tier" || run_rc=$?
      tartci_release_unused_macos_slot
      # A boot that a short-job-first event stood for and that ran no job.
      ! declare -F tartci_slot_priority_short_outcome >/dev/null \
        || tartci_slot_priority_short_outcome "" "" no_job
      # Release per-turn ownership proofs immediately after run_one, before
      # the serving accounting grows. This keeps every early-return proof
      # within the loop's bounded post-run window.
      tartci_boundary_proof_abandon
      tartci_job_claim_release
      # Runner breaker: release an unreported probe turn; drain on a trip.
      ! declare -F tartci_runner_breaker_after_run >/dev/null || tartci_runner_breaker_after_run
      # Every cause of clone-without-serve returns through here, so the streak
      # is counted here rather than at each cause. Counted per work ENTRY, not
      # per error: a lane that alternates a failure with a served job never
      # accumulates, while a lane that only fails accumulates every cycle.
      # Demand another lane already covers is not demand this lane failed.
      if [ "$CURRENT_SERVED" = 1 ] || [ "${JOB_CLAIM_CONTENDED:-0}" = 1 ] \
         || { [ "${VM_DHCP_BACKOFF:-0}" = 1 ] && [ "${VM_DHCP_BREAKER_OPEN:-0}" != 1 ] \
              && [ -z "${VM_DHCP_BLOCKED_BY:-}" ]; } \
         || [ "${PRE_CLONE_DEMAND_GONE:-0}" = 1 ]; then
        SERVING_BLOCKED_SINCE=""
        SERVING_BLOCKED_STREAK=0
        SERVING_BLOCKED_LAST_PHASE=""
        SERVING_BLOCKED_CAUSE=""
      elif [ -n "${VM_DHCP_BLOCKED_BY:-}" ]; then
        # The breaker waits on a probe VM admission refuses: the lane is
        # blocked by that refusal (disk on m1 2026-11-08), not by DHCP.
        SERVING_BLOCKED_STREAK=$((SERVING_BLOCKED_STREAK + 1))
        SERVING_BLOCKED_LAST_PHASE="$LAST_HEARTBEAT_PHASE"
        case "$VM_DHCP_BLOCKED_BY" in
          disk_capacity_exceeded|home_volume_below_floor) SERVING_BLOCKED_CAUSE="disk" ;;
          *) SERVING_BLOCKED_CAUSE="unserved" ;;
        esac
        [ -n "$SERVING_BLOCKED_SINCE" ] \
          || SERVING_BLOCKED_SINCE="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
      elif [ "${RUNNER_BREAKER_BACKOFF:-0}" = 1 ]; then
        SERVING_BLOCKED_STREAK=$((SERVING_BLOCKED_STREAK + 1))
        SERVING_BLOCKED_LAST_PHASE="$LAST_HEARTBEAT_PHASE"
        SERVING_BLOCKED_CAUSE="runner_breaker"
        [ -n "$SERVING_BLOCKED_SINCE" ] \
          || SERVING_BLOCKED_SINCE="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
      elif [ "${DISK_FLOOR_REFUSED:-0}" = 1 ]; then
        # A disk-floor refusal inside run_one: the lane is blocked by disk.
        SERVING_BLOCKED_STREAK=$((SERVING_BLOCKED_STREAK + 1))
        SERVING_BLOCKED_LAST_PHASE="$LAST_HEARTBEAT_PHASE"
        SERVING_BLOCKED_CAUSE="disk"
        [ -n "$SERVING_BLOCKED_SINCE" ] \
          || SERVING_BLOCKED_SINCE="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
      elif [ "${VM_DHCP_BREAKER_OPEN:-0}" = 1 ]; then
        SERVING_BLOCKED_STREAK=$((SERVING_BLOCKED_STREAK + 1))
        SERVING_BLOCKED_LAST_PHASE="$LAST_HEARTBEAT_PHASE"
        SERVING_BLOCKED_CAUSE="dhcp_breaker"
        [ -n "$SERVING_BLOCKED_SINCE" ] \
          || SERVING_BLOCKED_SINCE="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
      else
        SERVING_BLOCKED_STREAK=$((SERVING_BLOCKED_STREAK + 1))
        SERVING_BLOCKED_LAST_PHASE="$LAST_HEARTBEAT_PHASE"
        case "$LAST_HEARTBEAT_PHASE" in
          admission-precheck-error|admission-error) SERVING_BLOCKED_CAUSE="admission failing" ;;
          admission-precheck-deferred|admission-deferred) SERVING_BLOCKED_CAUSE="admission deferred" ;;
          fetchcontent-snapshot-failed) SERVING_BLOCKED_CAUSE="no stable FetchContent copy" ;;
          *) SERVING_BLOCKED_CAUSE="unserved" ;;
        esac
        [ -n "$SERVING_BLOCKED_SINCE" ] \
          || SERVING_BLOCKED_SINCE="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
      fi
      # A served merge-group job (or any served job, with
      # TARTCI_REFRESH_AFTER_EVERY_SERVE=1) may have just queued its dependent
      # job: the next selection skips the scan caches once so this freed slot sees it.
      SCAN_REFRESH_NEXT="$(refresh_after_serve "$CURRENT_SERVED" "$selected_labels")"
      SCAN_REFRESH_RUN="$LAST_SERVED_RUN_ID"
      SCAN_REFRESH_CLASS="${selected_labels##*,}"
      if [ "${VM_DHCP_PROBE:-0}" = 1 ] && [ "${VM_DHCP_PROBE_REPORTED:-0}" != 1 ]; then
        tartci_vm_dhcp_cancel "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" loop_pre_clone
      fi
      # Publish the updated serving verdict immediately. The state write inside
      # run_one predates this work-entry result and cannot carry the new
      # cause or streak to readiness readers.
      heartbeat "${LAST_HEARTBEAT_PHASE:-waiting}"
      # A lane denied its lease keeps waiting for it; any other outcome
      # (served, covered by a sibling, admission deferred) stops wanting one.
      [ "${LAST_RUN_LEASE_DENIED:-0}" = 1 ] || tartci_vm_lease_waiter_withdraw
      if [ -n "$CURRENT_VM" ] && [ "$CURRENT_TEARDOWN_PENDING" = delete ]; then
        PENDING_DELETE_ATTEMPTS=0
        PENDING_DELETE_SINCE="$(date +%s)"
        PENDING_DELETE_LAST_SEEN=""
        note "teardown of $CURRENT_VM left deletion unproved — keeping it as pending-delete with its lease and reservation; reconciling in-loop instead of restarting"
        event teardown_pending_delete "vm=$CURRENT_VM rc=$run_rc"
        CURRENT_LABELS="$LABELS"
        continue
      fi
      if [ -n "$CURRENT_VM" ]; then
        note "teardown remained nonterminal — exiting for launchd process-group cleanup"
        event teardown_restart "vm=$CURRENT_VM rc=$run_rc"
        exit 75
      fi
      # run_one returned and its VM is gone (checked above): say so before any
      # backoff, or the last in-run phase (admission-deferred, minting-jit,
      # job-running) reads as busy for the whole sleep.
      # A lane whose guests keep failing the proxy probe backs off further
      # each time (tartci_guest_proxy_backoff_secs), up to 300 s.
      if [ "$run_rc" = 0 ]; then heartbeat loop; else heartbeat backoff; sleep "$(tartci_guest_proxy_backoff_secs "$POLL")"; fi
      CURRENT_LABELS="$LABELS"
    elif [ "$sp" -eq 1 ]; then
      # Outranked for the free slot by a lane that can boot now. Still demand
      # this lane saw and did not place, so it is sampled like slot_full. Its
      # lease waiter is withdrawn: kept, it would defer the very lane it just
      # yielded the slot to (leases.py blocking_waiter).
      tartci_vm_lease_waiter_withdraw
      reserved="$(tartci_count_reservations)"
      note "deferring ${POLL}s (queued=$q running_macos_vms=$r/$cap reserved=$reserved) — slot priority: a higher-ranked lane on this host takes the free slot"
      event demand_waiting "queued=$q running=$r/$cap reserved=$reserved reason=slot_priority" \
        queued="$q" running="$r" cap="$cap" poll="$POLL" reason=slot_priority reserved="$reserved"
      heartbeat waiting
      sleep "$POLL"
    elif [ "$pc" -eq 1 ]; then
      # Yielded: a merge-group run is queued, so this PR-class claim waits out
      # the grace hold. Not a place for a lease waiter or a slot intent, which
      # would defer the merge-group lane it is protecting.
      tartci_slot_priority_withdraw
      tartci_vm_lease_waiter_withdraw
      reserved="$(tartci_count_reservations)"
      note "deferring ${POLL}s (queued=$q running_macos_vms=$r/$cap) — PR-class yield: merge-group work is queued for $REPO (holding the slot)"
      event demand_waiting "queued=$q running=$r/$cap reserved=$reserved reason=pr_class_yield" \
        queued="$q" running="$r" cap="$cap" poll="$POLL" reason=pr_class_yield reserved="$reserved"
      heartbeat waiting
      sleep "$POLL"
    elif [ "$ph" -eq 1 ]; then
      # Another repository's merge group waits for the capacity this PR-head
      # VM would take. Neither a lease waiter nor a slot intent: either would
      # rank this lane against the lane it is making room for.
      tartci_slot_priority_withdraw
      tartci_vm_lease_waiter_withdraw
      reserved="$(tartci_count_reservations)"
      note "deferring ${POLL}s (queued=$q running_macos_vms=$r/$cap) — PR-head yield: $TARTCI_PR_HEAD_YIELD_REPO has queued merge-group work"
      event demand_waiting "queued=$q running=$r/$cap reserved=$reserved reason=pr_head_yield" \
        queued="$q" running="$r" cap="$cap" poll="$POLL" reason=pr_head_yield reserved="$reserved"
      heartbeat waiting
      sleep "$POLL"
    elif [ "$ws" -eq 1 ]; then
      tartci_slot_priority_withdraw
      tartci_vm_lease_waiter_withdraw
      note "deferring ${POLL}s (queued=$q) — a sibling supervisor's warm VM is parked for $REPO; asked it to hand off"
      heartbeat waiting
      sleep "$POLL"
    elif [ "${q:-0}" -gt 0 ] && [ "${hh:-0}" -gt 0 ]; then
      tartci_slot_priority_withdraw
      tartci_vm_lease_waiter_withdraw
      note "yielding ${POLL}s (queued=$q host_health_yield=$hh running_macos_vms=$r/$cap) — host saturated, deferring new VM boot"
      event yielded_host_health "queued=$q host_health_yield=$hh running=$r/$cap"
      heartbeat yielding
      sleep "$POLL"
    elif [ "${q:-0}" -gt 0 ] && [ "${p:-0}" -gt 0 ] && [ "${yb:-0}" -eq 0 ]; then
      tartci_slot_priority_withdraw
      tartci_vm_lease_waiter_withdraw
      note "yielding ${POLL}s (queued=$q priority_demand=$p running_macos_vms=$r/$cap) — priority lane '${YIELD_WORKFLOW}' has the slot"
      event yielded_to_priority "workflow=$YIELD_WORKFLOW queued=$q priority_demand=$p running=$r/$cap labels=$selected_labels"
      heartbeat yielding
      sleep "$POLL"
    else
      # Demand this lane could not place (no macOS VM slot) is still demand;
      # no demand at all is not.
      case "${q:-0}" in
        0) tartci_vm_lease_waiter_withdraw; tartci_slot_priority_withdraw ;;
        *) tartci_vm_lease_waiter_hold
           tartci_fair_share_wait "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" tart-macos-vm tart-macos ;;
      esac
      # The claim counts reservations as well as guests: a sibling lane between
      # its job claim and its VM appearing in `tart list` (admission precheck,
      # clone, boot; about a minute) holds the slot without a guest. Report
      # both, or a host with every slot claimed reads as one with a free slot.
      reserved="$(tartci_count_reservations)"
      note "waiting ${POLL}s (queued=$q running_macos_vms=$r/$cap reserved=$reserved priority_demand=$p)"
      # No queued work means nothing is being refused; only demand that the
      # lane took and did not serve counts as blocked, so an idle pass ends the
      # streak rather than inflating it. A lane with no VMs and no demand is
      # the designed resting state of an ephemeral fleet, not a fault.
      if [ "${q:-0}" -le 0 ]; then
        SERVING_BLOCKED_SINCE=""
        SERVING_BLOCKED_STREAK=0
        SERVING_BLOCKED_LAST_PHASE=""
        SERVING_BLOCKED_CAUSE=""
      else
        # Demand this lane could not place (no VM slot): a parked warm VM on
        # this host, if any, yields to it.
        tartci_warm_note_demand slot_full
        # Observability only, one sample per poll: matching demand this lane
        # saw and did not place. `tartci pool status --usage` turns these into
        # demand-waiting time and splits it by whether a VM slot was free
        # (running < cap means a reservation, not a guest, held the slot).
        event demand_waiting "queued=$q running=$r/$cap reserved=$reserved reason=slot_full" \
          queued="$q" running="$r" cap="$cap" poll="$POLL" reason=slot_full reserved="$reserved"
      fi
      if [ -n "$WARM_VM" ]; then
        heartbeat warm-parked
      else
        heartbeat waiting
        [ "${q:-0}" -gt 0 ] || tartci_warm_try_park || true
      fi
      # A park whose boot failed and whose teardown did not complete left
      # CURRENT_VM; the loop top reconciles it or exits fail-closed.
      [ -z "$CURRENT_VM" ] || continue
      tartci_warm_sleep "$POLL"
    fi
  done
else
  tartci_storage_health_check "$TART_HOME" \
    || die "storage health refused one-shot admission"
  tartci_pool_admission_open || die "pool $(tartci_pool_read_state): refusing one-shot admission"
  ! declare -F tartci_host_mode_apply >/dev/null || tartci_host_mode_apply
  tartci_publish_startup_macos_cap || note "could not publish macOS startup cap"
  # Loop mode claims the host-wide Apple guest slot before calling run_one.
  # --once enters run_one directly, so make the same atomic reservation here;
  # the inventory value is bounded and must be numeric before it can be used.
  # Without this reservation two manually started one-shot candidates could
  # race the two-guest ceiling even though each sees a free slot.
  cap="$(tartci_effective_cap)"
  inventory="$(running_macos_vms)"
  case "$inventory" in
    ''|*[!0-9]*) die "Tart inventory unavailable: refusing one-shot admission" ;;
  esac
  resv="$(tartci_claim_macos_slot "$cap" "$inventory")"
  [ -n "$resv" ] || die "macOS VM cap $cap is full: refusing one-shot admission"
  CURRENT_RESV="$resv"
  selected_labels="$LABELS"; selected_tier=0
  if [ -n "$WORKFLOW_TIERS" ]; then
    selection="$(select_work)"
    IFS='|' read -r q selected_labels selected_tier <<< "$selection"
    printf '%s' "$q" | grep -qxE '[1-9][0-9]*' \
      || die "no queued workflow-tier work to select for --once"
  fi
  selected_group_id="$(runner_group_id_for_tier "$selected_tier")" \
    || die "no runner-group contract for workflow tier $selected_tier"
  jit_admission_denied "$selected_group_id" "$selected_labels" \
    && die "JIT admission is blocked for this exact repository/group/class contract; inspect $JIT_DENIAL_FILE"
  note "ephemeral macOS runner ONCE; golden=$GOLDEN labels=$selected_labels workflow_tier=$selected_tier"
  run_rc=0
  run_one 1 "$selected_labels" "$selected_tier" || run_rc=$?
  tartci_release_unused_macos_slot
  ! declare -F tartci_runner_breaker_after_run >/dev/null || tartci_runner_breaker_after_run
  # --once has no loop-tail accounting pass. Release a granted probe when the
  # one-shot turn returned before cloning, exactly as loop mode does.
  if [ "${VM_DHCP_PROBE:-0}" = 1 ] && [ "${VM_DHCP_PROBE_REPORTED:-0}" != 1 ]; then
    tartci_vm_dhcp_cancel "${TARTCI_QUEUE_LANE_ID:-$RUNNER_NAME-$SLOT}" once_pre_clone
  fi
  exit "$run_rc"
fi
