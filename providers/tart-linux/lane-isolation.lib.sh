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
#   TARTCI_LINUX_MAX_LOG_MB        keep only this many MB of the listener's
#                                  output (which the job can write to) on the
#                                  host, still draining the rest, so a job
#                                  cannot fill the host's disk.
#   TARTCI_LINUX_KNOWN_HOSTS       a lane-owned known_hosts file holding the
#                                  golden's pinned SSH host key under
#                                  TARTCI_LINUX_HOST_KEY_ALIAS; ssh refuses any
#                                  other key, so a guest that answers for this
#                                  VM's address never receives the JIT config
#                                  (pin-golden-hostkey.sh writes it).
#   TARTCI_SOFTNET_BIN             the root-owned, setuid Softnet the lane
#                                  requires (softnet_preflight below).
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
  local max_log="${TARTCI_LINUX_MAX_LOG_MB:-}"
  local known_hosts="${TARTCI_LINUX_KNOWN_HOSTS:-}"
  local key_alias="${TARTCI_LINUX_HOST_KEY_ALIAS:-}"
  # GitHub matches runner labels case-insensitively; so does this check.
  local labels_lc
  labels_lc="$(printf '%s' "$labels" | tr '[:upper:]' '[:lower:]')"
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
  if [ -n "$max_log" ] \
    && ! tartci_validate_bounded_positive_integer TARTCI_LINUX_MAX_LOG_MB "$max_log" 1024 2>&1; then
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
      [ -n "$max_log" ] || problem "isolated lane: TARTCI_LINUX_MAX_LOG_MB must be set"
      if [ -z "$key_alias" ] || ! printf '%s' "$key_alias" | grep -Eq '^[A-Za-z0-9._-]+$'; then
        problem "isolated lane: TARTCI_LINUX_HOST_KEY_ALIAS must be a plain name, got: ${key_alias:-<empty>}"
      fi
      if [ -z "$known_hosts" ] || [ -L "$known_hosts" ] || [ ! -s "$known_hosts" ]; then
        problem "isolated lane: TARTCI_LINUX_KNOWN_HOSTS must be a non-empty regular file with the golden's pinned host key (providers/tart-linux/pin-golden-hostkey.sh), got: ${known_hosts:-<empty>}"
      elif [ -n "$key_alias" ] && ! awk -v a="$key_alias" '$1 == a { found = 1 } END { exit !found }' "$known_hosts"; then
        problem "isolated lane: $known_hosts holds no key for $key_alias"
      fi
      case ",$labels_lc," in
        *,pulp-*) problem "isolated lane: labels must not carry a pulp-* label: $labels" ;;
      esac
      case ",$labels_lc," in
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

# Print a problem and return 1 unless the Softnet tart will run is safe to be
# root: TARTCI_SOFTNET_BIN must be the first `softnet` on PATH, a regular file
# owned by root with the setuid bit, writable by nobody but root, outside
# /opt/homebrew, and every directory above it root-owned and not group- or
# world-writable. Never a sudoers rule on a Homebrew binary: its directory is
# the fleet user's, so that rule is passwordless root for every agent. A
# Tart/Softnet pin upgrade does not touch this copy; re-copy it on purpose.
tartci_linux_softnet_preflight() {
  local bin="${TARTCI_SOFTNET_BIN:-}" first
  if [ -z "$bin" ]; then
    printf '%s\n' "softnet: TARTCI_SOFTNET_BIN is not set"; return 1
  fi
  case "$bin" in
    /opt/homebrew/*|/usr/local/Cellar/*|/usr/local/Homebrew/*)
      printf '%s\n' "softnet: $bin is under Homebrew; use a root-owned copy outside it"; return 1 ;;
    /*) ;;
    *) printf '%s\n' "softnet: $bin is not an absolute path"; return 1 ;;
  esac
  first="$(command -v softnet 2>/dev/null || true)"
  if [ "$first" != "$bin" ]; then
    printf '%s\n' "softnet: the first softnet on PATH is ${first:-<none>}, not $bin"; return 1
  fi
  _tartci_linux_root_setuid_file "$bin"
}

# Print a problem and return 1 unless $1 is a regular root-owned setuid file,
# writable by nobody but root, in a chain of root-owned directories that only
# root can write.
_tartci_linux_root_setuid_file() {
  local bin="$1" dir mode owner
  if [ -L "$bin" ] || [ ! -f "$bin" ]; then
    printf '%s\n' "softnet: $bin is not a regular file"; return 1
  fi
  read -r owner mode < <(stat -f '%u %p' "$bin" 2>/dev/null || stat -c '%u %a' "$bin")
  if [ "$owner" != 0 ]; then
    printf '%s\n' "softnet: $bin is owned by uid $owner, not root"; return 1
  fi
  # %p is octal with the file type; the last four digits are the permissions.
  mode="${mode: -4}"
  case "$mode" in
    [4567]??[0145]) ;;
    *) printf '%s\n' "softnet: $bin mode $mode lacks setuid or is writable by others (root privilege was lost, e.g. by a pin upgrade)"; return 1 ;;
  esac
  case "${mode:2:1}" in [2367]) printf '%s\n' "softnet: $bin is group-writable"; return 1 ;; esac
  dir="$(dirname "$bin")"
  while [ "$dir" != / ]; do
    read -r owner mode < <(stat -f '%u %p' "$dir" 2>/dev/null || stat -c '%u %a' "$dir")
    mode="${mode: -4}"
    if [ "$owner" != 0 ]; then
      printf '%s\n' "softnet: directory $dir is owned by uid $owner, not root"; return 1
    fi
    case "${mode:2:2}" in
      [2367]?|?[2367]) printf '%s\n' "softnet: directory $dir is writable by group or others"; return 1 ;;
    esac
    dir="$(dirname "$dir")"
  done
  return 0
}

# The SSH options that pin the golden's host key, one per line (isolated lane).
tartci_linux_pinned_ssh_options() {
  printf '%s\n' -o StrictHostKeyChecking=yes \
    -o "UserKnownHostsFile=$TARTCI_LINUX_KNOWN_HOSTS" \
    -o "HostKeyAlias=$TARTCI_LINUX_HOST_KEY_ALIAS" \
    -o GlobalKnownHostsFile=/dev/null
}

# Copy stdin to $1, keeping at most $2 bytes, and keep reading (discarding)
# until EOF, so the writer never closes the pipe and the sender never gets
# SIGPIPE. Used for the listener's output, which the job can write to.
tartci_linux_capped_writer() {
  local file="$1" max_bytes="$2"
  { head -c "$max_bytes" >"$file"; cat >/dev/null; }
}

# Return 0 when an `ssh -v` attempt's output shows the server offers exactly
# `publickey` (read on stdin). The attempt itself must use no method, so the
# server lists what it would accept.
tartci_linux_offers_publickey_only() {
  local methods
  methods="$(sed -n 's/.*Authentications that can continue: \([^[:space:]]*\).*/\1/p' | sort -u)"
  [ "$methods" = publickey ]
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
