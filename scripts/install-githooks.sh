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
  1) ;;
  *) exit "$status" ;;
esac

status=0
worktree_config="$(git config --local --bool --get extensions.worktreeConfig)" || status=$?
case "$status" in
  0|1) ;;
  *) exit "$status" ;;
esac
if [ "$worktree_config" != true ]; then
  # Enabling worktreeConfig makes these main-worktree settings visible to siblings.
  status=0
  git config --local --includes --get core.worktree >/dev/null || status=$?
  case "$status" in
    0)
      echo "install-githooks: move core.worktree to the main worktree config before enabling worktreeConfig" >&2
      exit 1
      ;;
    1) ;;
    *) exit "$status" ;;
  esac
  status=0
  bare="$(git config --local --includes --bool --get core.bare)" || status=$?
  case "$status" in
    0|1) ;;
    *) exit "$status" ;;
  esac
  if [ "$bare" = true ]; then
    echo "install-githooks: move core.bare to the main worktree config before enabling worktreeConfig" >&2
    exit 1
  fi
  git config --local extensions.worktreeConfig true
fi
git config --worktree core.hooksPath .githooks
