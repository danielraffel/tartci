#!/usr/bin/env bash
set -euo pipefail

exec "$TARTCI_RELEASE_PYTHON" "$TARTCI_RELEASE_PREFLIGHT" \
  --job-start --runner-dir "$TARTCI_RELEASE_RUNNER_DIR" \
  --pulp "$TARTCI_RELEASE_PULP" --github-cli "$TARTCI_RELEASE_GITHUB_CLI" \
  --pulp-root "$TARTCI_RELEASE_PULP_ROOT"
