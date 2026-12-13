#!/usr/bin/env bash
# Signed JIT runner attestation for a Tart Linux lane (providers/tart-linux/runner.sh).
#
# A workflow job cannot ask GitHub whether its own runner is ephemeral: the
# runners API needs admin, and RUNNER_NAME is whatever the runner registered.
# It can read the GitHub-assigned runner id of its job through the jobs API
# with `actions: read`. So the supervisor, after the guest passed its isolation
# checks and the JIT runner was minted, signs a statement binding that runner
# id to this lane and writes it into the guest. The job verifies the signature
# against a public key the repository holds and compares the runner id with the
# one GitHub reports for the job. A persistent runner, even one registered with
# the same labels and a lookalike name, has a different runner id and no key to
# sign one, so it fails.
#
#   TARTCI_JIT_ATTEST_KEY        path of an ssh ed25519 private key, mode 0600,
#                                that signs every minted runner. Unset: the lane
#                                writes no attestation (the Pulp lanes).
#   TARTCI_JIT_ATTEST_GRACE_SECS seconds past the assignment timeout the
#                                statement stays valid (default 900).
#
# Signature namespace: tartci-jit-attest-v1 (`ssh-keygen -Y sign -n ...`).
# Guest files: /etc/tartci/jit-attestation and /etc/tartci/jit-attestation.sig.

TARTCI_JIT_ATTEST_NAMESPACE="tartci-jit-attest-v1"
# shellcheck disable=SC2034 # read by runner.sh
TARTCI_JIT_ATTEST_GUEST_DIR="/etc/tartci"

tartci_jit_attest_enabled(){ [ -n "${TARTCI_JIT_ATTEST_KEY:-}" ]; }

# Print a problem and return 1 unless the signing key is a regular, non-symlink
# file owned by this user and readable by nobody else.
tartci_jit_attest_key_problem(){
  local key="${TARTCI_JIT_ATTEST_KEY:-}" mode owner
  case "$key" in /*) ;; *) echo "TARTCI_JIT_ATTEST_KEY must be an absolute path"; return 1;; esac
  if [ -L "$key" ] || [ ! -f "$key" ]; then
    echo "TARTCI_JIT_ATTEST_KEY is not a regular file: $key"; return 1
  fi
  # GNU stat first: on Linux `stat -f` is filesystem status and exits 0 with unrelated text; BSD stat rejects -c.
  mode="$(stat -c '%a' "$key" 2>/dev/null || stat -f '%Lp' "$key" 2>/dev/null || true)"
  case "$mode" in 600|400) ;; *) echo "TARTCI_JIT_ATTEST_KEY must be mode 0600 or 0400 (is ${mode:-unknown})"; return 1;; esac
  owner="$(stat -c '%u' "$key" 2>/dev/null || stat -f '%u' "$key" 2>/dev/null || true)"
  [ "$owner" = "$(id -u)" ] || { echo "TARTCI_JIT_ATTEST_KEY is not owned by this user"; return 1; }
  case "${TARTCI_JIT_ATTEST_GRACE_SECS:-900}" in
    ''|*[!0-9]*) echo "TARTCI_JIT_ATTEST_GRACE_SECS must be a whole number of seconds"; return 1;;
  esac
  return 0
}

# tartci_jit_attest_payload REPO LANE RUNNER_ID RUNNER_NAME LABELS GOLDEN ISSUED EXPIRES
# One field per line, fixed order; every value is refused if it could split a line.
tartci_jit_attest_payload(){
  local v
  [ "$#" -eq 8 ] || return 1
  for v in "$@"; do
    case "$v" in ''|*[!A-Za-z0-9._,:/@+-]*) return 1;; esac
  done
  case "$3$7$8" in *[!0-9]*) return 1;; esac
  [ "$3" -gt 0 ] && [ "$8" -gt "$7" ] || return 1
  printf 'tartci-jit-attestation v1\nrepo=%s\nlane=%s\nrunner_id=%s\nrunner_name=%s\nlabels=%s\ngolden=%s\nissued=%s\nexpires=%s\n' "$@"
}

# tartci_jit_attest_sign DIR REPO LANE RUNNER_ID RUNNER_NAME LABELS GOLDEN ASSIGN_TIMEOUT
# Writes DIR/jit-attestation and DIR/jit-attestation.sig. Returns non-zero on any failure.
tartci_jit_attest_sign(){
  local dir="$1" issued expires
  shift
  [ -d "$dir" ] || return 1
  issued="$(date +%s)"
  expires=$(( issued + ${7:-0} + ${TARTCI_JIT_ATTEST_GRACE_SECS:-900} ))
  tartci_jit_attest_payload "$1" "$2" "$3" "$4" "$5" "$6" "$issued" "$expires" \
    >"$dir/jit-attestation" || return 1
  rm -f "$dir/jit-attestation.sig"
  ssh-keygen -q -Y sign -f "$TARTCI_JIT_ATTEST_KEY" -n "$TARTCI_JIT_ATTEST_NAMESPACE" \
    "$dir/jit-attestation" </dev/null >/dev/null 2>&1 || return 1
  [ -s "$dir/jit-attestation.sig" ]
}
