#!/usr/bin/env bash
# Record a Linux golden's SSH host key for an isolated lane
# (TARTCI_LINUX_KNOWN_HOSTS, TARTCI_LINUX_HOST_KEY_ALIAS).
#
# Usage: pin-golden-hostkey.sh GOLDEN ALIAS KNOWN_HOSTS_FILE
#
# Clones GOLDEN, boots the clone under Softnet with no host mount, reads its
# ed25519 host key with ssh-keyscan, deletes the clone, and writes
# "ALIAS <type> <key>" to KNOWN_HOSTS_FILE (mode 0600, replaced atomically).
# Every clone of a golden carries the golden's host key, so the lane then
# refuses any guest that presents another one, and never sends it a JIT config.
#
# Run it once per golden, by hand, when the golden is installed or re-baked,
# and compare the printed fingerprint with the golden's own
# (`sudo ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` in a booted clone).
# The read is trust on first use at a moment the operator chooses; the
# supervisor never pins a key by itself. If clones of the golden regenerate
# their host keys on first boot, every later boot fails the pin and the lane
# serves nothing: fix the golden (keep its baked keys) rather than unpinning.
set -euo pipefail

golden="${1:-}" alias="${2:-}" out="${3:-}"
[ -n "$golden" ] && [ -n "$alias" ] && [ -n "$out" ] \
  || { echo "usage: $0 GOLDEN ALIAS KNOWN_HOSTS_FILE" >&2; exit 2; }
printf '%s' "$alias" | grep -Eq '^[A-Za-z0-9._-]+$' || { echo "alias must be a plain name" >&2; exit 2; }
printf '%s' "$golden" | grep -Eq '^[A-Za-z0-9._-]+(:[A-Za-z0-9._-]+)?$' \
  || { echo "golden must be a local image name" >&2; exit 2; }
command -v tart >/dev/null || { echo "tart not installed" >&2; exit 1; }

vm="pin-hostkey-$$"
cleanup() {
  tart stop "$vm" >/dev/null 2>&1 || true
  tart delete "$vm" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

tart clone "$golden" "$vm"
tart run --no-graphics --net-softnet "$vm" >/dev/null 2>&1 &
ip=""
for _ in $(seq 1 60); do ip="$(tart ip "$vm" 2>/dev/null || true)"; [ -n "$ip" ] && break; sleep 2; done
[ -n "$ip" ] || { echo "no IP for $vm after 120 s" >&2; exit 1; }

key=""
for _ in $(seq 1 60); do
  key="$(ssh-keyscan -T 5 -t ed25519 "$ip" 2>/dev/null | awk '$2 == "ssh-ed25519" { print $2, $3; exit }')"
  [ -n "$key" ] && break
  sleep 2
done
[ -n "$key" ] || { echo "no ed25519 host key from $vm ($ip)" >&2; exit 1; }

dir="$(dirname "$out")"
mkdir -p "$dir"
chmod 700 "$dir"
tmp="$(mktemp "$dir/.known_hosts.XXXXXX")"
printf '%s %s\n' "$alias" "$key" >"$tmp"
chmod 600 "$tmp"
mv -f "$tmp" "$out"
echo "pinned $golden as $alias in $out:"
ssh-keygen -lf "$out"
