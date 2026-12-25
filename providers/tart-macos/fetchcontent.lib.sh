# shellcheck shell=bash
# Stable FetchContent sources for a VM mount (scripts/fetchcontent_snapshot.py).
# Host builds rewrite git metadata in the live cache at any time, so a guest
# must never copy from it.
_TARTCI_FETCHCONTENT_SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../scripts" && pwd)"

# tartci_fetchcontent_snapshot SOURCE_ROOT
# Sets FETCHCONTENT_MOUNT_ROOT to the directory to mount. Returns 75 when the
# sources kept changing and 1 when no snapshot could be made; there is then
# nothing safe to mount and the caller must not boot.
# shellcheck disable=SC2034 # read by the callers
tartci_fetchcontent_snapshot(){
  local rc=0
  FETCHCONTENT_MOUNT_ROOT=""
  mkdir -p "$1" || return 1
  FETCHCONTENT_MOUNT_ROOT="$(python3 "$_TARTCI_FETCHCONTENT_SCRIPTS/bounded_command.py" \
    --timeout "${TARTCI_FETCHCONTENT_SNAPSHOT_TIMEOUT_SECS:-180}" \
    --operation fetchcontent_snapshot -- \
    python3 "$_TARTCI_FETCHCONTENT_SCRIPTS/fetchcontent_snapshot.py" prepare "$1")" || rc=$?
  [ "$rc" -eq 0 ] && [ -d "$FETCHCONTENT_MOUNT_ROOT" ] && return 0
  FETCHCONTENT_MOUNT_ROOT=""
  [ "$rc" -eq 75 ] && return 75
  return 1
}
