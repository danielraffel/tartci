#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PROFILE="$ROOT/profiles/m5studio-macos-fleet.toml"
RUNNER="$ROOT/providers/tart-macos/runner.sh"
LANES="$ROOT/scripts/macos_fleet_lanes.py"

grep -q 'signing_secrets_root = "/Users/danielraffel/.config/pulp/secrets"' "$PROFILE"
grep -q 'signing_keychain_root = "/Users/danielraffel/Library/Keychains"' "$PROFILE"
grep -q 'TARTCI_SIGNING_SECRETS_ROOT' "$LANES"
grep -q 'TARTCI_SIGNING_KEYCHAIN_ROOT' "$LANES"
grep -q 'signing-secrets:' "$RUNNER"
grep -q 'signing-keychains:' "$RUNNER"
grep -q 'no Developer ID Application identity in the dedicated keychain' "$RUNNER"
grep -q "signing-preflight.sh'; fi" "$RUNNER"

echo "spectr signing provisioning contract: ok"
