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
# api.github.com proves the path. A guest that cannot reach it is discarded in
# seconds instead of idling out its runner.
#
# Callers provide: event, note, ssh (with SSH_OPTS, SSH_KEY_PRIV, VM_USER).

TARTCI_GUEST_PROXY_PROBE_URL="${TARTCI_GUEST_PROXY_PROBE_URL:-https://api.github.com/}"
# The overrides are spliced into the guest's shell source, so each is checked
# here: a URL that is not https (an http URL would send a plain request to the
# CONNECT-only relay, and a relay rejection can exit curl 0), or carries userinfo, a query, a port other than 443, a quote, space or other
# shell metacharacter (the URL is logged on failure and the relay admits only 443), or a timeout
# that is not a positive integer, falls back to its default.
[[ "$TARTCI_GUEST_PROXY_PROBE_URL" =~ ^https://[A-Za-z0-9.-]+(:443)?(/[A-Za-z0-9._~/%+=,-]*)?$ ]] \
  || TARTCI_GUEST_PROXY_PROBE_URL="https://api.github.com/"
# The connect timeout is what catches an unreachable gateway (a reset or no
# route fails at TCP connect). The total stays above the relay's own 30 s
# --connect-deadline so a slow but working relay is not mistaken for a dead one.
TARTCI_GUEST_PROXY_CONNECT_TIMEOUT="${TARTCI_GUEST_PROXY_CONNECT_TIMEOUT:-35}"
TARTCI_GUEST_PROXY_MAX_TIME="${TARTCI_GUEST_PROXY_MAX_TIME:-60}"
# Normalized as decimal (10#: "08" is not octal) and capped at 4 digits, so the
# arithmetic below cannot fail or overflow.
case "$TARTCI_GUEST_PROXY_CONNECT_TIMEOUT" in ''|*[!0-9]*|??????*) TARTCI_GUEST_PROXY_CONNECT_TIMEOUT=35 ;; esac
case "$TARTCI_GUEST_PROXY_MAX_TIME" in ''|*[!0-9]*|??????*) TARTCI_GUEST_PROXY_MAX_TIME=60 ;; esac
TARTCI_GUEST_PROXY_CONNECT_TIMEOUT=$((10#$TARTCI_GUEST_PROXY_CONNECT_TIMEOUT))
TARTCI_GUEST_PROXY_MAX_TIME=$((10#$TARTCI_GUEST_PROXY_MAX_TIME))
# Bounded so the probe's host deadline (max + connect + 15) stays inside the
# lane heartbeat's freshness window (120 s at the default poll); curl's max time
# already includes its connect phase.
[ "$TARTCI_GUEST_PROXY_MAX_TIME" -ge 1 ] && [ "$TARTCI_GUEST_PROXY_MAX_TIME" -le 60 ] || TARTCI_GUEST_PROXY_MAX_TIME=60
[ "$TARTCI_GUEST_PROXY_CONNECT_TIMEOUT" -ge 1 ] && [ "$TARTCI_GUEST_PROXY_CONNECT_TIMEOUT" -le "$TARTCI_GUEST_PROXY_MAX_TIME" ] \
  || TARTCI_GUEST_PROXY_CONNECT_TIMEOUT=35
[ "$TARTCI_GUEST_PROXY_CONNECT_TIMEOUT" -le "$TARTCI_GUEST_PROXY_MAX_TIME" ] || TARTCI_GUEST_PROXY_CONNECT_TIMEOUT="$TARTCI_GUEST_PROXY_MAX_TIME"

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

# $1 guest IP, $2 configured proxy (empty: no proxy, nothing to do). On success
# sets GUEST_HTTP_PROXY to this VM's proxy and returns 0. On failure logs
# guest_proxy_unreachable and returns 1; the caller discards the VM.
tartci_guest_proxy_prepare(){
  local ip="$1" configured="${2:-}" proxy gateway rc=0
  # shellcheck disable=SC2034 # GUEST_HTTP_PROXY is read by runner.sh
  [ -n "$configured" ] || { GUEST_HTTP_PROXY=""; return 0; }
  if ! gateway="$(tartci_guest_proxy_gateway "$ip")" \
     || ! proxy="$(tartci_guest_proxy_for_ip "$ip" "$configured")"; then
    note "guest $ip is outside vmnet's 192.168.64.0/22; no relay gateway to use"
    event guest_proxy_unreachable "reason=gateway_out_of_range ip=$ip configured=$configured" \
      "reason=gateway_out_of_range"
    return 1
  fi
  # curl's own deadlines start only once curl runs in the guest, so the whole
  # ssh call also gets a host-side wall-clock bound: a stalled SSH session or
  # guest shell cannot hold the VM past it (rc=124).
  python3 "${TARTCI_ROOT:?}/scripts/bounded_command.py" \
    --timeout "$((TARTCI_GUEST_PROXY_MAX_TIME + TARTCI_GUEST_PROXY_CONNECT_TIMEOUT + 15))" \
    --operation guest_proxy_probe -- \
  ssh -n ${SSH_OPTS[@]+"${SSH_OPTS[@]}"} -i "$SSH_KEY_PRIV" "$VM_USER@$ip" \
    "curl -sS -o /dev/null --noproxy '' --proxy '$proxy' --connect-timeout '$TARTCI_GUEST_PROXY_CONNECT_TIMEOUT' --max-time '$TARTCI_GUEST_PROXY_MAX_TIME' '$TARTCI_GUEST_PROXY_PROBE_URL'" \
    </dev/null >/dev/null 2>&1 || rc=$?
  if [ "$rc" -ne 0 ]; then
    note "guest $ip cannot reach $TARTCI_GUEST_PROXY_PROBE_URL through $proxy (rc=$rc)"
    event guest_proxy_unreachable "reason=probe_failed gateway=$gateway proxy=$proxy rc=$rc" \
      "reason=probe_failed" "rc=$rc"
    return 1
  fi
  # shellcheck disable=SC2034 # read by runner.sh
  GUEST_HTTP_PROXY="$proxy"
  event guest_proxy "result=ok gateway=$gateway proxy=$proxy"
  return 0
}
