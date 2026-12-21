#!/usr/bin/env bash
# The guest's HTTP proxy follows the gateway of the network the VM booted on.
#
# TARTCI_GUEST_HTTP_PROXY names the host relay as http://192.168.64.1:PORT. The
# address is only where vmnet usually puts the shared bridge: when bridge100 is
# held (a stale vmenet0 on m5, 2026-11-28), macOS brings new VMs up on
# bridge101 at 192.168.65.0/24 with gateway 192.168.65.1, and a runner pinned to
# 192.168.64.1 never reaches GitHub and idles out with rc=124. So the configured
# value carries the port, and each VM's proxy is the .1 of the /24 its own
# address is on, limited to vmnet's shared range 192.168.64.0/22 (64-67). The
# relay admits exactly those four /24s, each only on its own gateway address
# (launchd/com.danielraffel.tartci.http-connect-ssh-relay.plist.template).
#
# Before the runner is installed, one request through the derived proxy to
# api.github.com proves the path, with one retry. A guest that cannot reach it is
# discarded in seconds instead of idling out its runner, and a lane whose probes
# keep failing backs off further each time (tartci_guest_proxy_backoff_secs).
#
# Callers provide: event, note, ssh (with SSH_OPTS, SSH_KEY_PRIV, VM_USER), and
# optionally heartbeat, refreshed before each probe attempt.

# /rate_limit does not count against the egress IP's unauthenticated limit, and
# without --fail any HTTP answer (a 403 included) proves the tunnel works.
TARTCI_GUEST_PROXY_PROBE_URL="${TARTCI_GUEST_PROXY_PROBE_URL:-https://api.github.com/rate_limit}"
# The overrides are spliced into the guest's shell source, so each is checked
# here: a URL that is not https (an http URL would send a plain request to the
# CONNECT-only relay, and a relay rejection can exit curl 0), or carries userinfo, a query, a port other than 443, a quote, space or other
# shell metacharacter (the URL is logged on failure and the relay admits only 443), or a timeout
# that is not a positive integer, falls back to its default.
[[ "$TARTCI_GUEST_PROXY_PROBE_URL" =~ ^https://[A-Za-z0-9.-]+(:443)?(/[A-Za-z0-9._~/%+=,-]*)?$ ]] \
  || TARTCI_GUEST_PROXY_PROBE_URL="https://api.github.com/rate_limit"
# curl's --connect-timeout covers the whole connection phase: the TCP connect,
# the proxy's CONNECT answer and the TLS handshake. The relay holds CONNECT open
# while it opens an SSH bridge, with up to 30 s of retries across its relay
# hosts (over 5 s on m5 whenever its first relay host is down), so the connect
# timeout stays above that deadline. An unreachable gateway still fails at once:
# a relay that does not admit the guest closes the socket, a stopped one refuses.
TARTCI_GUEST_PROXY_CONNECT_TIMEOUT="${TARTCI_GUEST_PROXY_CONNECT_TIMEOUT:-35}"
TARTCI_GUEST_PROXY_MAX_TIME="${TARTCI_GUEST_PROXY_MAX_TIME:-50}"
# Normalized as decimal (10#: "08" is not octal) and capped at 4 digits, so the
# arithmetic below cannot fail or overflow.
case "$TARTCI_GUEST_PROXY_CONNECT_TIMEOUT" in ''|*[!0-9]*|??????*) TARTCI_GUEST_PROXY_CONNECT_TIMEOUT=35 ;; esac
case "$TARTCI_GUEST_PROXY_MAX_TIME" in ''|*[!0-9]*|??????*) TARTCI_GUEST_PROXY_MAX_TIME=50 ;; esac
TARTCI_GUEST_PROXY_CONNECT_TIMEOUT=$((10#$TARTCI_GUEST_PROXY_CONNECT_TIMEOUT))
TARTCI_GUEST_PROXY_MAX_TIME=$((10#$TARTCI_GUEST_PROXY_MAX_TIME))
# Bounded so each attempt's host deadline (max + connect + 15) stays inside the
# lane heartbeat's freshness window (120 s at the default poll), which is
# refreshed before every attempt; curl's max time already includes its connect
# phase.
[ "$TARTCI_GUEST_PROXY_MAX_TIME" -ge 1 ] && [ "$TARTCI_GUEST_PROXY_MAX_TIME" -le 60 ] || TARTCI_GUEST_PROXY_MAX_TIME=50
[ "$TARTCI_GUEST_PROXY_CONNECT_TIMEOUT" -ge 1 ] && [ "$TARTCI_GUEST_PROXY_CONNECT_TIMEOUT" -le "$TARTCI_GUEST_PROXY_MAX_TIME" ] \
  || TARTCI_GUEST_PROXY_CONNECT_TIMEOUT=35
[ "$TARTCI_GUEST_PROXY_CONNECT_TIMEOUT" -le "$TARTCI_GUEST_PROXY_MAX_TIME" ] || TARTCI_GUEST_PROXY_CONNECT_TIMEOUT="$TARTCI_GUEST_PROXY_MAX_TIME"
# One retry: the relay sometimes exhausts its bridge attempts (a 502 after
# about 30 s), which the runner itself would retry through.
TARTCI_GUEST_PROXY_PROBE_ATTEMPTS=2
TARTCI_GUEST_PROXY_RETRY_PAUSE="${TARTCI_GUEST_PROXY_RETRY_PAUSE:-2}"
case "$TARTCI_GUEST_PROXY_RETRY_PAUSE" in ''|*[!0-9]*|???*) TARTCI_GUEST_PROXY_RETRY_PAUSE=2 ;; esac
# Consecutive probe failures on this lane, reset by a passing probe.
GUEST_PROXY_PROBE_FAILURES="${GUEST_PROXY_PROBE_FAILURES:-0}"

# Succeeds when $1 is a configured guest proxy: http://192.168.6[4-7].1:PORT
# with PORT in 1-65535. Prints the port.
tartci_guest_proxy_configured_port(){
  local value="${1:-}" port
  [[ "$value" =~ ^http://192\.168\.6[4-7]\.1:([0-9]{1,5})$ ]] || return 1
  port="${BASH_REMATCH[1]}"
  [ "$port" -ge 1 ] && [ "$port" -le 65535 ] || return 1
  printf '%s\n' "$port"
}

# $1 guest IPv4 address. Prints the vmnet gateway of its /24 (192.168.6X.1), or
# fails when the address is not a guest address inside 192.168.64.0/22.
tartci_guest_proxy_gateway(){
  local ip="${1:-}" host
  [[ "$ip" =~ ^192\.168\.(6[4-7])\.([0-9]{1,3})$ ]] || return 1
  host="${BASH_REMATCH[2]}"
  case "$host" in 0?*) return 1 ;; esac
  [ "$host" -ge 2 ] && [ "$host" -le 254 ] || return 1
  printf '192.168.%s.1\n' "${BASH_REMATCH[1]}"
}

# $1 guest IP, $2 configured proxy. Prints http://<gateway>:<port>.
tartci_guest_proxy_for_ip(){
  local port gateway
  port="$(tartci_guest_proxy_configured_port "${2:-}")" || return 1
  gateway="$(tartci_guest_proxy_gateway "${1:-}")" || return 1
  printf 'http://%s:%s\n' "$gateway" "$port"
}

tartci_guest_proxy_dhcp_pool_count(){
  local subnet="$1" leases="${TARTCI_DHCP_LEASES_FILE:-/var/db/dhcpd_leases}"
  case "$subnet" in
    192.168.64|192.168.65|192.168.66|192.168.67) ;;
    *) return 1 ;;
  esac
  [ -r "$leases" ] || return 1
  awk -v subnet="$subnet" '
    {
      rest = $0
      while (match(rest, /ip_address=[0-9][0-9.]*/)) {
        ip = substr(rest, RSTART + 11, RLENGTH - 11)
        split(ip, p, ".")
        if (p[1] "." p[2] "." p[3] == subnet) count++
        rest = substr(rest, RSTART + RLENGTH)
      }
    }
    END { print count + 0 }
  ' "$leases"
}

# The command the guest runs: one request through $1. Its exit is curl's.
tartci_guest_proxy_probe_command(){
  printf "curl -sS -o /dev/null --noproxy '' --proxy '%s' --connect-timeout '%s' --max-time '%s' '%s'" \
    "$1" "$TARTCI_GUEST_PROXY_CONNECT_TIMEOUT" "$TARTCI_GUEST_PROXY_MAX_TIME" \
    "$TARTCI_GUEST_PROXY_PROBE_URL"
}

# The supervisor's sleep after a failed work entry: $1 (its POLL) until the
# probe has failed on this lane, then 20 s, 60 s and 300 s, capped there, never
# shorter than $1.
tartci_guest_proxy_backoff_secs(){
  local poll="${1:-20}" wait
  case "$GUEST_PROXY_PROBE_FAILURES" in
    0) wait=0 ;;
    1) wait=20 ;;
    2) wait=60 ;;
    *) wait=300 ;;
  esac
  [ "$wait" -gt "$poll" ] || wait="$poll"
  printf '%s\n' "$wait"
}

# $1 guest IP, $2 configured proxy (empty: no proxy, nothing to do). On success
# sets GUEST_HTTP_PROXY to this VM's proxy and returns 0. When the proxy is
# unreachable it logs guest_proxy_unreachable and returns 1; when ssh to the
# guest fails it logs guest_probe_ssh_failed and returns 2. The caller discards
# the VM either way.
tartci_guest_proxy_prepare(){
  local ip="$1" configured="${2:-}" proxy gateway rc=0 attempt=1
  # shellcheck disable=SC2034 # GUEST_HTTP_PROXY is read by runner.sh
  [ -n "$configured" ] || { GUEST_HTTP_PROXY=""; return 0; }
  if ! gateway="$(tartci_guest_proxy_gateway "$ip")" \
     || ! proxy="$(tartci_guest_proxy_for_ip "$ip" "$configured")"; then
    GUEST_PROXY_PROBE_FAILURES=$((GUEST_PROXY_PROBE_FAILURES + 1))
    note "guest $ip is outside vmnet's 192.168.64.0/22; no relay gateway to use"
    subnet="${ip%.*}"
    if count="$(tartci_guest_proxy_dhcp_pool_count "$subnet")"; then
      if [ "$count" -ge 250 ]; then
        note "DHCP pool exhaustion risk: $subnet.0/24 has $count leases (read-only /var/db/dhcpd_leases)"
      else
        note "DHCP pool $subnet.0/24 has $count leases (read-only /var/db/dhcpd_leases)"
      fi
    else
      note "DHCP pool lease count unavailable for $subnet.0/24 (read-only /var/db/dhcpd_leases)"
    fi
    event guest_proxy_unreachable \
      "reason=gateway_out_of_range ip=$ip configured=$configured streak=$GUEST_PROXY_PROBE_FAILURES" \
      "reason=gateway_out_of_range" "streak=$GUEST_PROXY_PROBE_FAILURES"
    return 1
  fi
  while :; do
    rc=0
    ! declare -F heartbeat >/dev/null || heartbeat guest-proxy-probe
    # curl's own deadlines start only once curl runs in the guest, so the whole
    # ssh call also gets a host-side wall-clock bound: a stalled SSH session or
    # guest shell cannot hold the VM past it (rc=124).
    python3 "${TARTCI_ROOT:?}/scripts/bounded_command.py" \
      --timeout "$((TARTCI_GUEST_PROXY_MAX_TIME + TARTCI_GUEST_PROXY_CONNECT_TIMEOUT + 15))" \
      --operation guest_proxy_probe -- \
    ssh -n ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" \
      "$(tartci_guest_proxy_probe_command "$proxy")" \
      </dev/null >/dev/null 2>&1 || rc=$?
    [ "$rc" -ne 0 ] || break
    if [ "$rc" -eq 255 ]; then
      # ssh itself failed: the guest, not the proxy, is what is unreachable.
      note "guest $ip did not answer ssh for the proxy probe (rc=255)"
      event guest_probe_ssh_failed "gateway=$gateway proxy=$proxy rc=$rc" "rc=$rc"
      return 2
    fi
    if [ "$attempt" -ge "$TARTCI_GUEST_PROXY_PROBE_ATTEMPTS" ]; then
      GUEST_PROXY_PROBE_FAILURES=$((GUEST_PROXY_PROBE_FAILURES + 1))
      note "guest $ip cannot reach $TARTCI_GUEST_PROXY_PROBE_URL through $proxy (rc=$rc, $attempt attempts)"
      event guest_proxy_unreachable \
        "reason=probe_failed gateway=$gateway proxy=$proxy rc=$rc attempts=$attempt streak=$GUEST_PROXY_PROBE_FAILURES" \
        "reason=probe_failed" "rc=$rc" "attempts=$attempt" "streak=$GUEST_PROXY_PROBE_FAILURES"
      return 1
    fi
    attempt=$((attempt + 1))
    sleep "$TARTCI_GUEST_PROXY_RETRY_PAUSE"
  done
  GUEST_PROXY_PROBE_FAILURES=0
  # shellcheck disable=SC2034 # read by runner.sh
  GUEST_HTTP_PROXY="$proxy"
  event guest_proxy "result=ok gateway=$gateway proxy=$proxy"
  return 0
}
