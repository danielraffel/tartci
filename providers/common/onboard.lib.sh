# tartci host onboarding helpers — persist the derived role and prove the host
# is governed. Sourced by `tartci setup`; kept in a lib so it is unit-testable.
# shellcheck shell=bash

# Persist the host's governance role so a re-image / rename can't silently
# re-classify it. If ~/.config/tartci/role already exists it wins (operator
# intent); otherwise write the role host_profile derives from cores + model.
tartci_onboard_role() {
  local root="$1"
  local role_file="${TARTCI_ROLE_FILE:-$HOME/.config/tartci/role}"
  if [ -f "$role_file" ]; then
    printf 'role: %s (from %s)\n' "$(cat "$role_file")" "$role_file"
    return 0
  fi
  local role
  role="$(python3 "$root/scripts/host_profile.py" --json 2>/dev/null \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["role"])' 2>/dev/null)"
  if [ -n "$role" ]; then
    mkdir -p "$(dirname "$role_file")"
    printf '%s\n' "$role" > "$role_file"
    printf 'role: %s (auto-derived -> %s)\n' "$role" "$role_file"
    return 0
  fi
  printf 'role: could not derive (host_profile unavailable)\n'
  return 1
}

# Verification gate: the host is onboarded only if the profile advertises a
# build budget AND the lease store answers. Returns non-zero on failure so
# `tartci setup` surfaces a half-provisioned host instead of reporting success.
tartci_onboard_verify() {
  local root="$1" rc=0 jobs
  printf 'verify:\n'
  jobs="$(python3 "$root/scripts/host_profile.py" 2>/dev/null \
    | awk -F= '/^PULP_BUILD_JOBS=/{print $2; exit}')"
  if [ -n "$jobs" ] && [ "$jobs" -ge 1 ] 2>/dev/null; then
    printf '  host-profile: PULP_BUILD_JOBS=%s ok\n' "$jobs"
  else
    printf '  host-profile: did not emit a build budget FAIL\n'; rc=1
  fi
  if python3 "$root/scripts/leases.py" status >/dev/null 2>&1; then
    printf '  lease store: healthy ok\n'
  else
    printf '  lease store: unavailable FAIL\n'; rc=1
  fi
  if [ "$rc" -eq 0 ]; then
    printf '  host onboarded: role persisted + lease governor active\n'
  fi
  return "$rc"
}

# A host with no prior pool state joins paused (Orchard: `--workers-start-paused`):
# pool-state "draining" plus participation 0, the same two records `tartci pool
# drain` writes, so an unproven host admits nothing until `tartci pool undrain`.
# Any existing state or participation record means the host has a pool history
# and is left exactly as found, so re-running setup never changes a serving,
# drained or opted-out host. Writes only the two files: no launchctl, no lock.
# The paths are TARTCI_POOL_STATE_FILE and TARTCI_POOL_PARTICIPATION_FILE, the
# ones providers/common/pool.lib.sh reads.
tartci_onboard_join_paused() {
  local state_f="${TARTCI_POOL_STATE_FILE:-$HOME/.config/tartci/pool-state}"
  local part_f="${TARTCI_POOL_PARTICIPATION_FILE:-$HOME/.config/tartci/native-build-participation}"
  if [ -e "$state_f" ] || [ -L "$state_f" ] || [ -e "$part_f" ] || [ -L "$part_f" ]; then
    printf 'pool: existing state kept (not changed by setup)\n'
    return 0
  fi
  # A host that already has runner LaunchAgents has served: it is not a first
  # install even if its pool files were lost, so setup must not drain it.
  # (The fleet receipt does not count: the fleet installer runs before setup.)
  local agents_dir="${TARTCI_ONBOARD_AGENTS_DIR:-$HOME/Library/LaunchAgents}" plist base
  for plist in "$agents_dir"/*.plist; do
    [ -e "$plist" ] || continue
    base="$(basename "$plist" .plist)"
    case "$base" in
      com.danielraffel.pulp.tart-runner|com.danielraffel.pulp.tart-runner-*|\
      com.danielraffel.pulp.qemu-runner|com.danielraffel.pulp.qemu-runner-*|\
      com.danielraffel.forge.tart-runner-*|com.danielraffel.vellum.tart-runner-*|\
      com.danielraffel.tartci.tart-runner-*|actions.runner.*)
        printf 'pool: runner agents already installed (%s); existing host kept as is\n' "$base"
        return 0 ;;
    esac
  done
  mkdir -p "$(dirname "$state_f")" "$(dirname "$part_f")" || return 1
  # Participation first, like drain: native leases close before admission does.
  printf '0\n' > "$part_f.tmp.$$" && mv -f "$part_f.tmp.$$" "$part_f" || return 1
  printf 'draining\n' > "$state_f.tmp.$$" && mv -f "$state_f.tmp.$$" "$state_f" || return 1
  printf 'pool: new host joins paused (draining); admit work with: tartci pool undrain\n'
}
