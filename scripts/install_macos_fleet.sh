#!/usr/bin/env bash
# Install one rendered dynamic macOS fleet profile while host admission is off.
set -euo pipefail

DEFAULT_TARTCI_REPOSITORY="Generous-Corp/tartci"
LEGACY_TARTCI_REPOSITORY="danielraffel/tartci"
REQUESTED_TARTCI_REPOSITORY="${GH_REPO:-}"
case "$REQUESTED_TARTCI_REPOSITORY" in
  "") TARTCI_REPOSITORY="$DEFAULT_TARTCI_REPOSITORY" ;;
  "$DEFAULT_TARTCI_REPOSITORY"|"$LEGACY_TARTCI_REPOSITORY") TARTCI_REPOSITORY="$REQUESTED_TARTCI_REPOSITORY" ;;
  *) echo "fleet install refuses unsupported TartCI repository identity: $REQUESTED_TARTCI_REPOSITORY" >&2; exit 3 ;;
esac
TARTCI_REPOSITORY_URL="https://github.com/$(printf '%s' "$TARTCI_REPOSITORY" | tr '[:upper:]' '[:lower:]').git"

APPLY=0
PREFLIGHT_ONLY=0
SKIP_PREFLIGHT=0
CONFIG=""
SUPPORT_MANIFEST=""
SUPPORT_SOURCE=""
LAUNCH_HELPER_SOURCE=""
LAUNCHER_LAYOUT=""
LAUNCH_SET_IDENTITY=""
LAUNCH_SET_KEYCHAIN=""
USAGE="usage: tartci fleet-macos install CONFIG [--support-source PATH] [--support-manifest PATH] [--launch-helper-source PATH] [--launcher-layout v1|v2] [--launch-set-identity ID --launch-set-keychain PATH] [--preflight|--skip-preflight] [--apply]"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --preflight) PREFLIGHT_ONLY=1 ;;
    --skip-preflight) SKIP_PREFLIGHT=1 ;;
    --support-manifest)
      shift
      [ "$#" -gt 0 ] || { echo "--support-manifest requires a path" >&2; exit 2; }
      SUPPORT_MANIFEST="$1"
      ;;
    --support-source)
      shift
      [ "$#" -gt 0 ] || { echo "--support-source requires a path" >&2; exit 2; }
      SUPPORT_SOURCE="$1"
      ;;
    --launch-helper-source)
      shift
      [ "$#" -gt 0 ] || { echo "--launch-helper-source requires a path" >&2; exit 2; }
      LAUNCH_HELPER_SOURCE="$1"
      ;;
    --launcher-layout)
      shift
      case "${1:-}" in v1|v2) LAUNCHER_LAYOUT="$1" ;; *) echo "--launcher-layout must be v1 or v2" >&2; exit 2 ;; esac
      ;;
    --launch-set-identity)
      shift
      [ "$#" -gt 0 ] || { echo "--launch-set-identity requires a signing identity" >&2; exit 2; }
      LAUNCH_SET_IDENTITY="$1"
      ;;
    --launch-set-keychain)
      shift
      [ "$#" -gt 0 ] || { echo "--launch-set-keychain requires a keychain path" >&2; exit 2; }
      LAUNCH_SET_KEYCHAIN="$1"
      ;;
    -*) echo "$USAGE" >&2; exit 2 ;;
    *) [ -z "$CONFIG" ] || { echo "$USAGE" >&2; exit 2; }; CONFIG="$1" ;;
  esac
  shift
done
[ -n "$CONFIG" ] || { echo "$USAGE" >&2; exit 2; }

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -z "$SUPPORT_SOURCE" ]; then
  # An installed generation is a read-only copy, not a git checkout, so it can
  # never be a support source: the manifest is rebuilt from the source commit.
  # Without this check the installed `tartci` reported the 0444-vs-0644 mode
  # difference as "installed support member failed verification".
  if ! git -C "$ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    echo "fleet install: $ROOT is an installed TartCI generation, not a git checkout," >&2
    echo "  so it cannot be the support source. Run \`tartci fleet-macos self-update\`" >&2
    echo "  to update this host, or pass --support-source with a clean tartci checkout." >&2
    exit 2
  fi
  SUPPORT_SOURCE="$ROOT"
fi
SUPPORT_SOURCE="$(cd "$SUPPORT_SOURCE" && pwd)"
if [ -z "$SUPPORT_MANIFEST" ]; then
  SUPPORT_MANIFEST="$SUPPORT_SOURCE/.tartci-support-manifest.json"
fi
PY="$ROOT/scripts/macos_fleet_lanes.py"
POOL_LIB="$ROOT/providers/common/pool.lib.sh"
# macOS's system Python can be 3.9; all TOML-aware installer helpers require
# Python 3.11+ and its stdlib tomllib module. Keep this order identical to the
# launcher builder and the installed launchd helpers.
# shellcheck disable=SC1091
. "$ROOT/providers/common/toml-python.lib.sh"
# The file an interpreter path resolves to (every symlink followed), or the
# path itself when it cannot be resolved. Runs nothing it resolves.
tartci_same_binary_path() {
  /usr/bin/python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1" 2>/dev/null \
    || printf '%s\n' "$1"
}
# A self-update rollback reinstalls the interpreter the previous generation's
# lanes ran (fleet_self_update sets TARTCI_ROLLBACK_PYTHON). It wins over the
# snapshot profile's host.python, which may name a switch the preflight
# refused; the profile itself is not rewritten, because a sealed launcher's
# policy digest covers it. It is honoured only when it is the interpreter this
# host is pinned to (fleet_self_update restores the pin first) or one an
# installed lane runs, so a stray export cannot skip the preflight.
tartci_is_rollback_python() {
  local plist candidate
  [ "$(tartci_pinned_python 2>/dev/null || true)" = "$1" ] && return 0
  for plist in "${TARTCI_LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"/com.danielraffel.tartci.tart-runner-macos-fleet.*.plist; do
    [ -f "$plist" ] || continue
    candidate="$(awk '
      /<key>TARTCI_PYTHON<\/key>/ { want = 1; next }
      want && /<string>/ { sub(/.*<string>/, ""); sub(/<\/string>.*/, ""); print; exit }
    ' "$plist")"
    [ "$candidate" = "$1" ] && return 0
  done
  return 1
}
if [ -n "${TARTCI_ROLLBACK_PYTHON:-}" ]; then
  case "$TARTCI_ROLLBACK_PYTHON" in
    /*) ;;
    *) echo "fleet install: TARTCI_ROLLBACK_PYTHON must be an absolute path: $TARTCI_ROLLBACK_PYTHON" >&2
       exit 2 ;;
  esac
  tartci_is_rollback_python "$TARTCI_ROLLBACK_PYTHON" || {
    echo "fleet install: TARTCI_ROLLBACK_PYTHON=$TARTCI_ROLLBACK_PYTHON is not a rollback interpreter:" \
         "it is neither $(tartci_python_pin_file) nor any installed lane's TARTCI_PYTHON" >&2
    exit 2
  }
  [ -x "$TARTCI_ROLLBACK_PYTHON" ] && [ ! -d "$TARTCI_ROLLBACK_PYTHON" ] || {
    echo "fleet install: the rollback interpreter is not an executable file: $TARTCI_ROLLBACK_PYTHON" >&2
    exit 127
  }
  if PROFILE_PYTHON="$(tartci_profile_python "$CONFIG")" \
      && [ "$PROFILE_PYTHON" != "$TARTCI_ROLLBACK_PYTHON" ]; then
    echo "fleet install (rollback) uses the previous lanes' interpreter $TARTCI_ROLLBACK_PYTHON, not the profile's host.python $PROFILE_PYTHON" >&2
  fi
  export TARTCI_PYTHON="$TARTCI_ROLLBACK_PYTHON"
# A profile's host.python is the interpreter this host runs, full stop: it
# wins over the environment, the previous pin and any PATH search, and a
# missing or unusable one refuses the install rather than falling back.
elif PROFILE_PYTHON="$(tartci_profile_python "$CONFIG")"; then
  # Compare the binaries, not their spellings. Homebrew's framework Python
  # reports its interpreter path as the opt/ symlink even when launched by its Cellar
  # path, so self-update hands the installer TARTCI_PYTHON=/opt/homebrew/opt/...
  # for the very binary a Cellar host.python names. That note led every
  # self-update failure summary on m5studio (2026-12-06) and hid the real error.
  if [ -n "${TARTCI_PYTHON:-}" ] && [ "$TARTCI_PYTHON" != "$PROFILE_PYTHON" ] \
      && [ "$(tartci_same_binary_path "$TARTCI_PYTHON")" != "$(tartci_same_binary_path "$PROFILE_PYTHON")" ]; then
    # A different binary: the profile still wins (that is how an interpreter
    # switch is rolled out), and the switch preflight below proves it.
    echo "fleet install: NOTE: the profile's host.python $PROFILE_PYTHON wins over TARTCI_PYTHON=$TARTCI_PYTHON (a different binary)" >&2
  fi
  [ -x "$PROFILE_PYTHON" ] && [ ! -d "$PROFILE_PYTHON" ] || {
    echo "fleet install: the profile's host.python is not an executable file: $PROFILE_PYTHON" >&2
    exit 127
  }
  export TARTCI_PYTHON="$PROFILE_PYTHON"
fi
if [ -n "${TARTCI_PYTHON:-}" ] && [[ "$TARTCI_PYTHON" == */* ]]; then
  python_probe="$TARTCI_PYTHON"
  python_probe_hops=0
  while [ -L "$python_probe" ]; do
    python_probe_hops=$((python_probe_hops + 1))
    if [ "$python_probe_hops" -gt 16 ]; then
      echo "fleet install refused a symlink cycle while resolving Python: $TARTCI_PYTHON" >&2
      exit 127
    fi
    python_probe_target="$(readlink "$python_probe")"
    case "$python_probe_target" in
      /*) python_probe="$python_probe_target" ;;
      *) python_probe="$(cd "$(dirname "$python_probe")" && pwd)/$python_probe_target" ;;
    esac
  done
fi
PYTHON_BIN="$(tartci_toml_python_path)" || exit $?
[ -n "$PYTHON_BIN" ] || {
  echo "fleet install could not find a Python 3.11+ interpreter with tomllib; set TARTCI_PYTHON" >&2
  exit 127
}
# Record the executable behind a Homebrew `python3` symlink.  Do this without
# executing the candidate: wrappers used by tests and launchers must remain the
# pinned executable, while a symlinked Homebrew entry resolves to its target.
python_link_hops=0
while [ -L "$PYTHON_BIN" ]; do
  python_link_hops=$((python_link_hops + 1))
  if [ "$python_link_hops" -gt 16 ]; then
    echo "fleet install refused a symlink cycle while resolving Python: $PYTHON_BIN" >&2
    exit 127
  fi
  PYTHON_TARGET="$(readlink "$PYTHON_BIN")"
  case "$PYTHON_TARGET" in
    /*) PYTHON_BIN="$PYTHON_TARGET" ;;
    *) PYTHON_BIN="$(cd "$(dirname "$PYTHON_BIN")" && pwd)/$PYTHON_TARGET" ;;
  esac
done
# Match fleet_self_update's pin rule: canonicalise the resolved executable's
# parent path so a Homebrew bin/.. spelling cannot disagree with lanes.json.
PYTHON_BIN="$(cd "$(dirname "$PYTHON_BIN")" && pwd -P)/$(basename "$PYTHON_BIN")"
[ -x "$PYTHON_BIN" ] || { echo "fleet install resolved an unusable Python: $PYTHON_BIN" >&2; exit 127; }
"$PYTHON_BIN" -c 'import tomllib' >/dev/null 2>&1 || {
  echo "fleet install requires Python 3.11+ with tomllib; set TARTCI_PYTHON" >&2
  exit 127
}
# A Homebrew Cellar interpreter is ad-hoc signed and becomes a new macOS
# privacy identity on every `brew upgrade`; while its consent alert waits,
# every launchd open of the store on /Volumes blocks (m3, 2026-11-16). The
# interpreter is not switched here: on a sealed-launcher host the launcher's
# lanes.json is built with the interpreter self-update chose, and the two must
# agree. The profile's host.python is the one switch both sides honour, and
# the preflight below proves it from launchd before any lane runs it.
if [ -z "${TARTCI_ROLLBACK_PYTHON:-}" ] && [ -z "${PROFILE_PYTHON:-}" ]; then
  case "$PYTHON_BIN" in
    */Cellar/*)
      if framework_python="$(tartci_framework_python)"; then
        echo "WARN tcc-risk: the pinned interpreter $PYTHON_BIN is a Homebrew Cellar binary whose privacy" \
             "identity changes on every brew upgrade; add  python = \"$framework_python\"  to [host]" \
             "in this host's fleet profile and reinstall" >&2
      else
        echo "WARN tcc-risk: the pinned interpreter $PYTHON_BIN is a Homebrew Cellar binary whose privacy" \
             "identity changes on every brew upgrade; install python.org Python 3.11+ and set host.python" >&2
      fi ;;
  esac
fi
# Switching the lane interpreter: macOS grants (Full Disk Access, Removable
# Volumes, Local Network) belong to the binary, so prove the NEW one can use the
# VM store from launchd before any lane runs it. If it cannot, keep the
# interpreter the lanes run now and record why; the watchdog raises an issue
# naming the grant (scripts/interpreter_alert.py). m5s, 2026-10-15.
SWITCH_RECORD="${TARTCI_HOME:-$HOME/.tartci}/state/interpreter-switch-refused"
PREVIOUS_PYTHON="$(tartci_lane_pinned_python 2>/dev/null || true)"
# A rollback restores an interpreter the previous generation already ran, so
# it is not a switch to prove. There is no skip for tests: they stub launchctl
# or name a preflight with TARTCI_INTERPRETER_PREFLIGHT.
if [ -z "${TARTCI_ROLLBACK_PYTHON:-}" ] && [ -n "$PREVIOUS_PYTHON" ] \
    && [ "$PREVIOUS_PYTHON" != "$PYTHON_BIN" ] \
    && [ -x "$PREVIOUS_PYTHON" ] && "$PREVIOUS_PYTHON" -c 'import tomllib' >/dev/null 2>&1; then
  preflight_rc=0
  if [ -n "${TARTCI_INTERPRETER_PREFLIGHT:-}" ]; then
    preflight_text="$("$TARTCI_INTERPRETER_PREFLIGHT" "$CONFIG" "$PYTHON_BIN" 2>&1)" || preflight_rc=$?
  else
    preflight_text="$("$PREVIOUS_PYTHON" "$ROOT/scripts/interpreter_preflight.py" \
      "$CONFIG" "$PYTHON_BIN" 2>&1)" || preflight_rc=$?
  fi
  if [ "$preflight_rc" -ne 0 ]; then
    echo "fleet install keeps the lane interpreter $PREVIOUS_PYTHON: $preflight_text" >&2
    mkdir -p "$(dirname "$SWITCH_RECORD")"
    printf '%s\t%s\t%s\t%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$PYTHON_BIN" "$PREVIOUS_PYTHON" \
      "$(printf '%s' "$preflight_text" | tr '\t\n' '  ')" >"$SWITCH_RECORD"
    PYTHON_BIN="$PREVIOUS_PYTHON"
  else
    rm -f "$SWITCH_RECORD"
  fi
else
  # No switch is attempted, so no switch stands refused.
  rm -f "$SWITCH_RECORD"
fi
# The interpreter is part of the installed launch contract.  Probe GitHub
# through that exact executable before writing any LaunchAgent; a PATH python3
# may be a newly linked Homebrew build that is blocked by the host firewall.
if [ "${TARTCI_TESTING:-0}" != 1 ]; then
  if ! /usr/bin/python3 "$SUPPORT_SOURCE/scripts/probe_interpreter_github.py" "$PYTHON_BIN"
  then
    echo "fleet install requires the pinned interpreter to reach api.github.com: $PYTHON_BIN" >&2
    exit 127
  fi
fi
export TARTCI_RENDER_PYTHON="$PYTHON_BIN"
AGENTS_DIR="$HOME/Library/LaunchAgents"
RECEIPT="$HOME/.config/tartci/macos-fleet-install.json"
PROFILE_SNAPSHOT="$HOME/.config/tartci/macos-fleet-profile.toml"
LOADED_RECEIPT="$HOME/.config/tartci/macos-fleet-loaded.json"
SUPPORT_GENERATIONS="$HOME/.local/share/tartci-generations"
ENTRYPOINT="$HOME/.local/bin/tartci"
AGENT_HYGIENE_ENTRYPOINT="$HOME/.local/bin/agent-hygiene"
LEASED_BUILD_ENTRYPOINT="$HOME/.local/bin/leased-build"
DOMAIN="gui/$(id -u)"
CONFIG="$("$PYTHON_BIN" - "$CONFIG" <<'PY'
from pathlib import Path
import sys
print(Path(sys.argv[1]).resolve())
PY
)"

plan_dir="$(mktemp -d "${TMPDIR:-/tmp}/tartci-fleet-plan.XXXXXX")"
wrapper_candidate=""
cleanup_plan() {
  rm -rf "$plan_dir"
  [ -z "$wrapper_candidate" ] || rm -f "$wrapper_candidate"
}
trap cleanup_plan EXIT
"$PYTHON_BIN" "$PY" validate "$CONFIG"
# A profile that pins mise ([mise]) names one exact binary by digest. Refuse a
# missing or different binary here, before any LaunchAgent or receipt changes;
# the message names the expected and found digest and the fix.
"$PYTHON_BIN" "$ROOT/scripts/mise_pin.py" check "$CONFIG" >/dev/null || {
  echo "fleet install refused: the profile's [mise] binary is not the pinned one (see above)" >&2
  exit 3
}
# A profile with [rustup] keeps the host's rustup from checking for or
# installing its own updates; refuse the install if rustup does not record it.
"$PYTHON_BIN" "$ROOT/scripts/rustup_settings.py" apply "$CONFIG" >/dev/null || {
  echo "fleet install refused: the profile's [rustup] could not be set to never self-update (see above)" >&2
  exit 3
}
"$PYTHON_BIN" "$PY" render "$CONFIG" --output "$plan_dir" >/dev/null
"$PYTHON_BIN" "$ROOT/scripts/tartci_support_manifest.py" verify "$SUPPORT_MANIFEST" \
  --root "$SUPPORT_SOURCE" >/dev/null

replacements=()
while IFS= read -r label; do replacements+=("$label"); done < <("$PYTHON_BIN" - "$CONFIG" "$ROOT" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[2]) / "scripts"))
import macos_fleet_lanes as fleet
for label in fleet.replacements(fleet.load(Path(sys.argv[1]))):
    print(label)
PY
)
persistent_labels=()
persistent_output="$(
  "$PYTHON_BIN" - "$CONFIG" "$ROOT" "$AGENTS_DIR" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[2]) / "scripts"))
import macos_fleet_lanes as fleet
data = fleet.load(Path(sys.argv[1]))
for name in fleet.persistent_plist_records(data, Path(sys.argv[3])):
    print(name.removesuffix(".plist"))
PY
)" || exit 3
while IFS= read -r label; do
  [ -n "$label" ] && persistent_labels+=("$label")
done <<<"$persistent_output"
candidates=()
while IFS= read -r candidate; do candidates+=("$candidate"); done < <(find "$plan_dir" -maxdepth 1 -type f -name '*.plist' -print | sort)
[ "${#candidates[@]}" -gt 0 ] || { echo "fleet profile rendered no LaunchAgents" >&2; exit 2; }
# The receipt counts installed LaunchAgents by family. A rendered plist outside
# every family is refused by write-receipt only after the launcher swap, which
# for self-update means after the drain; refuse it here, before any of that
# (this block runs for --preflight too). m5studio, 2026-12-06: a linux-fleet
# plist the receipt did not count.
"$PYTHON_BIN" - "$plan_dir" "$ROOT" <<'PY' || exit 3
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[2]) / "scripts"))
import macos_fleet_lanes as fleet
unmanaged = fleet.unmanaged_rendered_names([p.name for p in Path(sys.argv[1]).glob("*.plist")])
if unmanaged:
    raise SystemExit("fleet install refused before any change: the install receipt would not count "
                     "these rendered LaunchAgents: " + ", ".join(unmanaged))
PY
is_expected_name() {
  local wanted="$1" candidate
  for candidate in ${candidates[@]+"${candidates[@]}"}; do
    [ "$(basename "$candidate")" = "$wanted" ] && return 0
  done
  return 1
}
stale_targets=()
# Linux fleet lanes too: a disabled or removed [[linux_lane]] leaves no agent.
for target in "$AGENTS_DIR"/com.danielraffel.tartci.tart-runner-macos-fleet.*.plist \
    "$AGENTS_DIR"/com.danielraffel.tartci.tart-runner-linux-fleet.*.plist; do
  [ -e "$target" ] || [ -L "$target" ] || continue
  is_expected_name "$(basename "$target")" || stale_targets+=("$target")
done
# Capture the complete previous managed cohort before old plists are moved aside.
# write-receipt runs after that move, so passing this snapshot is what lets the
# receipt distinguish an intentional profile removal from a stopped live lane.
retired_labels_file="$plan_dir/retired-labels.json"
"$PYTHON_BIN" - "$CONFIG" "$AGENTS_DIR" "$plan_dir" "$ROOT" "$retired_labels_file" <<'PY' || exit 3
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[4]) / "scripts"))
import macos_fleet_lanes as fleet
data = fleet.load(Path(sys.argv[1]))
previous = fleet.installed_managed_names(Path(sys.argv[2]))
rendered = set(fleet.rendered_plists(data))
labels = fleet.retired_managed_labels(data, previous - rendered)
Path(sys.argv[5]).write_text(json.dumps(labels) + "\n")
PY

# Which launcher layout this install writes (scripts/launcher_layout.py): v2
# only on a host that opted in. A refused opt-in file, or a v2 host whose
# opt-in is gone, stops here, before the dry run reports anything.
plan_launcher_layout=""
plan_installed_layout=""
plan_has_helper="$("$PYTHON_BIN" - "$CONFIG" "$ROOT" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[2]) / "scripts"))
import macos_fleet_lanes as fleet
helper = fleet.load(Path(sys.argv[1])).get("launch_helper")
print(helper["path"] if helper is not None else "")
PY
)" || exit 2
if [ -n "$plan_has_helper" ]; then
  layout_args=(--home "$HOME" --receipt "$RECEIPT" --app "$plan_has_helper")
  [ -z "$LAUNCHER_LAYOUT" ] || layout_args+=(--explicit "$LAUNCHER_LAYOUT")
  plan_launcher_layout="$("$PYTHON_BIN" "$ROOT/scripts/launcher_layout.py" ${layout_args[@]+"${layout_args[@]}"})" || exit 3
  plan_installed_layout="$("$PYTHON_BIN" "$ROOT/scripts/launcher_layout.py" --installed --receipt "$RECEIPT" --home "$HOME" --app "$plan_has_helper")" || exit 3
elif [ -n "$LAUNCHER_LAYOUT" ]; then
  echo "--launcher-layout is invalid for a profile without launch_helper" >&2
  exit 2
fi
if [ "$plan_launcher_layout" = v2 ]; then
  [ -n "$LAUNCH_SET_IDENTITY" ] && [ -n "$LAUNCH_SET_KEYCHAIN" ] || {
    echo "launcher v2 needs --launch-set-identity and --launch-set-keychain: a launch set is signed only through the dedicated signing keychain" >&2
    exit 2
  }
elif [ -n "$LAUNCH_SET_IDENTITY$LAUNCH_SET_KEYCHAIN" ]; then
  echo "--launch-set-identity and --launch-set-keychain are only for launcher v2" >&2
  exit 2
fi

echo "macOS fleet profile install plan:"
echo "  config=$CONFIG"
echo "  install_count=${#candidates[@]}"
for candidate in ${candidates[@]+"${candidates[@]}"}; do echo "  install=$AGENTS_DIR/$(basename "$candidate")"; done
if [ "${#replacements[@]}" -gt 0 ]; then
  for label in ${replacements[@]+"${replacements[@]}"}; do echo "  retire=$AGENTS_DIR/$label.plist"; done
fi
if [ "${#stale_targets[@]}" -gt 0 ]; then
  for target in ${stale_targets[@]+"${stale_targets[@]}"}; do echo "  retire_stale_fleet=$target"; done
fi
echo "  receipt=$RECEIPT"
echo "  installed_profile=$PROFILE_SNAPSHOT"
echo "  support_manifest=$SUPPORT_MANIFEST"
echo "  support_source=$SUPPORT_SOURCE"
echo "  entrypoint=$ENTRYPOINT"
echo "  agent_hygiene_entrypoint=$AGENT_HYGIENE_ENTRYPOINT"
echo "  leased_build_entrypoint=$LEASED_BUILD_ENTRYPOINT"
echo "  repository=$TARTCI_REPOSITORY"
[ -z "$LAUNCH_HELPER_SOURCE" ] || echo "  launch_helper_source=$LAUNCH_HELPER_SOURCE"
if [ -n "$plan_launcher_layout" ]; then
  echo "  launcher_layout=$plan_launcher_layout installed=${plan_installed_layout:-none}"
  if [ -n "$plan_installed_layout" ] && [ "$plan_installed_layout" != "$plan_launcher_layout" ]; then
    echo "  launcher_change=$plan_installed_layout->$plan_launcher_layout (a new launcher: it needs its own approval digest and the Removable Volumes grant)"
  fi
fi
echo "  activation=deferred to tartci pool on"

# Authenticate the exact support commit before the dry-run exit. This makes
# --plan exercise the same rendered App executable and HOME context as --apply.
if [ "$SKIP_PREFLIGHT" = 0 ]; then
preflight_ghapp_path="$("$PYTHON_BIN" - "$plan_dir" <<'PY'
import plistlib, shutil, sys
from pathlib import Path
paths = set()
for path in Path(sys.argv[1]).glob("*.plist"):
    env = plistlib.loads(path.read_bytes())["EnvironmentVariables"]
    resolved = shutil.which("ghapp", path=env["PATH"])
    if not resolved:
        raise SystemExit(f"rendered launchd PATH cannot resolve ghapp: {path}")
    paths.add(str(Path(resolved).resolve()))
if len(paths) != 1:
    raise SystemExit("rendered fleet lanes must resolve one exact shared ghapp executable")
print(next(iter(paths)))
PY
)"
preflight_repository="${REQUESTED_TARTCI_REPOSITORY:-}"
preflight_commit="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1]))["source_commit"])' "$SUPPORT_MANIFEST")"
preflight_app_json="$("$PYTHON_BIN" - "$CONFIG" "$ROOT" <<'PY'
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[2]) / "scripts"))
import macos_fleet_lanes as fleet
print(json.dumps(fleet.load(Path(sys.argv[1])).get("github_app") or {}))
PY
)"
preflight_api() {
  local repository="$1" endpoint="$2" app_id app_key app_cache
  if [ "$preflight_app_json" = "{}" ]; then
    HOME="$HOME" GH_REPO="$repository" SHIPYARD_GH_APP_REPO="$repository" \
      "$preflight_ghapp_path" api "$endpoint"
  else
    app_id="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["id"])' <<<"$preflight_app_json")"
    app_key="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["private_key_path"])' <<<"$preflight_app_json")"
    app_cache="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["cache_dir"])' <<<"$preflight_app_json")"
    HOME="$HOME" SHIPYARD_GITHUB_APP_ID="$app_id" \
    SHIPYARD_GITHUB_APP_PRIVATE_KEY_PATH="$app_key" \
    SHIPYARD_GITHUB_APP_CACHE_DIR="$app_cache" \
    GH_REPO="$repository" SHIPYARD_GH_APP_REPO="$repository" \
      "$preflight_ghapp_path" api "$endpoint"
  fi
}
preflight_repositories="${preflight_repository:-$LEGACY_TARTCI_REPOSITORY $DEFAULT_TARTCI_REPOSITORY}"
preflight_repository_json=""
preflight_canonical=""
for candidate in $preflight_repositories; do
  if preflight_repository_json="$(preflight_api "$candidate" "repos/$candidate" 2>/dev/null)"; then
    candidate_canonical="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin).get("full_name", ""))' <<<"$preflight_repository_json")"
    case "$candidate_canonical" in
      "$DEFAULT_TARTCI_REPOSITORY"|"$LEGACY_TARTCI_REPOSITORY")
        preflight_repository="$candidate"
        preflight_canonical="$candidate_canonical"
        break
        ;;
    esac
  fi
done
[ -n "$preflight_canonical" ] || {
  echo "fleet install could not authenticate either supported TartCI repository via rendered ghapp ($preflight_ghapp_path)" >&2
  exit 3
}
TARTCI_REPOSITORY="$preflight_canonical"
TARTCI_REPOSITORY_URL="https://github.com/$(printf '%s' "$TARTCI_REPOSITORY" | tr '[:upper:]' '[:lower:]').git"
if ! preflight_commit_json="$(preflight_api "$TARTCI_REPOSITORY" "repos/$TARTCI_REPOSITORY/commits/$preflight_commit")"; then
  echo "fleet install could not authenticate exact TartCI source commit via rendered ghapp ($preflight_ghapp_path)" >&2
  exit 3
fi
preflight_actual="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin).get("sha", ""))' <<<"$preflight_commit_json")"
case "$preflight_canonical" in
  "$DEFAULT_TARTCI_REPOSITORY"|"$LEGACY_TARTCI_REPOSITORY") ;;
  *) echo "fleet install API returned an untrusted canonical repository: $preflight_canonical" >&2; exit 3 ;;
esac
[ "$preflight_actual" = "$preflight_commit" ] || {
  echo "fleet install source authority returned a mismatched commit ($preflight_actual != $preflight_commit)" >&2
  exit 3
}
if [ "$PREFLIGHT_ONLY" = 1 ]; then
  echo "  action=preflight (repository and exact source commit authenticated)"
  exit 0
fi
else
  [ "$PREFLIGHT_ONLY" = 0 ] || { echo "--preflight cannot be combined with --skip-preflight" >&2; exit 2; }
fi
[ "$APPLY" = 1 ] || { echo "  action=dry-run (pass --apply only while the pool is terminally off)"; exit 0; }

# shellcheck source=providers/common/pool.lib.sh
# shellcheck disable=SC1091
. "$POOL_LIB"
tartci_pool_lock_acquire || { echo "pool transition busy; fleet install made no change" >&2; exit 4; }
lock_owned=1
stage_dir=""
backup_dir=""
receipt_backup=""
receipt_tmp=""
receipt_touched=0
loaded_receipt_backup=""
loaded_receipt_touched=0
profile_backup=""
profile_touched=0
wrapper_backup=""
wrapper_touched=0
launcher_target=""
launcher_candidate=""
launcher_backup=""
launcher_had_previous=0
launcher_swap_candidate=""
launcher_touched=0
launcher_unchanged=0
launcher_layout=""
launcher_source_commit=""
pointer_file="$HOME/.config/tartci/launcher-generation.json"
pointer_backup=""
pointer_touched=0
pointer_restore_failed=0
support_root=""
installed_support_manifest=""
launch_entrypoint=""
source_authority_commit=""
changed_targets=()
target_backups=()
retired_paths=()
retired_backups=()

rollback() {
  local i target backup
  if [ "$pointer_touched" = 1 ]; then
    # Lanes go back to the generation the pointer named before this install:
    # one rename over the new pointer, so no moment has no pointer at all.
    if [ -n "$pointer_backup" ] && [ -e "$pointer_backup" ]; then
      if ! mv -f "$pointer_backup" "$pointer_file"; then
        # The lanes would start the generation this install just failed on.
        # The pool is off for the whole install and stays off: `pool on`
        # refuses while the pointer does not name the receipt's generation.
        pointer_restore_failed=1
        echo "FINDING launcher_pointer_restore_failed: rollback could not put the launcher pointer back." >&2
        echo "  what: $pointer_file still names the generation this failed install published" >&2
        echo "  cause: renaming $pointer_backup over it failed (see the mv error above)" >&2
        echo "  host: left OFF; tartci pool on refuses until the pointer matches the install receipt" >&2
        echo "  fix: mv -f '$pointer_backup' '$pointer_file' (or reinstall), then tartci pool on" >&2
        echo "  verify: tartci doctor fleet reports launcher_layout_v2 and executed_generation ok" >&2
      fi
    elif ! rm -f "$pointer_file"; then
      pointer_restore_failed=1
      echo "FINDING launcher_pointer_restore_failed: rollback could not remove the new launcher pointer $pointer_file; host left OFF" >&2
    fi
  fi
  if [ "$launcher_touched" = 1 ]; then
    # Rename the failed bundle aside and the previous one back; never
    # `rm -rf` the live path. The new bundle's support tree is read-only, so
    # an in-place removal stopped half way and left a launcher without
    # Contents/MacOS (m5studio, 2026-12-06).
    "$PYTHON_BIN" "$ROOT/scripts/launcher_swap.py" restore --target "$launcher_target" \
      --backup "$launcher_backup" --aside "$backup_dir/TartCILauncher.failed.app" \
      --candidate "$launcher_swap_candidate" \
      --had-previous "$launcher_had_previous" >&2 \
      || echo "FINDING launcher_restore_failed: rollback could not put the previous launcher back at $launcher_target; it is kept in $backup_dir" >&2
  fi
  if [ "$wrapper_touched" = 1 ]; then
    rm -f "$ENTRYPOINT"
    if [ -n "$wrapper_backup" ] && { [ -e "$wrapper_backup" ] || [ -L "$wrapper_backup" ]; }; then
      mv -f "$wrapper_backup" "$ENTRYPOINT" || true
    fi
  fi
  for ((i=${#retired_paths[@]}-1; i>=0; i--)); do
    target="${retired_paths[$i]}"; backup="${retired_backups[$i]}"
    if [ -e "$backup" ] || [ -L "$backup" ]; then mv -f "$backup" "$target" || true; fi
  done
  for ((i=${#changed_targets[@]}-1; i>=0; i--)); do
    target="${changed_targets[$i]}"; backup="${target_backups[$i]}"
    rm -f "$target"
    if [ -n "$backup" ] && { [ -e "$backup" ] || [ -L "$backup" ]; }; then
      mv -f "$backup" "$target" || true
    fi
  done
  if [ "$receipt_touched" = 1 ]; then
    rm -f "$RECEIPT"
    if [ -n "$receipt_backup" ] && { [ -e "$receipt_backup" ] || [ -L "$receipt_backup" ]; }; then
      mv -f "$receipt_backup" "$RECEIPT" || true
    fi
  fi
  if [ "$loaded_receipt_touched" = 1 ]; then
    rm -f "$LOADED_RECEIPT"
    if [ -n "$loaded_receipt_backup" ] && { [ -e "$loaded_receipt_backup" ] || [ -L "$loaded_receipt_backup" ]; }; then
      mv -f "$loaded_receipt_backup" "$LOADED_RECEIPT" || true
    fi
  fi
  if [ "$profile_touched" = 1 ]; then
    rm -f "$PROFILE_SNAPSHOT"
    if [ -n "$profile_backup" ] && { [ -e "$profile_backup" ] || [ -L "$profile_backup" ]; }; then
      mv -f "$profile_backup" "$PROFILE_SNAPSHOT" || true
    fi
  fi
}
cleanup() {
  local rc=$?
  trap - EXIT
  # Every restore step and the lock release below must run even when one of
  # them fails: under errexit a single failed step (the in-place launcher
  # removal on m5studio, 2026-12-06) aborted the trap, so nothing after it was
  # restored and the pool transition lock was orphaned.
  set +e
  if [ "$rc" -ne 0 ]; then
    rollback
    # A failed pointer restore is its own failure: never the install's
    # ordinary exit code, so no caller mistakes it for a clean rollback.
    [ "$pointer_restore_failed" != 1 ] || rc=6
  fi
  [ -n "$stage_dir" ] && rm -rf "$stage_dir"
  [ -n "$receipt_tmp" ] && rm -f "$receipt_tmp"
  [ -z "$wrapper_candidate" ] || rm -f "$wrapper_candidate"
  # The staged bundle is copied by ditto from a launcher whose support tree is
  # deliberately a-w, so it arrives read-only and `rm -rf` cannot empty it.
  # build_macos_launcher.sh already does exactly this chmod before populating;
  # the removal path needs the mirror of it. Without this the rm fails, and
  # because this trap runs under `set -e` the failure aborts cleanup BEFORE the
  # lock release below -- orphaning the pool transition lock and wedging the
  # host on "pool transition busy" until a manual idle-proven repair.
  # Once a swap was attempted, the candidate path may hold the PREVIOUS
  # bundle (a swap that died after its exchange); rollback's restore owns it
  # then and removes it only when it is the new one.
  if [ "$launcher_touched" != 1 ] && [ -n "$launcher_candidate" ] && [ -e "$launcher_candidate" ]; then
    chmod -R u+w -- "$launcher_candidate" 2>/dev/null || true
    rm -rf -- "$launcher_candidate" || true
  fi
  # Releasing the lock must not depend on any cleanup step above succeeding: a
  # host that cannot re-enter the pool is a worse outcome than a leftover file.
  if [ "$lock_owned" = 1 ]; then tartci_pool_lock_release || true; fi
  rm -rf "$plan_dir"
  exit "$rc"
}
trap cleanup EXIT

durable_file() {
  /usr/bin/python3 - "$1" <<'PY'
import os
import sys
from pathlib import Path
path = Path(sys.argv[1])
with path.open("rb") as handle:
    os.fsync(handle.fileno())
descriptor = os.open(path.parent, os.O_RDONLY)
try:
    os.fsync(descriptor)
finally:
    os.close(descriptor)
PY
}

durable_directory() {
  /usr/bin/python3 - "$1" <<'PY'
import os
import sys
descriptor = os.open(sys.argv[1], os.O_RDONLY)
try:
    os.fsync(descriptor)
finally:
    os.close(descriptor)
PY
}

durable_tree() {
  /usr/bin/python3 - "$1" <<'PY'
import os
import stat
import sys
from pathlib import Path
root = Path(sys.argv[1])
for path in sorted(root.rglob("*")):
    if path.is_symlink():
        raise SystemExit(f"durability tree contains a symlink: {path}")
    if path.is_file():
        with path.open("rb") as handle:
            os.fsync(handle.fileno())
for path in sorted([root, *[p for p in root.rglob("*") if p.is_dir()]], reverse=True):
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
PY
}

maybe_test_crash() {
  [ "${TARTCI_TESTING:-0}" = 1 ] || return 0
  [ "${TARTCI_INSTALL_CRASH_AFTER:-}" = "$1" ] || return 0
  kill -KILL "$$"
}

[ "$(tartci_pool_read_participation)" = 0 ] && [ "$(tartci_pool_read_state)" = off ] || {
  echo "refusing fleet install unless pool state is off and participation is 0" >&2
  exit 3
}

assert_agent_unloaded() {
  local label="$1" kind="$2" output rc
  if output="$(launchctl print "$DOMAIN/$label" 2>&1)"; then
    echo "refusing fleet install while $kind LaunchAgent is loaded: $label" >&2
    return 1
  else
    rc=$?
  fi
  case "$output" in
    *"Could not find service"*|*"service not found"*) return 0 ;;
    *)
      echo "refusing fleet install because launchctl could not prove $kind LaunchAgent absent: $label (rc=$rc: $output)" >&2
      return 1
      ;;
  esac
}

mkdir -p "$AGENTS_DIR" "$HOME/Library/Logs/tartci" "$(dirname "$RECEIPT")"
stage_dir="$(mktemp -d "$AGENTS_DIR/.macos-fleet-install.XXXXXX")"
locked_config="$stage_dir/profile.toml"
render_dir="$stage_dir/rendered"
cp "$CONFIG" "$locked_config"
"$PYTHON_BIN" "$PY" validate "$locked_config" >/dev/null
profile_host_id="$("$PYTHON_BIN" - "$locked_config" "$ROOT" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[2]) / "scripts"))
import macos_fleet_lanes as fleet
print(fleet.load(Path(sys.argv[1]))["host"]["id"])
PY
)"
profile_home="$("$PYTHON_BIN" - "$locked_config" "$ROOT" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[2]) / "scripts"))
import macos_fleet_lanes as fleet
print(fleet.load(Path(sys.argv[1]))["host"]["home"])
PY
)"
launch_helper_json="$("$PYTHON_BIN" - "$locked_config" "$ROOT" <<'PY'
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[2]) / "scripts"))
import macos_fleet_lanes as fleet
print(json.dumps(fleet.load(Path(sys.argv[1])).get("launch_helper")))
PY
)"
[ "$(cd "$HOME" && pwd -P)" = "$(cd "$profile_home" && pwd -P)" ] || {
  echo "fleet profile home mismatch: profile=$profile_home runtime=$HOME" >&2
  exit 3
}
shipyard_bin="$(command -v shipyard 2>/dev/null || true)"
[ -n "$shipyard_bin" ] || { echo "fleet install requires Shipyard's durable runner tag" >&2; exit 2; }
actual_host_id="$("$shipyard_bin" runner tag 2>/dev/null)" || {
  echo "fleet install could not read Shipyard's durable runner tag" >&2
  exit 2
}
[ "$actual_host_id" = "$profile_host_id" ] || {
  echo "fleet profile host mismatch: profile=$profile_host_id shipyard=$actual_host_id" >&2
  exit 3
}
# The layout the plan reported is the one this install writes; re-read now
# that the profile is locked, and refuse if anything changed in between.
verify_launcher() {  # PATH [SOURCE_COMMIT]: the launcher identity record, or refuse
  if [ "$launcher_layout" = v2 ]; then
    "$PYTHON_BIN" "$ROOT/scripts/macos_launcher_identity.py" verify-v2 "$1" \
      --identifier "$launcher_identifier" --team-id "$launcher_team_id" \
      --sha256 "$launcher_sha256" --profile "$locked_config" \
      --support-root "$SUPPORT_SOURCE"
  else
    "$PYTHON_BIN" "$ROOT/scripts/macos_launcher_identity.py" verify "$1" \
      --identifier "$launcher_identifier" --team-id "$launcher_team_id" \
      --sha256 "$launcher_sha256" \
      --profile-policy-sha256 "$launcher_profile_policy_sha256" \
      ${2:+--source-commit "$2"}
  fi
}
if [ "$launch_helper_json" != "null" ]; then
  layout_args=(--home "$HOME" --receipt "$RECEIPT"
               --app "$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["path"])' <<<"$launch_helper_json")")
  [ -z "$LAUNCHER_LAYOUT" ] || layout_args+=(--explicit "$LAUNCHER_LAYOUT")
  launcher_layout="$("$PYTHON_BIN" "$ROOT/scripts/launcher_layout.py" ${layout_args[@]+"${layout_args[@]}"})" || exit 3
  [ "$launcher_layout" = "$plan_launcher_layout" ] || {
    echo "launcher layout changed after the plan ($plan_launcher_layout -> $launcher_layout); run the install again" >&2
    exit 3
  }
  launcher_target="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["path"])' <<<"$launch_helper_json")"
  launcher_approval_path="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["approval_sha256_path"])' <<<"$launch_helper_json")"
  launcher_identifier="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["identifier"])' <<<"$launch_helper_json")"
  launcher_team_id="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["team_id"])' <<<"$launch_helper_json")"
  launcher_profile_policy_sha256="$("$PYTHON_BIN" - "$locked_config" "$ROOT" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[2]) / "scripts"))
import macos_launcher_identity
print(macos_launcher_identity.profile_policy_digest(Path(sys.argv[1])))
PY
)"
  launcher_sha256="$("$PYTHON_BIN" - "$launcher_approval_path" <<'PY'
import os, re, stat, sys
from pathlib import Path
path = Path(sys.argv[1])
info = path.lstat()
if path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
    raise SystemExit("launcher approval must be an owned mode-0600 regular file")
value = path.read_text()
if not re.fullmatch(r"[0-9a-f]{64}\n", value):
    raise SystemExit("launcher approval must contain one lowercase SHA-256 line")
print(value.strip())
PY
)"
  [ -n "$LAUNCH_HELPER_SOURCE" ] || LAUNCH_HELPER_SOURCE="$launcher_target"
  # A v1 launcher owns the lane environment; reject a source bundle that
  # was rendered without the same verified interpreter as this install. A v2
  # app carries no lanes: the launch set pins them, below.
  [ "$launcher_layout" = v2 ] || "$PYTHON_BIN" - "$LAUNCH_HELPER_SOURCE" "$PYTHON_BIN" <<'PY'
import json, sys
from pathlib import Path
bundle, expected = Path(sys.argv[1]), sys.argv[2]
lanes = json.loads((bundle / "Contents/Resources/lanes.json").read_text()).get("lanes", {})
if not lanes or any((row.get("environment") or {}).get("TARTCI_PYTHON") != expected
                    or (row.get("environment") or {}).get("SHIPYARD_GHAPP_PYTHON_BINARY") != expected
                    for row in lanes.values()):
    raise SystemExit(f"launch helper lanes are missing pinned interpreter: {expected}")
PY
  launcher_identity_json="$(verify_launcher "$LAUNCH_HELPER_SOURCE")" || exit 3
  # A v1 app is sealed to one commit; a v2 app to its inputs, checked above.
  [ "$launcher_layout" = v2 ] \
    || launcher_source_commit="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["source_commit"])' <<<"$launcher_identity_json")"
  mkdir -p "$(dirname "$launcher_target")"
  "$PYTHON_BIN" - "$profile_home" "$launcher_target" <<'PY' || {
import os
import sys
from pathlib import Path
home = Path(sys.argv[1])
target = Path(sys.argv[2])
try:
    relative = target.relative_to(home)
except ValueError:
    raise SystemExit(1)
current = home
for component in relative.parts[:-1]:
    current /= component
    if current.is_symlink() or not current.is_dir() or current.stat().st_uid != os.getuid():
        raise SystemExit(1)
PY
    echo "launch helper parent chain must be owned, home-relative, and non-symlinked" >&2
    exit 3
  }
  # An identical live bundle stays in place: replacing the app directory can
  # reset its per-app Removable Volumes consent, and then the helper's open()
  # on an external-volume Tart store blocks.
  if "$PYTHON_BIN" "$ROOT/scripts/macos_launcher_identity.py" same \
      "$launcher_target" "$LAUNCH_HELPER_SOURCE"; then
    launcher_unchanged=1
  else
    launcher_candidate="$(mktemp -d "$(dirname "$launcher_target")/.TartCILauncher.app.XXXXXX")"
    /usr/bin/ditto --noqtn "$LAUNCH_HELPER_SOURCE/" "$launcher_candidate/"
    verify_launcher "$launcher_candidate" "$launcher_source_commit" >/dev/null
  fi
elif [ -n "$LAUNCH_HELPER_SOURCE" ]; then
  echo "--launch-helper-source is invalid for a profile without launch_helper" >&2
  exit 2
fi
"$PYTHON_BIN" "$PY" render "$locked_config" --output "$render_dir" >/dev/null
replacements=()
while IFS= read -r label; do replacements+=("$label"); done < <("$PYTHON_BIN" - "$locked_config" "$ROOT" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[2]) / "scripts"))
import macos_fleet_lanes as fleet
for label in fleet.replacements(fleet.load(Path(sys.argv[1]))):
    print(label)
PY
)
# Re-derive persistent authority from the immutable in-transaction profile.
# The pre-lock parse is only for dry-run validation and cannot authorize apply.
persistent_labels=()
persistent_output="$(
  "$PYTHON_BIN" - "$locked_config" "$ROOT" "$AGENTS_DIR" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[2]) / "scripts"))
import macos_fleet_lanes as fleet
data = fleet.load(Path(sys.argv[1]))
for name in fleet.persistent_plist_records(data, Path(sys.argv[3])):
    print(name.removesuffix(".plist"))
PY
)" || exit 3
while IFS= read -r label; do
  [ -n "$label" ] && persistent_labels+=("$label")
done <<<"$persistent_output"
candidates=()
while IFS= read -r candidate; do candidates+=("$candidate"); done < <(find "$render_dir" -maxdepth 1 -type f -name '*.plist' -print | sort)
stale_targets=()
# Linux fleet lanes too: a disabled or removed [[linux_lane]] leaves no agent.
for target in "$AGENTS_DIR"/com.danielraffel.tartci.tart-runner-macos-fleet.*.plist \
    "$AGENTS_DIR"/com.danielraffel.tartci.tart-runner-linux-fleet.*.plist; do
  [ -e "$target" ] || [ -L "$target" ] || continue
  is_expected_name "$(basename "$target")" || stale_targets+=("$target")
done

for candidate in ${candidates[@]+"${candidates[@]}"}; do
  label="$(basename "$candidate" .plist)"
  assert_agent_unloaded "$label" target || exit 3
done
if [ "${#persistent_labels[@]}" -gt 0 ]; then
  for label in ${persistent_labels[@]+"${persistent_labels[@]}"}; do
    assert_agent_unloaded "$label" "declared persistent" || exit 3
  done
fi
if [ "${#replacements[@]}" -gt 0 ]; then
  for label in ${replacements[@]+"${replacements[@]}"}; do
    assert_agent_unloaded "$label" replaced || exit 3
  done
fi
if [ "${#stale_targets[@]}" -gt 0 ]; then
  for target in ${stale_targets[@]+"${stale_targets[@]}"}; do
    label="$(basename "$target" .plist)"
    assert_agent_unloaded "$label" "stale managed" || exit 3
  done
fi

backup_dir="$AGENTS_DIR/.tartci-retired/$(date -u +%Y%m%dT%H%M%SZ)-$$"
mkdir -p "$backup_dir"
durable_directory "$(dirname "$backup_dir")"
stage_result="$("$PYTHON_BIN" "$ROOT/scripts/tartci_support_manifest.py" stage-install \
  "$SUPPORT_MANIFEST" --source-root "$SUPPORT_SOURCE" \
  --generations-root "$SUPPORT_GENERATIONS")"
support_root="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["root"])' <<<"$stage_result")"
installed_support_manifest="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["manifest"])' <<<"$stage_result")"
launch_entrypoint="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["launch_entrypoint"])' <<<"$stage_result")"
support_commit="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1]))["source_commit"])' "$SUPPORT_MANIFEST")"

mkdir -p "$(dirname "$ENTRYPOINT")"
"$PYTHON_BIN" - "$(dirname "$ENTRYPOINT")" <<'PY' || {
import os
import sys
from pathlib import Path
path = Path(sys.argv[1])
raise SystemExit(0 if path.is_dir() and not path.is_symlink()
                 and path.stat().st_uid == os.getuid() else 1)
PY
    echo "fleet install requires an owned non-symlink entrypoint directory: $(dirname "$ENTRYPOINT")" >&2
    exit 3
}
wrapper_candidate="$(mktemp "$(dirname "$ENTRYPOINT")/.tartci-wrapper.XXXXXX")"
"$PYTHON_BIN" "$ROOT/scripts/tartci_support_manifest.py" wrapper-write "$wrapper_candidate" \
  --support-root "$support_root" >/dev/null

# Keep the human-only agent hygiene command tied to this immutable support cohort.
mkdir -p "$(dirname "$AGENT_HYGIENE_ENTRYPOINT")"
"$PYTHON_BIN" - "$AGENT_HYGIENE_ENTRYPOINT" "$support_root/scripts/agent-hygiene" <<'PY'
import os, stat, sys
from pathlib import Path
target, source = map(Path, sys.argv[1:])
if target.parent.is_symlink() or not target.parent.is_dir() or target.parent.stat().st_uid != os.getuid():
    raise SystemExit("agent-hygiene entrypoint parent must be owned and non-symlinked")
content = "#!/bin/zsh\nexec " + str(source) + ' "$@"\n'
target.write_text(content)
target.chmod(0o755)
PY

if [ -z "$launcher_target" ]; then
  "$PYTHON_BIN" - "$render_dir" "$launch_entrypoint" "$ENTRYPOINT" <<'PY'
import os
import plistlib
import sys
from pathlib import Path

root = Path(sys.argv[1])
launch = Path(sys.argv[2])
old_launch = Path(sys.argv[3])
if launch.is_symlink() or not launch.is_file() or not os.access(launch, os.R_OK | os.X_OK):
    raise SystemExit(f"immutable TartCI launch entrypoint is unavailable: {launch}")
for path in root.glob("*.plist"):
    value = plistlib.loads(path.read_bytes())
    arguments = value["ProgramArguments"]
    matches = [index for index, argument in enumerate(arguments)
               if argument == str(old_launch)]
    if len(matches) != 1:
        raise SystemExit(f"rendered fleet service has no unique launch entrypoint: {path}")
    arguments[matches[0]] = str(launch)
    path.write_bytes(plistlib.dumps(value, sort_keys=False))
PY
fi

ghapp_path="$("$PYTHON_BIN" - "$render_dir" <<'PY'
import os, plistlib, shutil, stat, sys
from pathlib import Path
ghapp_paths = set()
for path in Path(sys.argv[1]).glob("*.plist"):
    value = plistlib.loads(path.read_bytes())
    env = value["EnvironmentVariables"]
    launch_path = env["PATH"]
    for tool in ("ghapp", "tart", "python3"):
        resolved = shutil.which(tool, path=launch_path)
        if not resolved:
            raise SystemExit(f"rendered launchd PATH cannot resolve {tool}: {path}")
        if tool == "ghapp":
            ghapp_paths.add(str(Path(resolved).resolve()))
    app_id = env.get("SHIPYARD_GITHUB_APP_ID")
    private_key = env.get("SHIPYARD_GITHUB_APP_PRIVATE_KEY_PATH")
    cache_dir = env.get("SHIPYARD_GITHUB_APP_CACHE_DIR")
    github_app_refs = (app_id, private_key, cache_dir)
    if any(github_app_refs) and not all(github_app_refs):
        raise SystemExit(f"rendered GitHub App references are incomplete: {path}")
    if all(github_app_refs):
        key_path = Path(private_key)
        cache_path = Path(cache_dir)
        if (key_path.is_symlink() or not key_path.is_file()
                or stat.S_IMODE(key_path.stat().st_mode) != 0o600
                or key_path.stat().st_uid != os.getuid()):
            raise SystemExit(
                f"rendered GitHub App private key must be an owned mode-0600 regular file: {key_path}"
            )
        if (cache_path.is_symlink() or not cache_path.is_dir()
                or stat.S_IMODE(cache_path.stat().st_mode) != 0o700
                or cache_path.stat().st_uid != os.getuid()):
            raise SystemExit(
                f"rendered GitHub App cache must be an owned mode-0700 directory: {cache_path}"
            )
if len(ghapp_paths) != 1:
    raise SystemExit(
        "rendered fleet lanes must resolve one exact shared ghapp executable"
    )
print(next(iter(ghapp_paths)))
PY
)"

support_repository="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1]))["repository"])' "$installed_support_manifest")"
case "$support_repository" in
  "https://github.com/generous-corp/tartci.git"|"https://github.com/danielraffel/tartci.git") ;;
  *)
    echo "fleet install refuses an untrusted support repository: $support_repository" >&2
    exit 3
    ;;
esac
if [ "$support_repository" != "$TARTCI_REPOSITORY_URL" ]; then
  echo "fleet install accepts the legacy support identity during migration: $support_repository" >&2
fi

authority_env_json="$("$PYTHON_BIN" - "$locked_config" "$ROOT" <<'PYINNER'
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[2]) / "scripts"))
import macos_fleet_lanes as fleet
app = fleet.load(Path(sys.argv[1])).get("github_app")
if app is None:
    print("{}")
    raise SystemExit(0)
print(json.dumps(app))
PYINNER
)"

api_commit_json() {
  local commit="$1"
  if [ "$authority_env_json" = "{}" ]; then
    GH_REPO="$TARTCI_REPOSITORY" SHIPYARD_GH_APP_REPO="$TARTCI_REPOSITORY" \
      "$ghapp_path" api "repos/$TARTCI_REPOSITORY/commits/$commit"
  else
    local app_id app_key app_cache
    app_id="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["id"])' <<<"$authority_env_json")"
    app_key="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["private_key_path"])' <<<"$authority_env_json")"
    app_cache="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["cache_dir"])' <<<"$authority_env_json")"
    SHIPYARD_GITHUB_APP_ID="$app_id" \
    SHIPYARD_GITHUB_APP_PRIVATE_KEY_PATH="$app_key" \
    SHIPYARD_GITHUB_APP_CACHE_DIR="$app_cache" \
    GH_REPO="$TARTCI_REPOSITORY" SHIPYARD_GH_APP_REPO="$TARTCI_REPOSITORY" \
      "$ghapp_path" api "repos/$TARTCI_REPOSITORY/commits/$commit"
  fi
}

api_repository_json() {
  if [ "$authority_env_json" = "{}" ]; then
    GH_REPO="$TARTCI_REPOSITORY" SHIPYARD_GH_APP_REPO="$TARTCI_REPOSITORY" \
      "$ghapp_path" api "repos/$TARTCI_REPOSITORY"
  else
    local app_id app_key app_cache
    app_id="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["id"])' <<<"$authority_env_json")"
    app_key="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["private_key_path"])' <<<"$authority_env_json")"
    app_cache="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["cache_dir"])' <<<"$authority_env_json")"
    SHIPYARD_GITHUB_APP_ID="$app_id" \
    SHIPYARD_GITHUB_APP_PRIVATE_KEY_PATH="$app_key" \
    SHIPYARD_GITHUB_APP_CACHE_DIR="$app_cache" \
    GH_REPO="$TARTCI_REPOSITORY" SHIPYARD_GH_APP_REPO="$TARTCI_REPOSITORY" \
      "$ghapp_path" api "repos/$TARTCI_REPOSITORY"
  fi
}

verify_source_commit() {
  local expected="$1" response repository_response canonical actual
  response="$(api_commit_json "$expected")" || return 1
  repository_response="$(api_repository_json)" || return 1
  canonical="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin).get("full_name", ""))' <<<"$repository_response")"
  actual="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin).get("sha", ""))' <<<"$response")"
  case "$canonical" in
    "$DEFAULT_TARTCI_REPOSITORY"|"$LEGACY_TARTCI_REPOSITORY") ;;
    *) echo "fleet install API returned an untrusted canonical repository: $canonical" >&2; return 1 ;;
  esac
  [ "$actual" = "$expected" ] || {
    echo "fleet install source authority returned a mismatched commit ($actual != $expected)" >&2
    return 1
  }
  printf '%s\n' "$actual"
}

source_authority_commit="$(verify_source_commit "$support_commit")" || source_authority_commit=""
[ -n "$source_authority_commit" ] || {
  echo "fleet install could not authenticate the exact TartCI source commit" >&2
  exit 3
}

if [ -n "$launcher_target" ] && [ "$launcher_layout" = v1 ]; then
  [ "$launcher_source_commit" = "$support_commit" ] || {
    echo "fleet install requires launcher and support cohorts from the same exact commit" >&2
    exit 3
  }
  launcher_authority_commit="$(verify_source_commit "$launcher_source_commit")" || launcher_authority_commit=""
  [ "$launcher_authority_commit" = "$launcher_source_commit" ] || {
    echo "fleet install could not authenticate the launcher's exact TartCI source commit" >&2
    exit 3
  }
fi

if [ -n "$launcher_target" ] && [ "$launcher_unchanged" = 1 ]; then
  verify_launcher "$launcher_target" "$launcher_source_commit" >/dev/null
  echo "launcher: unchanged, left in place: $launcher_target"
elif [ -n "$launcher_target" ]; then
  if { [ -e "$launcher_target" ] || [ -L "$launcher_target" ]; } \
      && { [ -L "$launcher_target" ] || [ ! -d "$launcher_target" ]; }; then
    echo "fleet install requires a regular app directory at the launch helper path: $launcher_target" >&2
    exit 3
  fi
  if [ -e "$launcher_target" ] || [ -L "$launcher_target" ]; then
    launcher_had_previous=1
  fi
  launcher_backup="$backup_dir/TartCILauncher.previous.app"
  launcher_touched=1
  launcher_swap_candidate="$launcher_candidate"
  durable_tree "$launcher_candidate"
  # One exchange: the launcher path always names a whole bundle, and the
  # previous one is kept in the backup for rollback() (scripts/launcher_swap.py).
  "$PYTHON_BIN" "$ROOT/scripts/launcher_swap.py" swap --target "$launcher_target" \
    --candidate "$launcher_candidate" --backup "$launcher_backup" >/dev/null
  launcher_candidate=""
  durable_tree "$launcher_target"
  verify_launcher "$launcher_target" "$launcher_source_commit" >/dev/null
  maybe_test_crash launcher
fi

# Launcher v2 runs what the generation's signed launch set says: write the
# set for these lanes, sign it through the dedicated keychain, and point at
# it. The previous pointer is kept for rollback().
if [ "$launcher_layout" = v2 ]; then
  if [ -e "$pointer_file" ] || [ -L "$pointer_file" ]; then
    pointer_backup="$backup_dir/$(basename "$pointer_file").previous"
    cp -p "$pointer_file" "$pointer_backup"
    durable_directory "$backup_dir"
  fi
  pointer_touched=1
  "$PYTHON_BIN" "$ROOT/scripts/launch_set.py" install \
    --generation "$support_root" --render-dir "$render_dir" \
    --tart-home "$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1]))["tart_home"])' "$launcher_target/Contents/Resources/policy.json")" \
    --pin "$PYTHON_BIN" --pointer "$pointer_file" \
    --floor "$HOME/.config/tartci/launcher-floor.json" \
    --root "$(cd "$SUPPORT_GENERATIONS" && pwd -P)" --team-id "$launcher_team_id" \
    --identity "$LAUNCH_SET_IDENTITY" --keychain "$LAUNCH_SET_KEYCHAIN" >/dev/null || {
    echo "fleet install could not publish the launcher v2 launch set (see above)" >&2
    exit 3
  }
  durable_file "$pointer_file"
fi

for candidate in ${candidates[@]+"${candidates[@]}"}; do
  target="$AGENTS_DIR/$(basename "$candidate")"
  backup=""
  if [ -e "$target" ] || [ -L "$target" ]; then backup="$backup_dir/$(basename "$target").previous"; mv "$target" "$backup"; durable_directory "$AGENTS_DIR"; durable_directory "$backup_dir"; fi
  changed_targets+=("$target")
  target_backups+=("$backup")
  chmod 644 "$candidate"
  durable_file "$candidate"
  mv "$candidate" "$target"
  durable_file "$target"
done
if [ "${#replacements[@]}" -gt 0 ]; then
  for label in ${replacements[@]+"${replacements[@]}"}; do
    target="$AGENTS_DIR/$label.plist"
    [ -e "$target" ] || [ -L "$target" ] || continue
    backup="$backup_dir/$(basename "$target").retired"
    mv "$target" "$backup"
    durable_directory "$AGENTS_DIR"
    durable_directory "$backup_dir"
    retired_paths+=("$target")
    retired_backups+=("$backup")
  done
fi
if [ "${#stale_targets[@]}" -gt 0 ]; then
  for target in ${stale_targets[@]+"${stale_targets[@]}"}; do
    [ -e "$target" ] || [ -L "$target" ] || continue
    backup="$backup_dir/$(basename "$target").stale"
    mv "$target" "$backup"
    durable_directory "$AGENTS_DIR"
    durable_directory "$backup_dir"
    retired_paths+=("$target")
    retired_backups+=("$backup")
  done
fi

if [ -e "$PROFILE_SNAPSHOT" ] || [ -L "$PROFILE_SNAPSHOT" ]; then
  profile_backup="$backup_dir/$(basename "$PROFILE_SNAPSHOT").previous"
  mv "$PROFILE_SNAPSHOT" "$profile_backup"
  durable_directory "$(dirname "$PROFILE_SNAPSHOT")"
  durable_directory "$backup_dir"
fi
profile_touched=1
chmod 644 "$locked_config"
durable_file "$locked_config"
mv "$locked_config" "$PROFILE_SNAPSHOT"
durable_file "$PROFILE_SNAPSHOT"

receipt_tmp="$(mktemp "$(dirname "$RECEIPT")/.macos-fleet-install.json.XXXXXX")"
if [ "${TARTCI_TESTING:-0}" = 1 ] && [ "${TARTCI_INSTALL_FAIL_AT:-}" = write-receipt ]; then
  echo "fleet install test failure: write-receipt" >&2
  exit 70
fi
"$PYTHON_BIN" "$PY" write-receipt "$PROFILE_SNAPSHOT" --agents-dir "$AGENTS_DIR" \
  --support-root "$support_root" --support-manifest "$installed_support_manifest" \
  --entrypoint "$ENTRYPOINT" --entrypoint-source "$wrapper_candidate" \
  --launch-entrypoint "$launch_entrypoint" \
  --source-authority-commit "$source_authority_commit" \
  --retired-labels-path "$retired_labels_file" \
  ${launcher_layout:+--launcher-layout "$launcher_layout"} \
  --output "$receipt_tmp" >/dev/null
if [ -e "$RECEIPT" ] || [ -L "$RECEIPT" ]; then receipt_backup="$backup_dir/$(basename "$RECEIPT").previous"; mv "$RECEIPT" "$receipt_backup"; durable_directory "$(dirname "$RECEIPT")"; durable_directory "$backup_dir"; fi
receipt_touched=1
chmod 644 "$receipt_tmp"
durable_file "$receipt_tmp"
mv "$receipt_tmp" "$RECEIPT"
durable_file "$RECEIPT"
receipt_tmp=""
if [ -e "$LOADED_RECEIPT" ] || [ -L "$LOADED_RECEIPT" ]; then
  loaded_receipt_backup="$backup_dir/$(basename "$LOADED_RECEIPT").previous"
  mv "$LOADED_RECEIPT" "$loaded_receipt_backup"
  durable_directory "$(dirname "$LOADED_RECEIPT")"
  durable_directory "$backup_dir"
fi
loaded_receipt_touched=1
maybe_test_crash receipt

# Every tartci LaunchAgent without its own TARTCI_PYTHON (the watchdog,
# reclaim, self-update) resolves the interpreter through this pin, so they run
# the same binary as the lanes. Written before the entrypoint swap, so no
# LaunchAgent of the new generation ever starts without it; the old
# generation's picker never reads it, so a rollback is unaffected.
pin_file="$(tartci_python_pin_file)"
pin_tmp="$(mktemp "$(dirname "$pin_file")/.python.pin.XXXXXX")"
printf '%s\n' "$PYTHON_BIN" >"$pin_tmp"
chmod 644 "$pin_tmp"
durable_file "$pin_tmp"
mv -f "$pin_tmp" "$pin_file"
durable_file "$pin_file"
# A working pin is in place: the watchdog's unpinned-interpreter issue closes.
rm -f "$(tartci_interpreter_refusal_file)"
# The verified mise pin (or its removal, when the profile no longer pins one).
"$PYTHON_BIN" "$ROOT/scripts/mise_pin.py" write "$CONFIG" "$HOME/.config/tartci/mise.pin"

if [ -d "$ENTRYPOINT" ] && [ ! -L "$ENTRYPOINT" ]; then
  echo "fleet install refuses a directory at the canonical TartCI entrypoint: $ENTRYPOINT" >&2
  exit 3
fi
if [ -e "$ENTRYPOINT" ] || [ -L "$ENTRYPOINT" ]; then
  wrapper_backup="$backup_dir/tartci-wrapper.previous"
  cp -pP "$ENTRYPOINT" "$wrapper_backup"
  if [ -L "$wrapper_backup" ]; then
    durable_directory "$backup_dir"
  else
    durable_file "$wrapper_backup"
  fi
fi
wrapper_touched=1
durable_file "$wrapper_candidate"
mv -f "$wrapper_candidate" "$ENTRYPOINT"
wrapper_candidate=""
durable_file "$ENTRYPOINT"
maybe_test_crash wrapper
"$PYTHON_BIN" "$PY" verify-installed "$RECEIPT" \
  --config "$PROFILE_SNAPSHOT" --agents-dir "$AGENTS_DIR" \
  --support-root "$support_root" >/dev/null

tartci_pool_lock_release
lock_owned=0
trap - EXIT
rm -rf "$stage_dir" "$plan_dir"
# leased-build, the agents' core-lease wrapper, comes from the same cohort, so
# every host runs the same copy. It is placed after the install has committed
# (the trap above is cleared), so a rolled-back install never leaves it pointing
# at a generation the tartci entrypoint left; a failure here warns and the next
# install retries. The wrapper is replaced atomically, never written through an
# existing symlink. A differing hand-placed ~/bin/leased-build (it lived
# untracked on m5studio) may shadow it: say so, and leave it for its owner.
if ! "$PYTHON_BIN" - "$LEASED_BUILD_ENTRYPOINT" "$support_root/scripts/leased-build" <<'PY'
import os, sys, tempfile
from pathlib import Path
target, source = map(Path, sys.argv[1:])
parent = target.parent
if parent.is_symlink() or not parent.is_dir() or parent.stat().st_uid != os.getuid():
    raise SystemExit("leased-build entrypoint parent must be owned and non-symlinked")
fd, tmp = tempfile.mkstemp(dir=parent, prefix=".leased-build.")
try:
    with os.fdopen(fd, "w") as handle:
        handle.write("#!/bin/bash\nexec " + str(source) + ' "$@"\n')
    os.chmod(tmp, 0o755)
    os.replace(tmp, target)
except BaseException:
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    raise
PY
then
  echo "fleet install: WARNING: could not install $LEASED_BUILD_ENTRYPOINT; the next install retries" >&2
fi
while IFS=$'\t' read -r shadow installed name; do
  [ -n "$shadow" ] || continue
  echo "fleet install: NOTICE: $shadow is a stale hand-placed copy of $name;" \
    "the tracked one is $installed. Remove it (or put ~/.local/bin first on PATH)" \
    "so agents run the installed copy." >&2
done < <("$PYTHON_BIN" "$ROOT/scripts/entrypoint_shadow.py" "$HOME" "$PATH")
stale_leased_build="$HOME/bin/leased-build"
if [ -f "$stale_leased_build" ] && ! cmp -s "$stale_leased_build" "$support_root/scripts/leased-build"; then
  case ":$PATH:" in
    *:"$HOME/bin":*) ;;
    *)
      echo "fleet install: NOTICE: $stale_leased_build is a stale hand-placed copy of leased-build;" \
        "the tracked one is $LEASED_BUILD_ENTRYPOINT. Remove it (or put ~/.local/bin first on PATH)" \
        "so agents run the installed copy." >&2
      ;;
  esac
fi
# Shared object stores this host lists get no automatic git maintenance: one
# store's background repacks ran 53 at once on m3 (2026-10-16). No list, no-op.
"$PYTHON_BIN" "$ROOT/scripts/git_maintenance_guard.py" enforce \
  || echo "fleet install: could not enforce git maintenance settings (see above)" >&2
echo "installed ${#changed_targets[@]} profile-rendered LaunchAgents; retired ${#retired_paths[@]} declared legacy LaunchAgents"
echo "pinned interpreter $PYTHON_BIN in $pin_file"
echo "verified receipt $RECEIPT; pool admission remains closed"
echo "run 'tartci pool on' at an approved idle boundary"
