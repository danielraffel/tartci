#!/usr/bin/env bash
# Isolation settings of a Tart Linux lane (providers/tart-linux/runner.sh).
#
# Every knob defaults to what the Pulp Linux lane has always done, so a lane
# that sets none of them is unchanged:
#
#   TARTCI_LINUX_HOST_CACHE        1 (default) mounts the host ccache into the
#                                  guest; 0 mounts nothing from the host.
#   TARTCI_LINUX_GUEST_NET         shared (default) is Tart's shared NAT; softnet
#                                  boots the guest under Softnet, which lets it
#                                  reach globally routable addresses and the
#                                  vmnet gateway only: never another guest or
#                                  the LAN.
#   TARTCI_LINUX_GUEST_HARDEN      1 locks the guest account's password and
#                                  turns sshd password and keyboard-interactive
#                                  login off (guest-harden.sh), and verifies
#                                  both, before a runner is registered.
#   TARTCI_LINUX_GOLDEN_CHECKS     fleet-ci runs guest golden-checks.sh before a
#                                  runner is registered.
#   TARTCI_LINUX_MIN_RUNNER_VERSION  the oldest Runner.Listener the checks admit.
#   TARTCI_LINUX_MAX_JOB_SECS      kill the job and discard the VM this many
#                                  seconds after the job was assigned.
#
# TARTCI_LINUX_ISOLATED_LANE=1 is the lane contract for repositories whose PR
# code is untrusted and which must not share anything with the Pulp lanes: it
# requires every knob above in its strict form, and the supervisor refuses to
# start otherwise. The profile renderer (scripts/macos_fleet_lanes.py,
# [[linux_lane]]) always sets it.

TARTCI_LINUX_ISOLATION_GOLDEN_CHECK_SETS="fleet-ci"

tartci_linux_host_cache_enabled() {
  [ "${TARTCI_LINUX_HOST_CACHE:-1}" = 1 ]
}

tartci_linux_guest_softnet() {
  [ "${TARTCI_LINUX_GUEST_NET:-shared}" = softnet ]
}

tartci_linux_guest_harden_enabled() {
  [ "${TARTCI_LINUX_GUEST_HARDEN:-0}" = 1 ]
}

_tartci_linux_version_ok() {
  case "${1:-}" in
    [0-9]*.[0-9]*.[0-9]*)
      case "$1" in *[!0-9.]*|*.*.*.*) return 1 ;; esac
      return 0
      ;;
  esac
  return 1
}

# Print one line per problem in the lane's isolation settings; return 1 when
# there is any. $1 is the lane's runner labels, $2 its workflow name, $3 the
# lease priority the supervisor would take.
tartci_linux_lane_config_problems() {
  local labels="${1:-}" workflow="${2:-}" priority="${3:-}" problems=0
  local host_cache="${TARTCI_LINUX_HOST_CACHE:-1}"
  local net="${TARTCI_LINUX_GUEST_NET:-shared}"
  local harden="${TARTCI_LINUX_GUEST_HARDEN:-0}"
  local checks="${TARTCI_LINUX_GOLDEN_CHECKS:-}"
  local min_runner="${TARTCI_LINUX_MIN_RUNNER_VERSION:-}"
  local max_job="${TARTCI_LINUX_MAX_JOB_SECS:-}"
  local isolated="${TARTCI_LINUX_ISOLATED_LANE:-0}"
  problem() { printf '%s\n' "$*"; problems=1; }

  case "$host_cache" in 0|1) ;; *) problem "TARTCI_LINUX_HOST_CACHE must be 0 or 1, got: $host_cache" ;; esac
  case "$net" in shared|softnet) ;; *) problem "TARTCI_LINUX_GUEST_NET must be shared or softnet, got: $net" ;; esac
  case "$harden" in 0|1) ;; *) problem "TARTCI_LINUX_GUEST_HARDEN must be 0 or 1, got: $harden" ;; esac
  case " $TARTCI_LINUX_ISOLATION_GOLDEN_CHECK_SETS " in
    *" $checks "*) ;;
    *) [ -z "$checks" ] || problem "TARTCI_LINUX_GOLDEN_CHECKS must be empty or one of: $TARTCI_LINUX_ISOLATION_GOLDEN_CHECK_SETS, got: $checks" ;;
  esac
  if [ -n "$checks" ] && ! _tartci_linux_version_ok "$min_runner"; then
    problem "TARTCI_LINUX_MIN_RUNNER_VERSION must be X.Y.Z when golden checks run, got: ${min_runner:-<empty>}"
  fi
  if [ -n "$max_job" ] \
    && ! tartci_validate_bounded_positive_integer TARTCI_LINUX_MAX_JOB_SECS "$max_job" 86400 2>&1; then
    problems=1
  fi
  case "$isolated" in
    0) ;;
    1)
      [ "$host_cache" = 0 ] || problem "isolated lane: TARTCI_LINUX_HOST_CACHE must be 0"
      [ "$net" = softnet ] || problem "isolated lane: TARTCI_LINUX_GUEST_NET must be softnet"
      [ "$harden" = 1 ] || problem "isolated lane: TARTCI_LINUX_GUEST_HARDEN must be 1"
      [ -n "$checks" ] || problem "isolated lane: TARTCI_LINUX_GOLDEN_CHECKS must be set"
      [ -n "$max_job" ] || problem "isolated lane: TARTCI_LINUX_MAX_JOB_SECS must be set"
      [ -n "$workflow" ] || problem "isolated lane: TARTCI_RUNNER_WORKFLOW_NAME must be set"
      case ",$labels," in
        *,pulp-*) problem "isolated lane: labels must not carry a pulp-* label: $labels" ;;
      esac
      case ",$labels," in
        *,self-hosted,*) ;;
        *) problem "isolated lane: labels must include self-hosted: $labels" ;;
      esac
      if [ -z "$priority" ] || ! tartci_vm_lease_is_non_gate_priority "$priority"; then
        problem "isolated lane: lease priority must be non-gate, got: ${priority:-<empty>}"
      fi
      ;;
    *) problem "TARTCI_LINUX_ISOLATED_LANE must be 0 or 1, got: $isolated" ;;
  esac
  unset -f problem
  [ "$problems" = 0 ]
}

# The `tart run` options for this lane, one per line. $1 is the host ccache
# directory (used only when the host cache is on).
tartci_linux_tart_run_options() {
  local cache_dir="${1:-}"
  if tartci_linux_host_cache_enabled; then
    printf '%s\n' "--dir=ccache:$cache_dir"
  fi
  if tartci_linux_guest_softnet; then
    printf '%s\n' "--net-softnet"
  fi
}
