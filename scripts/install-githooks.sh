#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
if [ ! -e .git ] || [ ! -x .githooks/pre-push ]; then
  echo "install-githooks: run from a TartCI checkout with an executable pre-push hook" >&2
  exit 1
fi

status=0
current="$(git config --get core.hooksPath)" || status=$?
case "$status" in
  0)
    if [ "$current" = .githooks ]; then
      exit 0
    fi
    echo "install-githooks: core.hooksPath already points elsewhere" >&2
    exit 1
    ;;
  1) git config --local core.hooksPath .githooks ;;
  *) exit "$status" ;;
esac
