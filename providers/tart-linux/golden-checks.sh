#!/usr/bin/env bash
# Run inside a fresh Linux guest, before its runner is registered
# (providers/tart-linux/runner.sh, TARTCI_LINUX_GOLDEN_CHECKS=fleet-ci).
#
# Usage: golden-checks.sh fleet-ci MIN_RUNNER_VERSION SUPERVISOR_KEY_BLOB
#
# fleet-ci is what a small Python and shell repository's `ci` workflow needs
# from the golden, checked on every boot so a re-baked or drifted golden is
# refused before a job lands on it instead of failing the job:
#
#   * jq, gh, git, bash, sudo without a password, and usermod;
#   * curl and ssh-keygen, which a job's JIT attestation preflight runs;
#   * a python3 of 3.11 or newer (tomllib), for jobs that run the image's own
#     interpreter;
#   * Ubuntu 24.04 on aarch64. Python 3.9 and 3.11 come from setup-python at
#     job time, and actions/python-versions publishes 3.9 for arm64 Linux only
#     as linux-24.04-arm64 (3.9.25), so this is what makes 3.9 installable;
#   * the Actions runner at ~/actions-runner, at MIN_RUNNER_VERSION or newer,
#     never configured (no .runner or .credentials left from a registration);
#   * no credential in the account's home: no git, gh, netrc or docker
#     credentials and no SSH private key;
#   * across every AuthorizedKeysFile sshd reads (sshd -T), exactly one key,
#     the supervisor's (SUPERVISOR_KEY_BLOB, the base64 field of its public
#     key).
#
# Prints TARTCI_GOLDEN_CHECK lines; exits 1 when any check fails and 2 on bad
# arguments. The supervisor discards the VM without registering a runner.
set -uo pipefail

set_name="${1:-}"
min_runner="${2:-}"
supervisor_key="${3:-}"
[ "$set_name" = fleet-ci ] || { echo "TARTCI_GOLDEN_CHECK FAIL unknown check set: ${set_name:-<empty>}"; exit 2; }
case "$min_runner" in
  [0-9]*.[0-9]*.[0-9]*) ;;
  *) echo "TARTCI_GOLDEN_CHECK FAIL minimum runner version must be X.Y.Z: ${min_runner:-<empty>}"; exit 2 ;;
esac

case "$supervisor_key" in
  ''|*[!A-Za-z0-9+/=]*) echo "TARTCI_GOLDEN_CHECK FAIL supervisor key must be a base64 public key blob"; exit 2 ;;
esac

failed=0
ok() { printf 'TARTCI_GOLDEN_CHECK ok %s\n' "$*"; }
bad() { printf 'TARTCI_GOLDEN_CHECK FAIL %s\n' "$*"; failed=1; }

# version_at_least HAVE WANT: both dotted numeric, compared field by field.
version_at_least() {
  awk -v have="$1" -v want="$2" 'BEGIN {
    nh = split(have, h, "."); nw = split(want, w, ".")
    n = (nh > nw) ? nh : nw
    for (i = 1; i <= n; i++) {
      a = (i <= nh) ? h[i] + 0 : 0; b = (i <= nw) ? w[i] + 0 : 0
      if (a > b) exit 0
      if (a < b) exit 1
    }
    exit 0
  }'
}

for tool in jq gh git bash usermod curl ssh-keygen shellcheck; do
  if command -v "$tool" >/dev/null 2>&1; then ok "$tool $(command -v "$tool")"; else bad "$tool not installed"; fi
done
if sudo -n true 2>/dev/null; then ok "passwordless sudo"; else bad "sudo needs a password"; fi

py="$(python3 -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null || true)"
if [ -n "$py" ] && version_at_least "$py" 3.11.0; then ok "python3 $py"; else bad "python3 is ${py:-missing}, need 3.11 or newer"; fi

os_release="${TARTCI_GOLDEN_OS_RELEASE:-/etc/os-release}"  # tests point this at a fixture
# shellcheck source=/dev/null
os_id="$(. "$os_release" 2>/dev/null && printf '%s %s' "${ID:-}" "${VERSION_ID:-}")"
arch="$(uname -m)"
if [ "$os_id" = "ubuntu 24.04" ] && [ "$arch" = aarch64 ]; then
  ok "ubuntu 24.04 aarch64 (setup-python 3.9 and 3.11 available)"
else
  bad "os is '${os_id:-unknown}' on $arch; setup-python 3.9 needs ubuntu 24.04 aarch64"
fi

listener="$HOME/actions-runner/bin/Runner.Listener"
runner_version="$("$listener" --version 2>/dev/null | tr -d '[:space:]' || true)"
case "$runner_version" in
  [0-9]*.[0-9]*.[0-9]*)
    if version_at_least "$runner_version" "$min_runner"; then
      ok "actions runner $runner_version (minimum $min_runner)"
    else
      bad "actions runner $runner_version is older than $min_runner"
      # Structured, for the supervisor's runner breaker: the version the golden carries.
      echo "TARTCI_GOLDEN_CHECK RUNNER_BELOW_FLOOR version=$runner_version"
    fi
    ;;
  *) bad "actions runner version unreadable at $listener" ;;
esac
for leftover in "$HOME/actions-runner/.runner" "$HOME/actions-runner/.credentials"; do
  if [ -e "$leftover" ]; then bad "runner registration left in the golden: $leftover"; fi
done

credentials=0
for secret in "$HOME/.git-credentials" "$HOME/.config/gh/hosts.yml" "$HOME/.netrc" \
  "$HOME/.docker/config.json" "$HOME/.config/git/credentials"; do
  if [ -e "$secret" ]; then bad "credential file in the golden: $secret"; credentials=1; fi
done
for key in "$HOME"/.ssh/id_*; do
  [ -e "$key" ] || continue
  case "$key" in *.pub) continue ;; esac
  bad "SSH private key in the golden: $key"; credentials=1
done
[ "$credentials" = 1 ] || ok "no credentials in $HOME"

# Every file sshd reads authorized keys from (AuthorizedKeysFile may name
# several, e.g. authorized_keys2), with %h, %u and %% expanded and relative
# paths taken from the home directory, as sshd does.
user="$(id -un)"
key_files="$(sudo -n sshd -T 2>/dev/null | awk '$1 == "authorizedkeysfile" { for (i = 2; i <= NF; i++) print $i }')"
if [ -z "$key_files" ]; then
  bad "sshd -T did not report AuthorizedKeysFile"
else
  keys=""
  while IFS= read -r spec; do
    [ "$spec" = none ] && continue
    path="$(printf '%s' "$spec" | sed -e "s|%h|$HOME|g" -e "s|%u|$user|g" -e 's|%%|%|g')"
    case "$path" in /*) ;; *) path="$HOME/$path" ;; esac
    [ -f "$path" ] || continue
    keys="$keys$(grep -Ev '^[[:space:]]*(#|$)' "$path" 2>/dev/null || true)
"
  done <<EOF_FILES
$key_files
EOF_FILES
  key_count="$(printf '%s' "$keys" | grep -c . || true)"
  if [ "$key_count" = 1 ] && printf '%s' "$keys" | awk -v k="$supervisor_key" '{ for (i = 1; i <= NF; i++) if ($i == k) found = 1 } END { exit !found }'; then
    ok "authorized keys (all AuthorizedKeysFile paths) hold only the supervisor's key"
  else
    bad "authorized keys must be exactly the supervisor's key across $(printf '%s' "$key_files" | tr '\n' ' ')(found $key_count key(s))"
  fi
fi

exit "$failed"
