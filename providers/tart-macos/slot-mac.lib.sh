#!/usr/bin/env bash

# Tart has no explicit MAC argument in `tart set`. Persisting macAddress in the
# cloned VM config gives each launchd slot one identity across every boot.
tartci_slot_mac() {
  local host="${1:-$(hostname -s)}" slot="${2:-${RUNNER_NAME:-lane}-${SLOT:-1}}" digest first
  digest="$(printf '%s\n' "$host|$slot" | shasum -a 256 | awk '{print $1}')" || return 1
  first=$((16#${digest:0:2}))
  first=$(( (first & 252) | 2 ))
  printf '%02x:%s:%s:%s:%s:%s\n' "$first" "${digest:2:2}" "${digest:4:2}" \
    "${digest:6:2}" "${digest:8:2}" "${digest:10:2}"
}

tartci_set_tart_vm_mac() {
  local vm="$1" mac="${2:-}" config="${TART_HOME:?}/$1/config.json" python
  [ -n "$mac" ] || mac="$(tartci_slot_mac)" || return 1
  [ -f "$config" ] || { printf 'Tart VM config not found: %s\n' "$config" >&2; return 1; }
  python="$(command -v python3)" || return 1
  "$python" - "$config" "$mac" <<'PY'
import json
import os
import sys
import tempfile

path, mac = sys.argv[1:]
with open(path, encoding="utf-8") as handle:
    config = json.load(handle)
config["macAddress"] = mac
directory = os.path.dirname(path)
fd, temporary = tempfile.mkstemp(prefix=".config.json.", dir=directory, text=True)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(config, handle, separators=(",", ":"), sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
finally:
    if os.path.exists(temporary):
        os.unlink(temporary)
PY
}
