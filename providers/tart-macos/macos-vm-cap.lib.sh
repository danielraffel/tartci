# tartci Part F — live, GUI-adjustable host-wide macOS VM cap + cross-lane mutex.
# shellcheck shell=bash
# Sourced into the tart-macos provider's loop (and unit-tested standalone).
# macOS has no flock(1), so the host-wide lock is a mkdir mutex with dead-holder
# stealing and a fail-OPEN timeout (a stuck lock must never starve the gate).

: "${TARTCI_MACOS_CAP_FILE:=$HOME/.config/tartci/macos-vm-cap}"
: "${TARTCI_MACOS_LOCKDIR:=$HOME/.config/tartci/macos-vm.lock.d}"
: "${TARTCI_MACOS_RESV_DIR:=$HOME/.config/tartci/macos-vm-reservations}"
: "${TARTCI_MACOS_RESV_TTL:=7200}"   # prune a reservation older than this (crash safety); a running job renews its own
: "${TARTCI_MACOS_LOCK_TRIES:=30}"   # × 0.5s ≈ 15s before failing open
: "${TARTCI_MACOS_HARD_MAX:=2}"      # Apple allows 2 macOS guests/host — a hard ceiling no source may exceed

# Effective cap: live from the GUI-written file if it holds a valid int >=1,
# else the static $CAP the runner started with. Clamped to [1, HARD_MAX] so a
# stale/garbage/fat-fingered cap file (e.g. "20") can never drive boot thrash
# past Apple's 2-guest virtualization limit.
tartci_effective_cap(){
  local c="${CAP:-2}" v
  if [ -r "$TARTCI_MACOS_CAP_FILE" ]; then
    v="$(tr -dc '0-9' < "$TARTCI_MACOS_CAP_FILE" 2>/dev/null | head -c 2)"
    if [ -n "$v" ] && [ "$v" -ge 1 ] 2>/dev/null; then c="$v"; fi
  fi
  tartci_clamp_macos_cap "$c"
}

tartci_clamp_macos_cap(){
  local c="$1"
  case "$c" in ""|*[!0-9]*) c=1;; esac
  [ "$c" -ge 1 ] 2>/dev/null || c=1
  [ "$c" -le "$TARTCI_MACOS_HARD_MAX" ] 2>/dev/null || c="$TARTCI_MACOS_HARD_MAX"
  printf '%s' "$c"
}

tartci_publish_startup_macos_cap(){
  local store="${TARTCI_LEASE_DIR:-$HOME/.tartci/state/leases}" cap started tmp receipt
  store="${store/#\~\//$HOME/}"
  case "$RUNNER_NAME" in ''|*/*) return 1 ;; esac
  started="$(unset TZ; LC_ALL=C LANG=C tartci_pid_token "$$")"
  [ -n "$started" ] || return 1
  mkdir -p "$store" || return 1
  receipt="$store/macos-cap.$RUNNER_NAME.${LOOP:-1}.receipt"
  tmp="$(mktemp "$receipt.tmp.XXXXXX")" || return 1
  cap="$(tartci_clamp_macos_cap "${CAP:-2}")"
  if printf '%s %s %s\n' "${cap#"${cap%%[!0]*}"}" "$$" "$started" >"$tmp" &&
     mv -f "$tmp" "$receipt"; then
    return 0
  fi
  rm -f "$tmp"
  return 1
}

# A process's start time with the spaces removed ("Mon Nov  3 10:00:00 2026" →
# "MonNov310:00:002026"), or empty when the process is gone. Paired with the pid
# it identifies a process across pid reuse.
tartci_pid_token(){ ps -o lstart= -p "$1" 2>/dev/null | tr -d ' \t'; }

# Count live reservations = macOS slots claimed by in-flight boots/jobs. Each
# reservation file holds "<owner-supervisor-pid> <start-token> <epoch>" (an older
# "<pid> <epoch>" file has no token and is still read). Prune any whose owner
# process is dead (crash / reload-mid-job → the VM is already gone), whose pid
# now belongs to a different process (start token differs: the pid was reused),
# that is older than the TTL backstop, or that is empty/garbage — so an orphaned
# reservation can't dark the gate (critical at cap=1).
tartci_active_reservations(){
  local now line pid tok ts live n=0 f
  now="$(date +%s)"
  [ -d "$TARTCI_MACOS_RESV_DIR" ] || { printf 0; return; }
  for f in "$TARTCI_MACOS_RESV_DIR"/resv.*; do
    [ -e "$f" ] || continue
    line="$(cat "$f" 2>/dev/null || echo)"
    if [ -z "$line" ]; then rm -f "$f" 2>/dev/null; continue; fi
    read -r pid tok ts _ <<<"$line"
    if [ -z "$ts" ]; then ts="$tok"; tok=""; fi
    if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then rm -f "$f" 2>/dev/null; continue; fi
    if [ -n "$pid" ] && [ -n "$tok" ]; then
      live="$(tartci_pid_token "$pid")"
      if [ -n "$live" ] && [ "$live" != "$tok" ]; then rm -f "$f" 2>/dev/null; continue; fi
    fi
    case "$ts" in ""|*[!0-9]*) ts=0;; esac
    if [ $(( now - ts )) -gt "$TARTCI_MACOS_RESV_TTL" ]; then rm -f "$f" 2>/dev/null; continue; fi
    n=$((n+1))
  done
  printf '%s' "$n"
}

# Restamp this supervisor's own reservation once it is half its lifetime old, so
# a job longer than TARTCI_MACOS_RESV_TTL keeps its slot counted. Only a live
# supervisor watching a job calls it, so the TTL still ends an abandoned one.
tartci_renew_macos_slot(){
  local resv="$1" pid tok ts now tmp
  [ -n "$resv" ] && [ -f "$resv" ] || return 0
  read -r pid tok ts _ <"$resv" 2>/dev/null || true
  [ "${pid:-}" = "$$" ] || return 0
  case "${ts:-}" in ''|*[!0-9]*) return 0 ;; esac
  now="$(date +%s)"
  [ $(( (now - ts) * 2 )) -gt "$TARTCI_MACOS_RESV_TTL" ] || return 0
  # Not named resv.*: no reader may count the half-made copy.
  tmp="$TARTCI_MACOS_RESV_DIR/.renew.$$"
  if printf '%s %s %s' "$pid" "$tok" "$now" >"$tmp" 2>/dev/null; then
    mv -f "$tmp" "$resv" 2>/dev/null || rm -f "$tmp" 2>/dev/null || true
  fi
  return 0
}

# Count live reservations WITHOUT pruning, for reporting and for decisions taken
# outside the host lock. tartci_claim_macos_slot creates a reservation empty
# (mktemp) and writes it a moment later, so an unlocked pruner could delete a
# sibling's reservation in that window; this reader only skips what it cannot
# read. The same liveness rules as tartci_active_reservations otherwise.
tartci_count_reservations(){
  local now line pid tok ts live n=0 f
  now="$(date +%s)"
  [ -d "$TARTCI_MACOS_RESV_DIR" ] || { printf 0; return; }
  for f in "$TARTCI_MACOS_RESV_DIR"/resv.*; do
    [ -e "$f" ] || continue
    line="$(cat "$f" 2>/dev/null || echo)"
    [ -n "$line" ] || continue
    read -r pid tok ts _ <<<"$line"
    if [ -z "$ts" ]; then ts="$tok"; tok=""; fi
    if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then continue; fi
    if [ -n "$pid" ] && [ -n "$tok" ]; then
      live="$(tartci_pid_token "$pid")"
      if [ -n "$live" ] && [ "$live" != "$tok" ]; then continue; fi
    fi
    case "$ts" in ""|*[!0-9]*) ts=0;; esac
    [ $(( now - ts )) -le "$TARTCI_MACOS_RESV_TTL" ] || continue
    n=$((n+1))
  done
  printf '%s' "$n"
}

# Atomic host-wide lock via mkdir. Steals a dead holder's lock. Returns 1 (fail
# open) after the timeout so a pathological lock never blocks booting forever.
tartci_lock(){
  local lpid
  for _ in $(seq 1 "$TARTCI_MACOS_LOCK_TRIES"); do
    if mkdir "$TARTCI_MACOS_LOCKDIR" 2>/dev/null; then echo $$ > "$TARTCI_MACOS_LOCKDIR/pid" 2>/dev/null; return 0; fi
    lpid="$(cat "$TARTCI_MACOS_LOCKDIR/pid" 2>/dev/null)"
    if [ -n "$lpid" ] && ! kill -0 "$lpid" 2>/dev/null; then
      # Steal a DEAD holder's lock atomically: `mv` can only succeed for ONE
      # racer (the source can be renamed exactly once), so two waiters can't both
      # rm a live holder's freshly-created lockdir and both enter the CS. The
      # loser's mv fails (source already gone) → it just retries mkdir next pass.
      mv "$TARTCI_MACOS_LOCKDIR" "$TARTCI_MACOS_LOCKDIR.dead.$$" 2>/dev/null \
        && rm -rf "$TARTCI_MACOS_LOCKDIR.dead.$$" 2>/dev/null
      continue
    fi
    sleep 0.5
  done
  return 1
}
tartci_unlock(){ rm -rf "$TARTCI_MACOS_LOCKDIR" 2>/dev/null || true; }

# Claim a macOS VM slot if the host is under the effective cap. Echoes a
# reservation file path on success (caller MUST rm it when the job ends); echoes
# nothing when full. Uses max(running VMs, outstanding reservations) so a VM
# that's booting-but-not-yet-listed still counts.
#
# The running count comes from the optional second argument (the caller's
# inventory reading, taken before the lock so a slow `tart list` never holds the
# host-wide mutex), else from `running_macos_vms` (runner.sh provides it).
# Refuse an unreadable inventory. Reservations track our claims, but cannot
# establish that Tart or the volume is healthy enough to start another clone.
tartci_claim_macos_slot(){
  local cap="$1" running="${2:-}" reserv resv locked=0
  mkdir -p "$TARTCI_MACOS_RESV_DIR" 2>/dev/null || true
  if [ -z "$running" ]; then
    if command -v running_macos_vms >/dev/null 2>&1; then running="$(running_macos_vms)"; else running=unknown; fi
  fi
  case "$running" in ''|*[!0-9]*) return 0 ;; esac
  tartci_lock && locked=1
  reserv="$(tartci_active_reservations)"
  [ "${reserv:-0}" -gt "${running:-0}" ] && running="$reserv"
  if [ "${running:-0}" -lt "$cap" ]; then
    # Stamp the OWNING supervisor PID ($$ is the parent shell even inside this
    # command-substitution subshell) so a dead owner's slot can be reclaimed.
    resv="$(mktemp "$TARTCI_MACOS_RESV_DIR/resv.XXXXXX" 2>/dev/null)"
    if [ -n "$resv" ]; then
      printf '%s %s %s' "$$" "$(tartci_pid_token "$$")" "$(date +%s)" > "$resv" 2>/dev/null || true
      printf '%s' "$resv"
    else
      # FS failure (disk full / unwritable config dir): fail OPEN. Never dark a
      # REQUIRED gate on a transient disk hiccup — boot with an untracked slot;
      # Apple's 2-guest limit still backstops actual oversubscription. The sentinel
      # path doesn't exist, so the caller's `rm -f` is a harmless no-op and
      # tartci_active_reservations never counts it.
      printf '%s' "$TARTCI_MACOS_RESV_DIR/resv.failopen.$$"
    fi
  fi
  [ "$locked" = 1 ] && tartci_unlock
  return 0
}
