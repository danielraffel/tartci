#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
if [ ! -e .git ]; then
  echo "install-githooks: run from a TartCI checkout" >&2
  exit 1
fi

status=0
current="$(git config --get core.hooksPath)" || status=$?
case "$status" in
  0)
    printf 'install-githooks: pre-push hook is inactive because core.hooksPath is set to "%s"\n' "$current"
    exit 0
    ;;
  1) ;;
  *) exit "$status" ;;
esac

hooks="$(git rev-parse --git-common-dir)/hooks"
hook="$hooks/pre-push"
marker='# Managed by TartCI scripts/install-githooks.sh'
replace=0
if [ -e "$hook" ] || [ -L "$hook" ]; then
  if [ -L "$hook" ] || [ ! -f "$hook" ] || ! grep -qxF "$marker" "$hook"; then
    printf 'install-githooks: keeping existing pre-push hook at %s\n' "$hook"
    exit 0
  fi
  replace=1
fi

mkdir -p "$hooks"
candidate="$(mktemp "$hooks/.tartci-pre-push.XXXXXX")"
trap 'rm -f "$candidate"' EXIT
printf '#!/bin/sh\n%s\n' "$marker" >"$candidate"
cat >>"$candidate" <<'SH'
run_gate=0
while read -r local_ref local_oid remote_ref remote_oid extra; do
  if [ -z "$remote_oid" ] || [ -n "$extra" ]; then
    echo "pre-push: invalid ref update from Git" >&2
    exit 1
  fi
  [ "$local_ref" != '(delete)' ] || continue
  [ "$local_oid" != "$remote_oid" ] || continue
  run_gate=1
  case "$remote_ref" in refs/heads/*) ;; *) continue ;; esac
  case "$remote_oid" in *[!0]*) ;; *) continue ;; esac
  if ! git merge-base --is-ancestor "$remote_oid" "$local_oid" 2>/dev/null; then
    branch="${remote_ref#refs/heads/}"
    echo "pre-push: refusing to rewrite $remote_ref: $remote_oid is not an ancestor of what you are pushing." >&2
    echo "A rebase or force-push rewrites history; a rebase once silently dropped approved code." >&2
    echo "next_action: git fetch origin && git merge origin/$branch (merge, never rebase), then push again without --force" >&2
    exit 1
  fi
done
if [ "$run_gate" = 1 ] && [ -f scripts/prepush.sh ]; then
  exec ./scripts/prepush.sh
fi
SH
chmod 755 "$candidate"
if [ "$replace" = 1 ]; then
  mv -f "$candidate" "$hook"
else
  mv -n "$candidate" "$hook"
  if [ -e "$candidate" ]; then
    printf 'install-githooks: keeping existing pre-push hook at %s\n' "$hook"
  fi
fi
