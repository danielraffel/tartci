#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
LABEL=com.danielraffel.tartci.stranded-work
AGENTS_DIR="${TARTCI_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
TARGET="$AGENTS_DIR/$LABEL.plist"
LAUNCHCTL="${TARTCI_LAUNCHCTL_BIN:-/bin/launchctl}"
. "$HERE/scripts/launchd_domain_guard.sh"
case "${1:-}" in --install) apply=1;; ""|--plan) apply=0;; *) echo "usage: install_stranded_work_agent.sh [--plan|--install]" >&2; exit 2;; esac
tartci_launchd_domain_guard "$TARGET" "$LAUNCHCTL" || exit 4
rendered="$(mktemp)"; trap 'rm -f "$rendered"' EXIT
python3 "$HERE/scripts/render_launchd_template.py" "$HERE/launchd/$LABEL.plist.template" --set "HOME=$HOME" >"$rendered"
python3 -c 'import plistlib,sys; plistlib.load(open(sys.argv[1], "rb"))' "$rendered"
same=0; [ -f "$TARGET" ] && cmp -s "$rendered" "$TARGET" && same=1
# loaded=1: launchd holds this label FROM $TARGET; loaded=2: from another plist (shadowed).
loaded=0
if held="$("$LAUNCHCTL" print "gui/$(id -u)/$LABEL" 2>/dev/null)"; then
  held_path="$(printf '%s\n' "$held" | sed -n 's/^[[:space:]]*path = //p' | head -1)"
  if [ "$held_path" = "$TARGET" ]; then loaded=1; else loaded=2; fi
fi
if [ "$same" = 1 ] && [ "$loaded" = 1 ]; then echo "stranded-work agent: already installed and loaded"; exit 0; fi
echo "plan: install $TARGET (every 300 seconds)"
[ "$apply" = 1 ] || { echo "(plan only; re-run with --install)"; exit 0; }
mkdir -p "$AGENTS_DIR" "$HOME/Library/Logs/tartci"
[ "$loaded" != 0 ] && "$LAUNCHCTL" bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
install -m 0644 "$rendered" "$TARGET"
"$LAUNCHCTL" bootstrap "gui/$(id -u)" "$TARGET"
"$LAUNCHCTL" kickstart -k "gui/$(id -u)/$LABEL"
echo "stranded-work agent: installed and loaded"
