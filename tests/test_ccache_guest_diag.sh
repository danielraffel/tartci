#!/usr/bin/env bash
# The guest-side TARTCI_DIAG ccache line must resolve ccache the way the build
# does (brew shellenv), because the SSH session's own PATH has no ccache, and
# must print a value for every field, never an empty one.
set -euo pipefail

repo_root="$(cd "$(dirname "$0")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
fail(){ printf 'FAIL: %s\n' "$*" >&2; exit 1; }

mkdir -p "$tmp/prefix/bin" "$tmp/emptyprefix/bin"
cat >"$tmp/prefix/bin/ccache" <<'SH'
#!/bin/sh
case "$1" in
  --version) echo "ccache version 9.9.9"; echo "second line" ;;
  --show-config) echo "(environment) compiler_check = ${CCACHE_COMPILERCHECK:-mtime}" ;;
esac
SH
chmod +x "$tmp/prefix/bin/ccache"
# A fake brew whose shellenv puts its prefix on PATH, as the real one does.
for p in prefix emptyprefix; do
  # shellcheck disable=SC2016 # $PATH is for the generated script
  printf '#!/bin/sh\necho "export PATH=\\"%s/bin:\\$PATH\\""\n' "$tmp/$p" >"$tmp/$p/bin/brew"
  chmod +x "$tmp/$p/bin/brew"
done

run_diag(){
  local brew="$1" snippet
  snippet="$(CCACHE_LAYER_GUEST_BREW="$brew" TARTCI_ROOT="$repo_root" bash -c '
    source "$TARTCI_ROOT/providers/tart-macos/ccache-layer.lib.sh"
    tartci_ccache_layer_guest_diag vm-x')"
  # The SSH session: a bare PATH with no Homebrew and no ccache.
  PATH=/usr/bin:/bin bash -c "$snippet"
}

out="$(run_diag "$tmp/prefix/bin/brew")" || fail "diag exited non-zero"
case "$out" in
  "TARTCI_DIAG ccache-write-isolation=on vm=vm-x ccache=ccache version 9.9.9 compilercheck=content compiler=/"*) ;;
  *) fail "ccache not resolved via brew shellenv: $out" ;;
esac
[ "$(printf '%s\n' "$out" | wc -l)" -eq 1 ] || fail "diag must be one line: $out"

out="$(run_diag "$tmp/emptyprefix/bin/brew")" || fail "absent ccache must not fail"
[ "$out" = "TARTCI_DIAG ccache-write-isolation=on vm=vm-x ccache=absent" ] || fail "absent case: $out"

out="$(run_diag "$tmp/nonexistent/brew")" || fail "missing brew must not fail"
[ "$out" = "TARTCI_DIAG ccache-write-isolation=on vm=vm-x ccache=absent" ] || fail "missing brew: $out"

# The fragment embeds the diag and the chain still reads as one && sequence.
frag="$(TARTCI_ROOT="$repo_root" CACHE_ROOT="$tmp/c" CCACHE_MAX_SIZE=1G TARTCI_CCACHE_WRITE_ISOLATION=1 \
  STATE_DIR="$tmp/s" bash -c '
  event(){ :; }
  source "$TARTCI_ROOT/providers/tart-macos/ccache-layer.lib.sh"
  tartci_ccache_layer_guest_fragments vm-y
  printf "%s" "$CCACHE_LAYER_GUEST_PREP"')"
case "$frag" in *"ccache=absent"*"|| true; } && "|*"ccache=%s compilercheck=%s compiler=%s"*"|| true; } && ") ;; *) fail "PREP lacks the diag" ;; esac
printf 'ok\n'
