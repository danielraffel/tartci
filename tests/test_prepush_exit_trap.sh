#!/usr/bin/env bash
# scripts/prepush.sh's EXIT trap (cleanup) must exit 0 with an empty or a
# populated pids array, under /bin/bash (3.2 on macOS) and Homebrew bash 5.3.
# Bash 5.3 rejects the `${!pids[@]+"${!pids[@]}"}` idiom once the array holds
# two or more elements ("1 2: invalid variable name"), which turned a passing
# run into exit 1. The test extracts the real cleanup() from prepush.sh so it
# tracks the shipped code.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PREPUSH="$ROOT/scripts/prepush.sh"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/prepush-trap-test.XXXXXX")"
trap 'kill $(jobs -p) 2>/dev/null || true; rm -rf "$WORK"' EXIT

# The function body, from its column-0 opener to the closing brace.
sed -n '/^cleanup() {$/,/^}$/p' "$PREPUSH" > "$WORK/cleanup.inc"
if [ ! -s "$WORK/cleanup.inc" ]; then
  echo "FAIL: could not find cleanup() in $PREPUSH" >&2
  exit 1
fi

# Runs the trap in a fresh shell with the given mode and checks exit 0.
# mode: empty      - pids=() (fast path when nothing was launched)
#       populated  - three background jobs, the first two already reaped
#                    (done flag set), the third still running at exit
run_case() { # run_case <bash> <mode>
  local bash_bin="$1" mode="$2" harness rc
  harness="$WORK/harness.$(basename "$(dirname "$bash_bin")")-$mode.sh"
  {
    echo 'set -euo pipefail'
    echo "logdir=\"$WORK/logdir-\$\$\"; mkdir -p \"\$logdir\""
    echo 'pids=(); done_flags=()'
    cat "$WORK/cleanup.inc"
    echo 'trap cleanup EXIT'
    if [ "$mode" = populated ]; then
      echo 'sleep 60 & pids+=("$!")'
      echo 'sleep 60 & pids+=("$!")'
      echo 'sleep 60 & pids+=("$!")'
      echo 'done_flags[0]=1; done_flags[1]=1'
      # shellcheck disable=SC2016  # the expansions belong to the generated harness
      echo 'kill "${pids[0]}" "${pids[1]}" 2>/dev/null; wait "${pids[0]}" "${pids[1]}" 2>/dev/null || true'
    fi
    echo 'echo body-done'
  } > "$harness"

  set +e
  "$bash_bin" "$harness" > "$WORK/out.$$" 2>&1
  rc=$?
  set -e
  if [ "$rc" -ne 0 ]; then
    echo "FAIL: $bash_bin ($mode) exited $rc; output:" >&2
    cat "$WORK/out.$$" >&2
    return 1
  fi
  if ! grep -q '^body-done$' "$WORK/out.$$"; then
    echo "FAIL: $bash_bin ($mode) did not reach the body" >&2
    cat "$WORK/out.$$" >&2
    return 1
  fi
  echo "ok: $bash_bin ($mode) exit 0"
}

bashes=(/bin/bash)
if command -v brew >/dev/null 2>&1; then
  brew_bash="$(brew --prefix 2>/dev/null)/bin/bash"
  if [ -x "$brew_bash" ]; then
    bashes+=("$brew_bash")
  fi
fi

failures=0
for b in "${bashes[@]}"; do # bash32-lint: nonempty /bin/bash is always the first entry
  for mode in empty populated; do
    run_case "$b" "$mode" || failures=$((failures + 1))
  done
done

if [ "$failures" -ne 0 ]; then
  echo "FAIL: $failures prepush exit-trap case(s) failed" >&2
  exit 1
fi
echo "ok: prepush exit trap passes under each bash tried"
