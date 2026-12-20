#!/usr/bin/env bash
set -euo pipefail

# Run before checkout, including when an older workflow selects build labels.
if [ "${GITHUB_REPOSITORY:-}" = danielraffel/spectr ]; then
  case "${GITHUB_WORKFLOW:-}" in
    'Spectr Release'|'Spectr Intel installer backfill')
      echo 'tartci: this runner cannot sign; use the host-native spectr-release runner' >&2
      exit 78
      ;;
  esac
fi
