#!/usr/bin/env python3
"""Validate and render dormant, capability-driven macOS Tart fleet lanes.

The rendered LaunchAgents are staging artifacts. This command never installs,
loads, enables, drains, or otherwise mutates a host runner pool.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import hashlib
import json
import os
import posixpath
import plistlib
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

import tartci_support_manifest as support_manifest
import macos_launcher_identity
import macos_launcher_probe
import host_profile
import network_profile
import pulp_reapers
import schedule_backstop_mode
import deploy_class
import support_agents
import debug_hold
import reuse_canary
import power_status
import fleet_source
import queue_scan
import launch_set
from git_object_id import is_full_object_id  # noqa: E402


SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9.-]*$")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
REQUIRED_BASE_LABELS = {"self-hosted", "macOS", "ARM64"}
LEASE_PRIORITIES = {"background", "build", "vm", "runner", "gate"}
# launchd.plist(5) documents exactly these ProcessType values.
PROCESS_TYPES = ("Background", "Standard", "Adaptive", "Interactive")
# Every fleet supervisor takes the host-global queue observation lock, so a
# supervisor in the darwinbg band is a priority inversion for the whole host:
# its GitHub calls run several times slower (confined to efficiency cores and
# throttled) while it holds the lock every other lane waits on. Background
# puts a job in that band unconditionally and Adaptive does so whenever the
# job holds no XPC transaction, which a supervisor never does. Measured on a
# loaded host, the same exhaustive scan held the lock for 154 s in the band
# and 18 s out of it, past the 120 s lock wait, so every lane went blind.
SUPERVISOR_PROCESS_TYPES = ("Standard", "Interactive")
DEFAULT_PROCESS_TYPE = "Standard"
TOP_KEYS = {
    "schema", "name", "host", "github_app", "github_scan_app", "stacked_images",
    "launch_helper", "worktree_cleanup", "lane", "build_disagreement",
    "reclaim", "leases", "guest_network", "schedule_backstop", "support_agents",
    "reuse_canary", "debug_hold", "launchd_watchdog", "mise", "rustup",
    "linux_lane", "self_update",
    "stranded_work",
}
# Opt-in lease-store policy read by scripts/leases.py through host_profile.py.
LEASES_KEYS = {
    "rank_vm_waiters", "waiter_fresh_secs",
    # Rank lanes wanting the next free macOS VM slot (scripts/slot_priority.py).
    "slot_priority", "slot_priority_promote_after_secs",
    # A lane about to serve a tagged-release class ranks ahead of merge-group.
    "slot_priority_release_first",
    # Rank a starved VM lane ahead of other repositories (scripts/fair_share.py).
    "fair_share_after_secs",
    # Fair share never takes the turn of a lane holding merge-group or
    # short-job demand (default true; false restores the old yield).
    "fair_share_hold_queue_head",
    # A yield a starved waiter does not claim lapses after this long.
    "fair_share_claim_secs",
    # A non-gate guest taking the last slot may use the gate reserve (leases.py).
    "vm_slot_lending",
    # Starvation bound of slot priority's short-job-first rule.
    "short_job_first_max_passes", "short_job_first_max_pass_secs",
}
# Opt-in guest resolvers the runner configures inside each VM before it
# registers (host_profile.guest_network_settings, providers/tart-macos/runner.sh).
GUEST_NETWORK_KEYS = {"dns_servers"}
# Report-only cross-host build disagreement check, run by the launchd watchdog
# (scripts/build_disagreement_watch.py). Keys mirror the detector's profile
# table plus the watch's own cadence and dedup knobs.
BUILD_DISAGREEMENT_KEYS = {
    "enabled", "repo", "workflow", "hours", "streak", "max_api_calls",
    "max_log_fetches", "job_names", "build_step", "interval_minutes",
    "timeout_seconds", "realert_hours",
}
HOST_KEYS = {
    "id", "home", "tart_home", "cache_root", "log_root", "published",
    "github_api_timeout_seconds", "persistent_runner_labels",
    "current_job_attempt_timeout_seconds",
    "current_job_lifecycle_budget_seconds",
    "ssh", "python",
    "agent_floor_cores", "agent_floor_pool_cores", "agent_floor_qos",
    "job_claim_max_age_seconds",
    "home_volume_floor_mode",
    "vm_dhcp_breaker", "runner_breaker",
    "overflow", "overflow_min_queued_age_seconds", "mobile",
    "external_root", "external_only_mode", "removed_lanes",
    "removed_release_labels",
    "lead_relay_command",
}
# An overflow host (`host.overflow = true`) takes only jobs that have already
# waited this long, unless a lane asks for longer: m1's Vellum lane's 20 min.
DEFAULT_OVERFLOW_MIN_QUEUED_AGE_SECONDS = 1200
SCAN_APP_REPO_PREFIX = "Generous-Corp/"
GITHUB_APP_KEYS = {"id", "private_key_path", "cache_dir"}
STACKED_IMAGE_KEYS = {
    "enabled", "minimum_macos_major", "minimum_tart_version",
    "registry_username_file", "registry_token_file", "flat_rollback",
}
LAUNCH_HELPER_KEYS = {"path", "approval_sha256_path", "identifier", "team_id"}
# A signed launcher bundle execs its own frozen copy of the support cohort.
SEALED_SUPPORT = "Contents/Resources/support"
SEALED_METADATA = "Contents/Resources/bundle.json"
WORKTREE_CLEANUP_KEYS = {
    "provider", "repo", "primary", "prefix", "main_ref",
    "apply", "max_trees", "max_gib", "timeout_seconds", "cooldown_seconds",
}
LANE_KEYS = {
    "id", "repo", "golden", "priority", "vm_cores", "vm_cores_from", "labels", "workflows", "tier",
    "runner_group_id", "registration_scope", "min_queued_age_seconds", "replaces_launchd_labels",
    "jit_github_cli", "chrome_app_dir",
    "chrome_for_testing_dir", "chrome_for_testing_version", "chrome_for_testing_sha256", "assignment_mode", "cache_root",
    "disk_probe_allow_volumes",
    "ccache_write_isolation",
    "runtime_measure", "runtime_gh_enrich", "runtime_tags",
    "assignment_omit_labels", "supervisors", "process_type",
    "assignment_scan_timeout_seconds", "assignment_scan_max_workers",
    "assignment_top_tier_receipt_max_age_seconds", "assignment_feed_rescue",
    "assignment_idle_retarget_seconds", "assignment_slot_tier_order",
    "assignment_pre_clone_demand_check", "assignment_fleet_claim_peers",
    "job_claim_labels",
    "runner_idle_timeout_seconds", "yield_to_workflow", "yield_to_labels",
    "last_slot_yield",
    "yield_max_wait_seconds", "claim_delay_seconds", "claim_delay_peers", "claim_rank",
    "fallback_preferred_hosts",
    "fallback_peer_max_age_seconds",
    "warm_vm", "warm_vm_max_park_seconds", "guest_heartbeat_stale_seconds",
    "stale_action", "job_timeout_seconds",
    "admission_precheck_overlap", "admission_precheck_overlap_backoff_seconds",
    "v2_gate_classes", "queue_merge_group_quota", "refresh_after_every_serve",
    "forced_discoveries_per_hour",
    # Slot priority's short-job-first rule (scripts/slot_priority.py).
    "short_jobs", "short_job_first",
    # PR-class claims yield to a queued merge-group run (scripts/pr_class_yield.py).
    "pr_class_yield_to_merge_group", "merge_group_grace_secs",
    # A PR-head claim waits for another repository's merge group (scripts/pr_head_yield.py).
    "yield_pr_head_to",
}
# An ephemeral Tart Linux lane for one workflow of one repository whose PR code
# is untrusted (providers/tart-linux/runner.sh, lane-isolation.lib.sh). Every
# isolation setting is fixed by the renderer, not chosen per lane: no host
# mount, Softnet guest network, hardened guest login, golden checks, a maximum
# job time and a non-gate lease. The profile chooses only what is below, within
# the bounds validate_linux_lanes enforces.
LINUX_LANE_KEYS = {
    "id", "enabled", "repo", "workflow", "workflows", "labels", "golden", "runner_group_id",
    "vm_cores", "supervisors", "max_job_seconds",
    "min_runner_version", "golden_checks", "queued_alarm_seconds",
    "runner_idle_timeout_seconds", "host_non_gate_cores", "jit_attest_key",
}
LINUX_LANE_REQUIRED = LINUX_LANE_KEYS - {
    "workflow", "workflows", "runner_idle_timeout_seconds", "jit_attest_key",
}
LINUX_LANE_BASE_LABELS = ["self-hosted", "Linux", "ARM64"]
LINUX_LANE_GOLDEN_CHECKS = ("fleet-ci",)
# 1 or 2 VMs of at most 2 cores: the lane lives in the host's non-gate budget.
LINUX_LANE_MAX_CORES = 4
# Repositories a Linux lane may serve. A lane for untrusted PR code is added
# here by a reviewed change, never by a profile alone.
LINUX_LANE_REPOS = frozenset({"danielraffel/fleet-handbook"})
# A local Tart image name: never a registry path, which `tart clone` would pull.
LINUX_LANE_GOLDEN = re.compile(r"^[A-Za-z0-9._-]+(:[A-Za-z0-9._-]+)?$")
# The root-owned, setuid Softnet the lane requires (lane-isolation.lib.sh,
# tartci_linux_softnet_preflight): a copy outside Homebrew, so a pin upgrade
# cannot replace it and no sudoers rule names a user-writable binary.
LINUX_LANE_SOFTNET_DIR = "/usr/local/libexec/tartci-softnet"
# The Softnet release that copy must be: 0.23.0, the binary in the official
# release archive (sha256 b5daa4e5...56f3e, the Homebrew formula's), which m5s
# runs with Tart 2.38.0. When the Tart/Softnet pin moves (2.42.0 / 0.26.0),
# the owner re-copies Softnet and this hash moves in the same change; until
# then the lane refuses to start rather than run an unexpected binary as root.
LINUX_LANE_SOFTNET_SHA256 = "5982c8cde55cd039d4aa71add54356224b8b8a040df1a8786f16327b421f701d"
# The listener output kept on the host per job (the job can write to it).
LINUX_LANE_MAX_LOG_MB = 16
VERSION_XYZ = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
# A short job is named, never guessed: `job` is the job's name, `workflow` (when
# given) its workflow's. Neither may hold the `|` or newline of the rendered
# TARTCI_SHORT_JOBS lines.
SHORT_JOB_KEYS = {"workflow", "job"}
SHORT_JOB_FIRST_MODES = ("off", "shadow", "on")
TIER_KEYS = {"label", "workflow", "runner_group_id"}
# An event-class-v2 lane always serves the two Pulp gate classes, in this order,
# as its first tiers. It may then declare extra event classes from this closed
# set, each with exactly its workflows. A class is served only by a lane that
# declares it, so an extra class changes nothing on a profile that omits it.
V2_GATE_CLASSES = ("pulp-build-merge-group", "pulp-build-pr-head")
V2_EXTRA_CLASS_WORKFLOWS = {
    "pulp-release-tagged": ("Release CLI", "Sign and Release"),
    "pulp-release-pr-gate": ("Release-path PR gate",),
}
LABEL = re.compile(r"^[A-Za-z0-9_.:-]+$")
REPLACED_AGENT = re.compile(
    r"^com[.]danielraffel[.](?:pulp[.]tart-runner|"
    r"[a-z0-9.-]+[.]tart-runner-[a-z0-9.-]+)$"
)
PERSISTENT_AGENT = re.compile(r"^actions[.]runner[.][A-Za-z0-9_.-]+$")
# The network profile's controller environment, verbatim. Its guest value is the
# relay port carrier (network_profile.VMNET_GATEWAY_OCTETS): runner.sh points each
# guest at its own vmnet gateway in 192.168.64.0/22.
NETWORK_PROXY_ENV = dict(network_profile.PROXY_ENV)
if not network_profile.guest_proxy_is_valid(NETWORK_PROXY_ENV["TARTCI_GUEST_HTTP_PROXY"]):
    raise ValueError("network profile guest proxy is outside vmnet's 192.168.64.0/22 gateways")


PERSISTENT_START_GRACE_SECONDS = float(os.environ.get("TARTCI_PERSISTENT_START_GRACE_SECS", "45"))
PERSISTENT_START_POLL_SECONDS = 2.0
OS_INTERPRETER = Path("/usr/bin/python3")
SYSTEM_VERSION_PLIST = Path("/System/Library/CoreServices/SystemVersion.plist")
INSTALL_HISTORY_PLIST = Path("/Library/Receipts/InstallHistory.plist")
INTERPRETER_CHANGED_BY_OS_UPDATE = "interpreter_changed_by_os_update"


class InterpreterChangedByOSUpdate(ValueError):
    """The OS-managed launch interpreter changed because macOS was updated.

    Kept a refusal (the receipt no longer describes what launchd runs) but
    named, because the remedy is routine: reinstall the same generation to
    refresh the receipt, which `fleet-macos self-update` does at its next
    idle window.
    """


def os_product_version() -> str | None:
    try:
        value = plistlib.loads(SYSTEM_VERSION_PLIST.read_bytes()).get("ProductVersion")
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    return value if isinstance(value, str) and value else None


def last_macos_install() -> tuple[float, str] | None:
    """(UTC time, version) of the newest macOS install in InstallHistory.

    SystemVersion.plist cannot date an install: its mtime is the sealed OS
    image's build time (m3: Sep 3 for a macOS 27.0 installed Sep 25). The
    install history records when softwareupdated installed "macOS <version>".
    Only those entries count; XProtect and other data updates also land there.
    """
    try:
        entries = plistlib.loads(INSTALL_HISTORY_PLIST.read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    best = None
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        name, when = entry.get("displayName"), entry.get("date")
        if not (isinstance(name, str) and name.startswith("macOS ")
                and isinstance(when, dt.datetime)):
            continue
        stamp = when.replace(tzinfo=dt.timezone.utc).timestamp()
        if best is None or stamp > best[0]:
            best = (stamp, str(entry.get("displayVersion") or name[6:]))
    return best


def os_build() -> str | None:
    """This host's macOS build (sw_vers -buildVersion), or None off macOS."""
    try:
        value = plistlib.loads(SYSTEM_VERSION_PLIST.read_bytes()).get("ProductBuildVersion")
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    return value if isinstance(value, str) and value else None


def interpreter_changed_by_os(receipt_path: Path, recorded: object, current: dict) -> str | None:
    """Evidence that an interpreter mismatch is an OS update, or None.

    Only the OS-managed /usr/bin/python3, still root-owned with the same mode
    and path, qualifies; and the OS must have changed since the receipt: a
    different build than the receipt recorded, or (receipts written before
    the build was recorded) a "macOS <version>" InstallHistory.plist entry
    dated after the receipt. SystemVersion.plist's mtime is the OS image's
    build time, not its install time, so it cannot date an update.
    Any other difference stays an ordinary, unexplained mismatch.
    """
    if not isinstance(recorded, dict):
        return None
    same_identity = (
        recorded.get("path") == current.get("path") == str(OS_INTERPRETER)
        and recorded.get("owner_uid") == current.get("owner_uid") == 0
        and recorded.get("mode") == current.get("mode")
        and recorded.get("sha256") != current.get("sha256")
    )
    if not same_identity:
        return None
    try:
        receipt = json.loads(receipt_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    recorded_build = (receipt.get("support") or {}).get("os_build")
    current_build = os_build()
    if recorded_build:
        if current_build and current_build != recorded_build:
            return f"macOS build {recorded_build} -> {current_build}"
        return None
    # Receipts written before the build was recorded: a macOS install after
    # the receipt, of the version now running.
    install = last_macos_install()
    try:
        receipt_time = receipt_path.stat().st_mtime
    except OSError:
        return None
    if install and install[0] > receipt_time and install[1] == os_product_version():
        return (f"macOS {install[1]} (build {current_build or 'unknown'}) installed "
                f"{dt.datetime.fromtimestamp(install[0], dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ}, "
                "after the receipt was written")
    return None


# The reviewed merged-main-v1 authority. Paths come from the (private) profile;
# these are the limits any profile's values must stay within.
WORKTREE_CLEANUP_FIXED = {"provider": "merged-main-v1", "repo": "Generous-Corp/pulp",
                          "main_ref": "origin/main"}
WORKTREE_CLEANUP_CAPS = {"max_trees": 8, "max_gib": 512, "timeout_seconds": 300}
WORKTREE_CLEANUP_COOLDOWN = (3600, 86400)
WORKTREE_CLEANUP_HOST = "studio"


def _canonical_volume_path(value: object, depth: int) -> PurePosixPath | None:
    """value as /Volumes/<volume>/... at least `depth` parts deep, or None."""
    if not isinstance(value, str) or not value.startswith("/Volumes/"):
        return None
    path = PurePosixPath(value)
    if (str(path) != value or ".." in path.parts or "." in path.parts
            or len(path.parts) < depth):
        return None
    return path


def worktree_cleanup_problem(cleanup: object, host: dict) -> str | None:
    """Why a profile's worktree_cleanup table is outside the reviewed limits."""
    if not isinstance(cleanup, dict) or set(cleanup) != WORKTREE_CLEANUP_KEYS:
        return "worktree_cleanup must declare the complete strict contract"
    if (any(cleanup.get(key) != value for key, value in WORKTREE_CLEANUP_FIXED.items())
            or type(cleanup.get("apply")) is not bool):
        return "worktree_cleanup is restricted to the reviewed M3 merged-main-v1 contract"
    for key, cap in WORKTREE_CLEANUP_CAPS.items():
        if type(cleanup.get(key)) is not int or not 1 <= cleanup[key] <= cap:
            return f"worktree_cleanup.{key} must be an integer from 1 to {cap}"
    low, high = WORKTREE_CLEANUP_COOLDOWN
    if type(cleanup.get("cooldown_seconds")) is not int or not low <= cleanup["cooldown_seconds"] <= high:
        return f"worktree_cleanup.cooldown_seconds must be an integer from {low} to {high}"
    # prefix: /Volumes/<volume>/<dir> at least; primary strictly inside it.
    prefix = _canonical_volume_path(cleanup.get("prefix"), 4)
    primary = _canonical_volume_path(cleanup.get("primary"), 5)
    if prefix is None or primary is None:
        return ("worktree_cleanup.prefix and .primary must be canonical absolute paths "
                "below an external volume root (/Volumes/<volume>/<dir>)")
    if prefix not in primary.parents:
        return "worktree_cleanup.primary must be inside worktree_cleanup.prefix"
    tart_home = _canonical_volume_path(host.get("tart_home"), 4)
    if host.get("id") != WORKTREE_CLEANUP_HOST or tart_home is None:
        return "worktree_cleanup is restricted to the private M3 profile"
    if tart_home.parts[:3] != prefix.parts[:3]:
        return "worktree_cleanup.prefix must be on the same volume as host.tart_home"
    return None


def fail(message: str) -> None:
    raise ValueError(message)


def _verified_network_overlay(
    installed: Path, base_body: bytes, config: Path
) -> bytes | None:
    """Return a receipted host-network overlay, or None when it is not exact."""
    if installed.is_symlink() or not installed.is_file():
        return None
    receipt_path = network_profile.applied_receipt_path(
        network_profile.default_profile_path()
    )
    try:
        receipt = json.loads(receipt_path.read_text())
        body = installed.read_bytes()
        value = plistlib.loads(body)
        base = plistlib.loads(base_body)
    except (OSError, json.JSONDecodeError, plistlib.InvalidFileException):
        return None
    if not isinstance(receipt, dict) or receipt.get("schema_version") != 1:
        return None
    label = value.get("Label")
    agent = (receipt.get("agents") or {}).get(label)
    owner = ((receipt.get("ownership") or {}).get("controllers") or {}).get(label)
    if not isinstance(agent, dict) or set(agent) != {"digest", "path", "state"}:
        return None
    if (
        Path(str(agent.get("path", ""))).resolve() != installed.resolve()
        or agent.get("state") not in {"staged", "loaded"}
        or agent.get("digest") != hashlib.sha256(
            plistlib.dumps(value, sort_keys=True)
        ).hexdigest()
    ):
        return None
    if not isinstance(owner, dict) or set(owner) != {"environment", "path"}:
        return None
    original = owner.get("environment")
    if (
        Path(str(owner.get("path", ""))).resolve() != installed.resolve()
        or not isinstance(original, dict)
    ):
        return None
    if set(original) != set(NETWORK_PROXY_ENV):
        return None
    environment = value.get("EnvironmentVariables")
    if not isinstance(environment, dict):
        return None
    if any(environment.get(key) != wanted for key, wanted in NETWORK_PROXY_ENV.items()):
        return None
    restored = dict(environment)
    for key, state in original.items():
        if not isinstance(state, dict) or set(state) not in (
            {"present"}, {"present", "value"}
        ) or not isinstance(state.get("present"), bool):
            return None
        if state["present"]:
            if set(state) != {"present", "value"} or not isinstance(state["value"], str):
                return None
            restored[key] = state["value"]
        else:
            if set(state) != {"present"}:
                return None
            restored.pop(key, None)
    value["EnvironmentVariables"] = restored
    if value != base or plistlib.dumps(value, sort_keys=False) != base_body:
        return None
    return body


def _symlinked_component(path: PurePosixPath) -> str | None:
    """The first existing component of ``path`` that is a symlink, if any."""
    current = PurePosixPath("/")
    for part in path.parts[1:]:
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(mode):
            return current.as_posix()
    return None


def validate_short_jobs(lane_id: str, lane: dict, data: dict) -> None:
    """`short_jobs` / `short_job_first`: explicit names, a known switch, a ranker to act.

    The rule lives in slot priority and reads the queue_scan detail file, so a
    lane that declares short jobs needs `[leases] slot_priority` on and a
    queue_scan lane (event-class-v2 lanes scan with assignment_scan, which
    does not count short jobs).
    """
    short_jobs = lane.get("short_jobs")
    mode = lane.get("short_job_first")
    if short_jobs is None:
        if mode is not None:
            fail(f"lane {lane_id}: short_job_first needs short_jobs")
        return
    if not isinstance(short_jobs, list) or not short_jobs:
        fail(f"lane {lane_id}: short_jobs must be a nonempty list of tables")
    seen = set()
    for entry in short_jobs:
        if not isinstance(entry, dict) or set(entry) - SHORT_JOB_KEYS or "job" not in entry:
            fail(f"lane {lane_id}: each short_jobs entry is a table with job and "
                 "an optional workflow")
        for key in ("workflow", "job"):
            value = entry.get(key, "" if key == "workflow" else None)
            if (not isinstance(value, str) or (key == "job" and not value.strip())
                    or "|" in value or "\n" in value or "\r" in value
                    or value != value.strip()):
                fail(f"lane {lane_id}: short_jobs {key} must be a trimmed string "
                     "without | or a newline")
        pair = (entry.get("workflow", ""), entry["job"])
        if pair in seen:
            fail(f"lane {lane_id}: short_jobs lists {pair[1]!r} twice")
        seen.add(pair)
    if mode is not None and mode not in SHORT_JOB_FIRST_MODES:
        fail(f'lane {lane_id}: short_job_first must be "off", "shadow" or "on"')
    if lane.get("assignment_mode") == "event-class-v2":
        fail(f"lane {lane_id}: short_jobs needs a queue_scan lane, not event-class-v2")
    leases_table = data.get("leases") if isinstance(data.get("leases"), dict) else {}
    if leases_table.get("slot_priority", "off") == "off":
        fail(f"lane {lane_id}: short_jobs needs [leases] slot_priority shadow or on")


def validate_fleet_api_budget(lane_id: str, lane: dict) -> None:
    """Refuse a lane whose queue-scan settings fail queue_scan.py's own fleet
    API budget check, which would leave the lane scan-blind at runtime."""
    forced = lane.get("forced_discoveries_per_hour")
    if forced is None:
        forced = 0
    defaults = queue_scan.BUDGET_DEFAULTS
    calls = queue_scan.fleet_discovery_calls_per_hour(
        discovery_ttl=defaults["TARTCI_QUEUE_DISCOVERY_TTL_SECS"],
        maximum_calls=queue_scan.scan_maximum_calls(
            defaults["TARTCI_QUEUE_RUN_PAGES"], defaults["TARTCI_QUEUE_JOB_FETCHES"]),
        expected_fleet_hosts=defaults["TARTCI_QUEUE_EXPECTED_FLEET_HOSTS"],
        expected_discovery_namespaces=defaults["TARTCI_QUEUE_EXPECTED_DISCOVERY_NAMESPACES"],
        forced_discoveries_per_hour=forced,
    )
    budget = defaults["TARTCI_QUEUE_FLEET_API_BUDGET_PER_HOUR"]
    if calls > budget:
        fail(f"lane {lane_id}: shared discovery settings exceed fleet API budget "
             f"({calls} > {budget} calls/hour) at forced_discoveries_per_hour = {forced}; "
             "queue_scan.py would refuse every scan on this lane")


def validate_pr_class_yield(lane_id: str, lane: dict) -> None:
    """`pr_class_yield_to_merge_group` / `merge_group_grace_secs`: a switch on a lane with the tiers.

    The PR class is the tiers ranked below the lane's one `*-merge-group` tier,
    so the lane needs exactly one such tier and at least one tier after it. The
    gate lives in the tier loop only (not event-class-v2).
    """
    switch = lane.get("pr_class_yield_to_merge_group")
    grace = lane.get("merge_group_grace_secs")
    if switch is None:
        if grace is not None:
            fail(f"lane {lane_id}: merge_group_grace_secs needs pr_class_yield_to_merge_group")
        return
    if type(switch) is not bool:
        fail(f"lane {lane_id}: pr_class_yield_to_merge_group must be a boolean")
    if grace is not None and (type(grace) is not int or not 30 <= grace <= 600):
        fail(f"lane {lane_id}: merge_group_grace_secs must be an integer from 30 to 600")
    if not switch:
        return
    if lane.get("assignment_mode") == "event-class-v2":
        fail(f"lane {lane_id}: pr_class_yield_to_merge_group needs a tier lane, "
             "not event-class-v2")
    if lane.get("min_queued_age_seconds", 0):
        # A just-queued merge-group job cannot count under a minimum age, so a
        # hold would idle the whole grace period.
        fail(f"lane {lane_id}: pr_class_yield_to_merge_group needs min_queued_age_seconds = 0")
    labels = [str(tier.get("label", "")) for tier in (lane.get("tier") or [])
              if isinstance(tier, dict)]
    mg = [index for index, label in enumerate(labels) if label.endswith("-merge-group")]
    if len(mg) != 1 or mg[0] == len(labels) - 1:
        fail(f"lane {lane_id}: pr_class_yield_to_merge_group needs exactly one "
             "[[lane.tier]] label ending -merge-group and at least one tier after it")


PR_HEAD_YIELD_KEYS = {"repo", "class", "tier", "slots"}


def validate_pr_head_yield(data: dict, lanes: list) -> None:
    """`yield_pr_head_to = [{ repo, class = "merge_group", tier, slots }]`.

    One entry per lane. `tier` is the lane's PR-head tier label (the only claim
    held), `slots` the supervisors it applies to, and `repo` another
    repository with a lane on this host (its lanes' detail files are the
    demand read). Slot priority must be on: only then do scans write detail.
    """
    repos = {str(lane.get("repo", "")) for lane in lanes if isinstance(lane, dict)}
    for lane in lanes:
        if not isinstance(lane, dict) or "yield_pr_head_to" not in lane:
            continue
        lane_id = lane.get("id", "")
        rows = lane["yield_pr_head_to"]
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            fail(f"lane {lane_id}: yield_pr_head_to must be a list of one table")
        row = rows[0]
        if set(row) != PR_HEAD_YIELD_KEYS:
            fail(f"lane {lane_id}: yield_pr_head_to needs exactly {sorted(PR_HEAD_YIELD_KEYS)}")
        repo = row["repo"]
        if not isinstance(repo, str) or not REPO.fullmatch(repo) or repo == lane.get("repo"):
            fail(f"lane {lane_id}: yield_pr_head_to.repo must be another OWNER/REPO")
        if repo not in repos:
            fail(f"lane {lane_id}: yield_pr_head_to.repo {repo} has no lane on this host")
        if row["class"] != "merge_group":
            fail(f'lane {lane_id}: yield_pr_head_to.class must be "merge_group"')
        labels = {str(tier.get("label", "")) for tier in (lane.get("tier") or [])
                  if isinstance(tier, dict)}
        tier = row["tier"]
        if not isinstance(tier, str) or tier not in labels or "release" in tier \
                or tier.endswith("-merge-group"):
            fail(f"lane {lane_id}: yield_pr_head_to.tier must be one of the lane's "
                 "PR-head [[lane.tier]] labels")
        slots = row["slots"]
        supervisors = lane.get("supervisors", 1)
        if (not isinstance(slots, list) or not slots
                or not all(type(s) is int and 1 <= s <= supervisors for s in slots)
                or len(slots) != len(set(slots))):
            fail(f"lane {lane_id}: yield_pr_head_to.slots must list unique supervisor "
                 f"slots from 1 to {supervisors}")
        if (data.get("leases") or {}).get("slot_priority", "off") == "off":
            fail(f"lane {lane_id}: yield_pr_head_to needs [leases] slot_priority on or shadow")


def pr_head_yield_env(data: dict, lane: dict, slot: int) -> dict[str, str]:
    """TARTCI_PR_HEAD_YIELD_* for one slot, or nothing."""
    rows = lane.get("yield_pr_head_to") or []
    if not rows or slot not in rows[0]["slots"]:
        return {}
    row = rows[0]
    host = data["host"]
    dirs = []
    for other in data.get("lane") or []:
        if not isinstance(other, dict) or other.get("repo") != row["repo"]:
            continue
        for other_slot in range(1, int(other.get("supervisors", 1)) + 1):
            identity = other["id"] if other_slot == 1 else f"{other['id']}-slot{other_slot}"
            dirs.append(f"{host['home']}/.tartci/state/macos-fleet/{identity}")
    return {
        "TARTCI_PR_HEAD_YIELD_REPO": row["repo"],
        "TARTCI_PR_HEAD_YIELD_TIER": row["tier"],
        "TARTCI_PR_HEAD_YIELD_DIRS": "\n".join(dirs),
    }


def validate_lane_cache_roots(host: dict, lanes: list) -> None:
    """A lane-owned cache root is mounted only into that lane's runner group.

    The host ``cache_root`` backs the ccache that every lane's VM mounts
    writable, so any job on any lane can plant an object a later job links. A
    lane that signs or publishes sets its own ``cache_root``: only VMs booted
    for runner groups that list it mount it, so only their jobs write it. It
    must not nest with the host root or another root (one ``--dir`` would
    expose the other), and every lane sharing it must share its repository
    and runner group, or an untrusted lane would write the trusted cache.

    The trust boundary is the runner group, so the lane must register into an
    organization group (never the repository-wide group 1, which any
    workflow on any branch can target) and every tier must stay in that
    group. Restricting that group to the protected workflows and refs is a
    GitHub-side setting this file cannot see; the group's policy verifier
    owns it.
    """
    host_root = PurePosixPath(host["cache_root"])
    owners: dict[str, tuple] = {}
    for lane in lanes:
        if not isinstance(lane, dict) or "cache_root" not in lane:
            continue
        lane_id = lane.get("id", "")
        value = lane["cache_root"]
        if not isinstance(value, str):
            fail(f"lane {lane_id}: cache_root must be an absolute path")
        root = PurePosixPath(posixpath.normpath(value))
        if (not root.is_absolute() or root.as_posix() != value
                or any(char in value for char in ":,\r\n")):
            fail(f"lane {lane_id}: cache_root must be a normalized absolute path "
                 "without ':' or ','")
        home = PurePosixPath(host["home"])
        on_volume = (len(root.parts) >= 4 and root.parts[1] == "Volumes")
        if not ((root != home and root.is_relative_to(home)) or on_volume):
            fail(f"lane {lane_id}: cache_root must sit below host.home or a "
                 "/Volumes/<volume>/ mount, where every component is created "
                 "without following links")
        linked = _symlinked_component(root)
        if linked is not None:
            fail(f"lane {lane_id}: cache_root component {linked} is a symlink; "
                 "the VM would mount whatever it points at")
        if root == host_root or root.is_relative_to(host_root) or host_root.is_relative_to(root):
            fail(f"lane {lane_id}: cache_root must not be, contain or sit inside "
                 "host.cache_root, which every lane mounts")
        group = lane.get("runner_group_id")
        if group == 1 or lane.get("registration_scope") == "repository":
            fail(f"lane {lane_id}: a lane-owned cache_root needs an organization "
                 "runner group restricted to protected workflows, not the "
                 "repository-wide group 1")
        for tier in lane.get("tier") or []:
            if isinstance(tier, dict) and tier.get("runner_group_id", group) != group:
                fail(f"lane {lane_id}: tier {tier.get('label')!r} leaves runner group "
                     f"{group}, so its jobs would write the lane's cache_root")
        owner = (lane.get("repo"), group)
        for other, other_owner in owners.items():
            other_root = PurePosixPath(other)
            if other_root == root and other_owner != owner:
                fail(f"lane {lane_id}: cache_root {value} is shared with a lane of "
                     "another repository or runner group")
            if other_root != root and (root.is_relative_to(other_root)
                                       or other_root.is_relative_to(root)):
                fail(f"lane {lane_id}: cache_root must not nest with another "
                     "lane's cache_root")
        owners[root.as_posix()] = owner


def _declared_volume(path: str) -> str:
    """Return a stable volume hint for profile paths, including absent paths."""
    value = PurePosixPath(path)
    if len(value.parts) >= 3 and value.parts[1] == "Volumes":
        return "/" + "/".join(value.parts[1:3])
    return "/"


def _same_volume(left: str, right: str) -> bool:
    """Compare real devices when paths exist, with a profile-safe fallback."""
    try:
        return os.stat(left).st_dev == os.stat(right).st_dev
    except OSError:
        return _declared_volume(left) == _declared_volume(right)


def validate_disk_probe_volumes(host: dict, lanes: list) -> None:
    """Require each lane's writable cache and VM store to share a volume."""
    tart_home = host["tart_home"]
    for lane in lanes:
        if not isinstance(lane, dict):
            continue
        lane_id = lane.get("id", "")
        cache = lane.get("cache_root", host["cache_root"])
        allowed = lane.get("disk_probe_allow_volumes", [])
        if not isinstance(allowed, list) or not all(
            isinstance(item, str) and item == _declared_volume(item) for item in allowed
        ):
            fail(f"lane {lane_id}: disk_probe_allow_volumes must contain volume mount paths")
        if _same_volume(cache, tart_home):
            continue
        cache_volume = _declared_volume(cache)
        if cache_volume in allowed:
            continue
        fail(
            f"lane {lane_id}: disk probe paths must share a volume with host.tart_home "
            f"({tart_home}); cache_root {cache} is on {cache_volume}. "
            "Add that volume to disk_probe_allow_volumes only when the lane is reviewed."
        )


def defined_lane_ids(data: dict) -> set[str]:
    """Ids of every lane the profile renders: macOS `lane` entries and enabled `linux_lane` entries."""
    ids = {lane.get("id") for lane in data.get("lane") or [] if isinstance(lane, dict)}
    ids |= {lane.get("id") for lane in data.get("linux_lane") or []
            if isinstance(lane, dict) and lane.get("enabled") is True}
    ids.discard(None)
    return ids


def is_release_label(label: str) -> bool:
    """A label only a release job asks for: `release` is one of its dashed parts."""
    return bool(LABEL.fullmatch(label)) and "release" in label.lower().split("-")


def served_release_labels(data: dict) -> set[tuple[str, str]]:
    """(repo, label) for every release label the profile's VM lanes register."""
    served = set()
    for lane in data.get("lane") or []:
        if not isinstance(lane, dict):
            continue
        labels = lane.get("labels")
        tiers = lane.get("tier")
        names = (labels if isinstance(labels, list) else []) + [
            tier.get("label") for tier in (tiers if isinstance(tiers, list) else [])
            if isinstance(tier, dict)]
        served |= {(str(lane.get("repo")), name.lower()) for name in names
                   if isinstance(name, str) and is_release_label(name)}
    return served


def load(path: Path) -> dict:
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    if type(data.get("schema")) is not int or data["schema"] != 1:
        fail("schema must be 1")
    unknown = set(data) - TOP_KEYS
    if unknown:
        fail(f"unknown top-level keys: {sorted(unknown)}")
    if "name" in data and (
        not isinstance(data["name"], str) or not SAFE_ID.fullmatch(data["name"])
    ):
        fail("name must be a stable lowercase profile identifier")
    host = data.get("host") or {}
    if not isinstance(host, dict):
        fail("host must be a table")
    unknown = set(host) - HOST_KEYS
    if unknown:
        fail(f"unknown host keys: {sorted(unknown)}")
    lanes = data.get("lane") or []
    if not isinstance(lanes, list):
        fail("lane must be an array of tables")
    if not isinstance(host.get("id"), str) or not SAFE_ID.fullmatch(host["id"]):
        fail("host.id must be a stable lowercase fleet identifier")
    for key in ("home", "tart_home", "cache_root", "log_root"):
        value = host.get(key, "")
        if not isinstance(value, str):
            fail(f"host.{key} must be a string")
        if not value.startswith("/"):
            fail(f"host.{key} must be an absolute path")
    ssh = host.get("ssh")
    if ssh is not None and (not isinstance(ssh, str)
                            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,127}", ssh)):
        fail("host.ssh must be an SSH host alias or user@host other fleet hosts use to reach this one")
    python = host.get("python")
    if python is not None and (not isinstance(python, str) or not python.startswith("/")
                               or '"' in python or "\n" in python):
        fail("host.python must be the absolute path of this host's pinned interpreter")
    removed = host.get("removed_lanes", [])
    if (not isinstance(removed, list)
            or not all(isinstance(item, str) and SAFE_ID.fullmatch(item) for item in removed)
            or len(set(removed)) != len(removed)):
        fail("host.removed_lanes must be a list of unique lane ids")
    still_defined = sorted(set(removed) & defined_lane_ids(data))
    if still_defined:
        fail(f"host.removed_lanes names lanes the profile still defines: {still_defined}")
    gone = host.get("removed_release_labels", [])
    if (not isinstance(gone, list)
            or not all(isinstance(item, str) and is_release_label(item) for item in gone)
            or len(set(gone)) != len(gone)):
        fail("host.removed_release_labels must be a list of unique release labels")
    still_served = sorted(set(gone) & {label for _, label in served_release_labels(data)})
    if still_served:
        fail(f"host.removed_release_labels names labels the profile still serves: {still_served}")
    if "published" in host and type(host["published"]) is not bool:
        fail("host.published must be a boolean")
    github_api_timeout = host.get("github_api_timeout_seconds")
    if github_api_timeout is not None and (
            type(github_api_timeout) is not int
            or not 5 <= github_api_timeout <= 60):
        fail("host.github_api_timeout_seconds must be an integer from 5 through 60")
    attempt_timeout = host.get("current_job_attempt_timeout_seconds")
    if attempt_timeout is not None and (
            type(attempt_timeout) is not int
            or not 30 <= attempt_timeout <= 600):
        fail(
            "host.current_job_attempt_timeout_seconds must be an integer "
            "from 30 through 600"
        )
    lifecycle_budget = host.get("current_job_lifecycle_budget_seconds")
    if lifecycle_budget is not None and (
            type(lifecycle_budget) is not int
            or not 60 <= lifecycle_budget <= 1800):
        fail(
            "host.current_job_lifecycle_budget_seconds must be an integer "
            "from 60 through 1800"
        )
    # An attempt is lowered to whatever the lifecycle budget has left, so a
    # budget below the attempt silently shortens every observation.
    if (
        attempt_timeout is not None
        and lifecycle_budget is not None
        and lifecycle_budget < attempt_timeout
    ):
        fail(
            "host.current_job_lifecycle_budget_seconds must be at least "
            "host.current_job_attempt_timeout_seconds"
        )
    # Opt-in agent core floor (see host_profile.agent_floor_settings). Validated
    # here so a typo fails the install instead of silently leaving agents at -j2;
    # the lease store itself treats an unreadable value as "off".
    agent_floor = host.get("agent_floor_cores")
    if agent_floor is not None and (type(agent_floor) is not int or not 0 <= agent_floor <= 32):
        fail("host.agent_floor_cores must be an integer from 0 through 32")
    # How long this host's published boot claims may count on other hosts
    # (scripts/job_claim.py). Only a host whose lanes hold claims longer than
    # the consumers' default, such as one that waits for a lease after
    # claiming, declares it; it can never exceed the claim TTL.
    max_age = host.get("job_claim_max_age_seconds")
    if max_age is not None and (type(max_age) is not int or not 60 <= max_age <= 1800):
        fail("host.job_claim_max_age_seconds must be an integer from 60 through 1800")
    # The host VM-DHCP breaker (scripts/vm_dhcp_breaker.py) is on by default;
    # only `false` is ever written, to turn it off on one host.
    dhcp_breaker = host.get("vm_dhcp_breaker")
    if dhcp_breaker is not None and type(dhcp_breaker) is not bool:
        fail("host.vm_dhcp_breaker must be a boolean")
    # The runner-unreachable breaker (scripts/runner_breaker.py), on by default.
    runner_breaker = host.get("runner_breaker")
    if runner_breaker is not None and type(runner_breaker) is not bool:
        fail("host.runner_breaker must be a boolean")
    overflow = host.get("overflow")
    if overflow is not None and type(overflow) is not bool:
        fail("host.overflow must be a boolean")
    # A mobile host (a laptop) may be set `tartci host mode away`; it renders
    # nothing and changes no default.
    mobile = host.get("mobile")
    if mobile is not None and type(mobile) is not bool:
        fail("host.mobile must be a boolean")
    overflow_age = host.get("overflow_min_queued_age_seconds")
    if overflow_age is not None and (overflow is not True or type(overflow_age) is not int
                                     or not 60 <= overflow_age <= 7200):
        fail("host.overflow_min_queued_age_seconds must be an integer from 60 through 7200, "
             "with host.overflow = true")
    # The argv lead_relay pages through; unset (the committed default) means no relay.
    relay_command = host.get("lead_relay_command")
    if relay_command is not None:
        if not isinstance(relay_command, str) or not relay_command.strip():
            fail("host.lead_relay_command must be a non-empty string")
        try:
            shlex.split(relay_command)
        except ValueError:
            fail("host.lead_relay_command must be a shell-quoted argv")
    agent_floor_qos = host.get("agent_floor_qos")
    if agent_floor_qos is not None and agent_floor_qos not in ("utility", "background"):
        fail('host.agent_floor_qos must be "utility" or "background"')
    floor_mode = host.get("home_volume_floor_mode")
    if floor_mode is not None and floor_mode not in ("report", "refuse"):
        fail('host.home_volume_floor_mode must be "report" or "refuse"')
    external_root = host.get("external_root")
    if external_root is not None:
        if (not isinstance(external_root, str) or not external_root.startswith("/Volumes/")
                or external_root.endswith("/") or "//" in external_root
                or "/../" in external_root + "/"):
            fail("host.external_root must be a normalized /Volumes/<name> path")
        if not (host["tart_home"] + "/").startswith(external_root + "/"):
            fail("host.external_root must contain host.tart_home: an external-only host "
                 "keeps its Tart store on the external volume")
    only_mode = host.get("external_only_mode")
    if only_mode is not None and only_mode != "report":
        fail('host.external_only_mode must be "report" (refuse mode is not enabled yet)')
    if only_mode is not None and external_root is None:
        fail("host.external_only_mode needs host.external_root")
    agent_floor_pool = host.get("agent_floor_pool_cores")
    if agent_floor_pool is not None:
        if type(agent_floor_pool) is not int or not 0 <= agent_floor_pool <= 64:
            fail("host.agent_floor_pool_cores must be an integer from 0 through 64")
        if agent_floor_pool < (agent_floor or 0):
            fail("host.agent_floor_pool_cores must be at least host.agent_floor_cores")
    persistent_labels = host.get("persistent_runner_labels", [])
    if (
        not isinstance(persistent_labels, list)
        or not all(
            isinstance(label, str) and PERSISTENT_AGENT.fullmatch(label)
            for label in persistent_labels
        )
        or len(persistent_labels) != len(set(persistent_labels))
    ):
        fail(
            "host.persistent_runner_labels must contain unique actions.runner.* labels"
        )
    if host["tart_home"] == host["home"] or host["log_root"] == host["home"]:
        fail("Tart and log roots may not be the host home directory itself")
    helper = data.get("launch_helper")
    external_tart_home = PurePosixPath(host["tart_home"]).parts[:2] == ("/", "Volumes")
    if helper is not None:
        if not isinstance(helper, dict) or set(helper) != LAUNCH_HELPER_KEYS:
            fail("launch_helper must declare path, approval_sha256_path, identifier, and team_id")
        expected_path = PurePosixPath(host["home"]) / ".local/libexec/TartCILauncher.app"
        if helper.get("path") != str(expected_path):
            fail("launch_helper.path must be the stable host-local TartCI launcher path")
        # One approval digest per host, named for it (m3, m5studio), always in
        # the host's private tartci config directory.
        approval = helper.get("approval_sha256_path")
        approval_dir = str(PurePosixPath(host["home"]) / ".config/tartci")
        if (not isinstance(approval, str)
                or str(PurePosixPath(approval).parent) != approval_dir
                or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}-launcher-approved\.sha256",
                                    PurePosixPath(approval).name)):
            fail("launch_helper.approval_sha256_path must be "
                 f"{approval_dir}/<host>-launcher-approved.sha256")
        if helper.get("identifier") != "com.danielraffel.tartci.launcher":
            fail("launch_helper.identifier must be com.danielraffel.tartci.launcher")
        if (not isinstance(helper.get("team_id"), str)
                or not re.fullmatch(r"[A-Z0-9]{10}", helper["team_id"])):
            fail("launch_helper.team_id must be a ten-character Apple Team ID")
        # Any external volume name works (m3: Workshop, m5studio: Atelier); the
        # store must sit below the volume root, never be the mount point itself.
        if len(PurePosixPath(host["tart_home"]).parts) < 4:
            fail("launch_helper requires a Tart store below an external volume root "
                 "(/Volumes/<volume>/<dir>)")
    if external_tart_home and helper is None:
        fail("an external-volume Tart home requires a verified signed launch_helper")
    if helper is not None and not external_tart_home:
        fail("launch_helper is reserved for an external-volume Tart home")
    cleanup = data.get("worktree_cleanup")
    if cleanup is not None:
        problem = worktree_cleanup_problem(cleanup, host)
        if problem:
            fail(problem)
    if "mise" in data:
        # The pinned mise binary (scripts/mise_pin.py); the installer verifies
        # the binary itself before writing any LaunchAgent.
        import mise_pin  # noqa: PLC0415 - sibling script, loaded only when declared

        errors = mise_pin.table_errors(data["mise"])
        if errors:
            fail("; ".join(errors))
    if "rustup" in data:
        # The host's rustup never self-updates (scripts/rustup_settings.py).
        import rustup_settings  # noqa: PLC0415 - sibling script, loaded only when declared

        errors = rustup_settings.table_errors(data["rustup"])
        if errors:
            fail("; ".join(errors))
    watchdog = data.get("launchd_watchdog")
    if watchdog is not None:
        # The watchdog's frozen-lane threshold, rendered into its plist by the
        # support-agents step; it lived only on hand-edited plists (#195).
        if not isinstance(watchdog, dict) or set(watchdog) - support_agents.WATCHDOG_KEYS:
            fail("launchd_watchdog must be a table with only "
                 f"{sorted(support_agents.WATCHDOG_KEYS)}")
        stale = watchdog.get("stale_log_seconds")
        if stale is not None and (type(stale) is not int or not 600 <= stale <= 14400):
            fail("launchd_watchdog.stale_log_seconds must be an integer from 600 "
                 "through 14400")
        # The command that opens the store from a TCC-granted context; it is
        # what lets the watchdog run the root heal (scripts/tcc_wedge.py).
        if "tcc_context_probe" in watchdog:
            problem = support_agents.context_probe_problem(
                watchdog["tcc_context_probe"], host.get("tart_home"))
            if problem:
                fail(problem)
    disagreement = data.get("build_disagreement")
    if disagreement is not None:
        if not isinstance(disagreement, dict):
            fail("build_disagreement must be a table")
        unknown = set(disagreement) - BUILD_DISAGREEMENT_KEYS
        if unknown:
            fail(f"unknown build_disagreement keys: {sorted(unknown)}")
        if type(disagreement.get("enabled", False)) is not bool:
            fail("build_disagreement.enabled must be a boolean")
    # Opt-in: run Pulp's own build-directory reapers from tartci reclaim
    # (scripts/pulp_reapers.py). One validator for install time and run time,
    # so a profile that installs is a profile the reclaim pass acts on.
    reclaim = data.get("reclaim")
    if reclaim is not None:
        problems = pulp_reapers.validate_table(reclaim)
        if problems:
            fail("; ".join(problems))
    # Which host dispatches the schedule backstop (live), rehearses it
    # (dry-run), or carries none (off, the default). Same reader as the
    # installer, so a profile that installs is a profile it acts on.
    problems = schedule_backstop_mode.validate(data.get(schedule_backstop_mode.KEY))
    if problems:
        fail("; ".join(problems))
    # Self-update's heavy-queue bound for capacity-class changes (off by
    # default). Same validator as the runtime reader in fleet_self_update.
    problems = deploy_class.validate_table(data.get(deploy_class.TABLE))
    if problems:
        fail("; ".join(problems))
    # Which hosts run the reuse canary. Same validator as the runtime reader.
    canary = data.get(reuse_canary.TABLE)
    if canary is not None:
        problems = reuse_canary.validate_table(canary)
        if problems:
            fail("; ".join(problems))
    # Whether this host keeps failed gate VMs for debugging (off by default).
    hold = data.get(debug_hold.TABLE)
    if hold is not None:
        problems = debug_hold.validate_table(hold)
        if problems:
            fail("; ".join(problems))
    # Which support LaunchAgents this host carries (checked after the agents'
    # own tables, whose errors are more specific). Same validator as the
    # runtime reader, so a profile that installs is a profile it acts on.
    problems = support_agents.validate(data)
    if problems:
        fail("; ".join(problems))
    lease_policy = data.get("leases")
    if lease_policy is not None:
        if not isinstance(lease_policy, dict):
            fail("leases must be a table")
        unknown = set(lease_policy) - LEASES_KEYS
        if unknown:
            fail(f"unknown leases keys: {sorted(unknown)}")
        if type(lease_policy.get("rank_vm_waiters", False)) is not bool:
            fail("leases.rank_vm_waiters must be a boolean")
        if type(lease_policy.get("vm_slot_lending", False)) is not bool:
            fail("leases.vm_slot_lending must be a boolean")
        fresh = lease_policy.get("waiter_fresh_secs", 90)
        if type(fresh) is not int or not 30 <= fresh <= 600:
            fail("leases.waiter_fresh_secs must be an integer from 30 to 600")
        if lease_policy.get("slot_priority", "off") not in ("off", "shadow", "on"):
            fail('leases.slot_priority must be "off", "shadow" or "on"')
        promote = lease_policy.get("slot_priority_promote_after_secs", 2700)
        if type(promote) is not int or not 300 <= promote <= 14400:
            fail("leases.slot_priority_promote_after_secs must be an integer from 300 to 14400")
        if type(lease_policy.get("slot_priority_release_first", False)) is not bool:
            fail("leases.slot_priority_release_first must be a boolean")
        fair = lease_policy.get("fair_share_after_secs", 0)
        if type(fair) is not int or not (fair == 0 or 300 <= fair <= 14400):
            fail("leases.fair_share_after_secs must be 0 or an integer from 300 to 14400")
        if type(lease_policy.get("fair_share_hold_queue_head", True)) is not bool:
            fail("leases.fair_share_hold_queue_head must be a boolean")
        claim = lease_policy.get("fair_share_claim_secs", 300)
        if type(claim) is not int or not (claim == 0 or 60 <= claim <= 3600):
            fail("leases.fair_share_claim_secs must be 0 or an integer from 60 to 3600")
        passes = lease_policy.get("short_job_first_max_passes", 1)
        if type(passes) is not int or not 1 <= passes <= 10:
            fail("leases.short_job_first_max_passes must be an integer from 1 to 10")
        pass_secs = lease_policy.get("short_job_first_max_pass_secs", 600)
        if type(pass_secs) is not int or not 60 <= pass_secs <= 3600:
            fail("leases.short_job_first_max_pass_secs must be an integer from 60 to 3600")
    guest_network = data.get("guest_network")
    if guest_network is not None:
        if not isinstance(guest_network, dict):
            fail("guest_network must be a table")
        unknown = set(guest_network) - GUEST_NETWORK_KEYS
        if unknown:
            fail(f"unknown guest_network keys: {sorted(unknown)}")
        if host_profile.normalize_guest_dns_servers(guest_network.get("dns_servers")) is None:
            fail("guest_network.dns_servers must list 1 to "
                 f"{host_profile.GUEST_DNS_MAX_SERVERS} distinct routable IP addresses")
    for app_table in ("github_app", "github_scan_app"):
        github_app = data.get(app_table)
        if github_app is not None:
            if not isinstance(github_app, dict):
                fail(f"{app_table} must be a table")
            unknown = set(github_app) - GITHUB_APP_KEYS
            if unknown:
                fail(f"unknown {app_table} keys: {sorted(unknown)}")
            if set(github_app) != GITHUB_APP_KEYS:
                fail(f"{app_table} must declare id, private_key_path, and cache_dir together")
            if (not isinstance(github_app["id"], str)
                    or not re.fullmatch(r"[1-9][0-9]*", github_app["id"])):
                fail(f"{app_table}.id must be a positive decimal string")
            home = PurePosixPath(host["home"])
            for key, required_root in (
                    ("private_key_path", home / ".config/shipyard/github-apps"),
                    ("cache_dir", home / ".config/shipyard")):
                value = github_app[key]
                if not isinstance(value, str):
                    fail(f"{app_table}.{key} must be an absolute host-local Shipyard path")
                normalized = PurePosixPath(posixpath.normpath(value))
                try:
                    relative = normalized.relative_to(required_root)
                except ValueError:
                    relative = None
                if (not normalized.is_absolute() or normalized.as_posix() != value
                        or relative is None or not relative.parts):
                    fail(f"{app_table}.{key} must be an absolute host-local Shipyard path")
    stacked = data.get("stacked_images")
    if stacked is not None and not isinstance(stacked, dict):
        fail("stacked_images must be a table")
    if stacked is not None:
        unknown = set(stacked) - STACKED_IMAGE_KEYS
        if unknown:
            fail(f"unknown stacked_images keys: {sorted(unknown)}")
        if set(stacked) != STACKED_IMAGE_KEYS:
            fail("stacked_images must declare every rollout and rollback field")
        if type(stacked["enabled"]) is not bool:
            fail("stacked_images.enabled must be a boolean")
        if stacked["enabled"]:
            fail("stacked_images.enabled cannot be true before provider support and benchmark graduation")
        if type(stacked["minimum_macos_major"]) is not int or stacked["minimum_macos_major"] < 27:
            fail("stacked_images.minimum_macos_major must be an integer of at least 27")
        if (not isinstance(stacked["minimum_tart_version"], str)
                or not re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", stacked["minimum_tart_version"])):
            fail("stacked_images.minimum_tart_version must be a semantic version")
        secret_root = PurePosixPath(host["home"]) / ".config/pulp/secrets"
        secret_paths: list[PurePosixPath] = []
        for key in ("registry_username_file", "registry_token_file"):
            value = stacked[key]
            if not isinstance(value, str):
                fail(f"stacked_images.{key} must be an absolute host-local Pulp secret path")
            normalized = PurePosixPath(posixpath.normpath(value))
            try:
                relative = normalized.relative_to(secret_root)
            except ValueError:
                relative = None
            if (not normalized.is_absolute() or normalized.as_posix() != value
                    or relative is None or not relative.parts):
                fail(f"stacked_images.{key} must be an absolute host-local Pulp secret path")
            secret_paths.append(normalized)
        if secret_paths[0] == secret_paths[1]:
            fail("stacked_images registry username and token paths must be distinct")
        if not isinstance(stacked["flat_rollback"], str) or not stacked["flat_rollback"].strip():
            fail("stacked_images.flat_rollback must name the retained flat golden")
    if not lanes:
        fail("at least one [[lane]] is required")
    if sum(1 for lane in lanes if isinstance(lane, dict) and lane.get("warm_vm") is True) > 1:
        fail("at most one lane per host may set warm_vm = true (one parked VM per host)")
    generated_labels: set[str] = set()
    for lane in lanes:
        if not isinstance(lane, dict):
            fail("each lane must be a table")
        supervisors = lane.get("supervisors", 1)
        if type(supervisors) is not int or supervisors not in (1, 2):
            fail(f"lane {lane.get('id', '')}: supervisors must be 1 or 2")
        for slot in range(1, supervisors + 1):
            generated_labels.add(
                f"com.danielraffel.tartci.tart-runner-macos-fleet."
                f"{host['id']}.{lane.get('id', '')}"
                f"{'' if slot == 1 else f'.slot{slot}'}"
            )
    validate_lane_cache_roots(host, lanes)
    validate_disk_probe_volumes(host, lanes)
    validate_pr_head_yield(data, lanes)
    seen: set[str] = set()
    replaced: set[str] = set()
    for lane in lanes:
        if not isinstance(lane, dict):
            fail("each lane must be a table")
        unknown = set(lane) - LANE_KEYS
        if unknown:
            fail(f"unknown lane keys: {sorted(unknown)}")
        lane_id = lane.get("id", "")
        if not isinstance(lane_id, str):
            fail("lane id must be a string")
        if not SAFE_ID.fullmatch(lane_id) or lane_id in seen:
            fail(f"lane id is invalid or duplicated: {lane_id!r}")
        seen.add(lane_id)
        if not isinstance(lane.get("repo"), str) or not REPO.fullmatch(lane["repo"]):
            fail(f"lane {lane_id}: repo must be OWNER/REPO")
        runner_group_id = lane.get("runner_group_id")
        registration_scope = lane.get("registration_scope")
        if registration_scope not in (None, "repository"):
            fail(
                f"lane {lane_id}: registration_scope must be repository when declared"
            )
        repository_scoped = runner_group_id == 1 and registration_scope == "repository"
        if (type(runner_group_id) is not int or runner_group_id < 1
                or (runner_group_id == 1 and not repository_scoped)
                or (runner_group_id > 1 and registration_scope is not None)):
            fail(
                f"lane {lane_id}: runner_group_id must be an explicit "
                "non-Default GitHub runner group integer, or group 1 with "
                "registration_scope = repository"
            )
        labels = lane.get("labels") or []
        if (not isinstance(labels, list) or not labels
                or not all(isinstance(value, str) and value for value in labels)
                or not all(LABEL.fullmatch(value) for value in labels)
                or len(labels) != len(set(labels))
                or not REQUIRED_BASE_LABELS.issubset(labels)):
            fail(f"lane {lane_id}: labels must be unique and include {sorted(REQUIRED_BASE_LABELS)}")
        if "spectr-release" in {label.lower() for label in labels}:
            fail(f"lane {lane_id}: spectr-release requires a host-native runner")
        if not isinstance(lane.get("golden"), str) or not lane["golden"].strip():
            fail(f"lane {lane_id}: golden must be a nonempty string")
        age = lane.get("min_queued_age_seconds", 0)
        if type(age) is not int or age < 0:
            fail(f"lane {lane_id}: min_queued_age_seconds must be a nonnegative integer")
        quota = lane.get("queue_merge_group_quota")
        if quota is not None and (type(quota) is not int or quota < 0):
            fail(f"lane {lane_id}: queue_merge_group_quota must be a nonnegative integer")
        refresh = lane.get("refresh_after_every_serve")
        if refresh is not None and (type(refresh) is not bool or not lane.get("tier")
                                    or lane.get("assignment_mode") == "event-class-v2"):
            # The runner implements it in the tier loop's selection only.
            fail(f"lane {lane_id}: refresh_after_every_serve must be a boolean on a "
                 "[[lane.tier]] lane that is not event-class-v2")
        forced = lane.get("forced_discoveries_per_hour")
        # A yield hold forces one uncached scan of the held run, so it states a
        # budget share exactly as a refresh lane does.
        uses_forced = bool(refresh) or lane.get("pr_class_yield_to_merge_group") is True
        if uses_forced != (forced is not None) or (
                forced is not None and (type(forced) is not int or forced < 0)):
            # Each refresh lane states its own budget share; queue_scan.py adds
            # it to the fleet API budget check.
            fail(f"lane {lane_id}: forced_discoveries_per_hour is a nonnegative integer, "
                 "required with refresh_after_every_serve or pr_class_yield_to_merge_group, "
                 "and only with them")
        if refresh and lane.get("min_queued_age_seconds", 0):
            # A just-queued job cannot count under a minimum age: pure cost.
            fail(f"lane {lane_id}: refresh_after_every_serve needs min_queued_age_seconds = 0")
        validate_short_jobs(lane_id, lane, data)
        validate_pr_class_yield(lane_id, lane)
        validate_fleet_api_budget(lane_id, lane)
        vm_cores = lane.get("vm_cores")
        if vm_cores is not None and (type(vm_cores) is not int or vm_cores < 1):
            fail(f"lane {lane_id}: vm_cores must be a positive integer")
        vm_cores_from = lane.get("vm_cores_from")
        if vm_cores_from is not None:
            if vm_cores_from != "gate-reserve":
                fail(f"lane {lane_id}: vm_cores_from must be \"gate-reserve\"")
            if vm_cores is not None:
                fail(f"lane {lane_id}: set vm_cores or vm_cores_from, not both")
        priority = lane.get("priority")
        if priority is not None and (
                not isinstance(priority, str) or priority not in LEASE_PRIORITIES):
            fail(f"lane {lane_id}: unsupported lease priority")
        supervisors = lane.get("supervisors", 1)
        if type(supervisors) is not int or supervisors not in (1, 2):
            fail(f"lane {lane_id}: supervisors must be 1 or 2")
        process_type = lane.get("process_type")
        if process_type is not None and process_type not in PROCESS_TYPES:
            fail(
                f"lane {lane_id}: process_type must be one of "
                f"{list(PROCESS_TYPES)}"
            )
        if process_type is not None and process_type not in SUPERVISOR_PROCESS_TYPES:
            fail(
                f"lane {lane_id}: process_type {process_type!r} runs the "
                "supervisor in the darwinbg band while it holds the host "
                "queue observation lock; use one of "
                f"{list(SUPERVISOR_PROCESS_TYPES)}"
            )
        assignment_mode = lane.get("assignment_mode")
        if assignment_mode is not None and assignment_mode != "event-class-v2":
            fail(f"lane {lane_id}: unsupported assignment_mode")
        if assignment_mode == "event-class-v2" and "priority" in lane:
            fail(
                f"lane {lane_id}: event-class-v2 must derive lease priority "
                "from the selected event class"
            )
        scan_timeout = lane.get("assignment_scan_timeout_seconds")
        if scan_timeout is not None and (
                assignment_mode != "event-class-v2"
                or type(scan_timeout) is not int
                or not 60 <= scan_timeout <= 300):
            fail(
                f"lane {lane_id}: assignment_scan_timeout_seconds must be an "
                "integer from 60 through 300 on an event-class-v2 lane"
            )
        scan_workers = lane.get("assignment_scan_max_workers")
        if scan_workers is not None and (
                assignment_mode != "event-class-v2"
                or type(scan_workers) is not int
                or not 1 <= scan_workers <= 4):
            fail(
                f"lane {lane_id}: assignment_scan_max_workers must be an "
                "integer from 1 through 4 on an event-class-v2 lane"
            )
        top_tier_receipt_age = lane.get(
            "assignment_top_tier_receipt_max_age_seconds"
        )
        if top_tier_receipt_age is not None and (
                assignment_mode != "event-class-v2"
                or type(top_tier_receipt_age) is not int
                or not 0 <= top_tier_receipt_age <= 300):
            fail(
                f"lane {lane_id}: assignment_top_tier_receipt_max_age_seconds "
                "must be an integer from 0 through 300 on an event-class-v2 lane"
            )
        feed_rescue = lane.get("assignment_feed_rescue")
        if feed_rescue is not None and (
                assignment_mode != "event-class-v2"
                or type(feed_rescue) is not bool):
            fail(
                f"lane {lane_id}: assignment_feed_rescue must be a boolean on "
                "an event-class-v2 lane"
            )
        pre_clone = lane.get("assignment_pre_clone_demand_check")
        if pre_clone is not None and (
                assignment_mode != "event-class-v2"
                or type(pre_clone) is not bool):
            fail(
                f"lane {lane_id}: assignment_pre_clone_demand_check must be a "
                "boolean on an event-class-v2 lane"
            )
        fleet_peers = lane.get("assignment_fleet_claim_peers")
        if fleet_peers is not None and type(fleet_peers) is not bool:
            fail(f"lane {lane_id}: assignment_fleet_claim_peers must be a boolean")
        # The labels a boot claim is keyed by, when the lane's own labels
        # carry a per-host pin: without it no two hosts share a claim key, so
        # peers' claims never match. Only the labels every host's lane shares
        # for the same jobs belong here.
        claim_labels = lane.get("job_claim_labels")
        if claim_labels is not None and (
                assignment_mode == "event-class-v2"
                or not isinstance(claim_labels, list)
                or not claim_labels
                or any(not isinstance(value, str) or not value.strip()
                       or "," in value for value in claim_labels)
                or len(claim_labels) != len(set(claim_labels))
                or not set(claim_labels) <= set(lane.get("labels") or [])):
            fail(
                f"lane {lane_id}: job_claim_labels must be unique labels the lane "
                "advertises, on a lane that is not event-class-v2"
            )
        idle_retarget = lane.get("assignment_idle_retarget_seconds")
        if idle_retarget is not None and (
                assignment_mode != "event-class-v2"
                or type(idle_retarget) is not int
                or not (idle_retarget == 0 or 60 <= idle_retarget <= 3600)):
            fail(
                f"lane {lane_id}: assignment_idle_retarget_seconds must be 0 "
                "or an integer from 60 through 3600 on an event-class-v2 lane"
            )
        fallback_hosts = lane.get("fallback_preferred_hosts")
        if fallback_hosts is not None and (
                assignment_mode != "event-class-v2"
                or not isinstance(fallback_hosts, list)
                or not fallback_hosts
                or not all(isinstance(value, str) and SAFE_ID.fullmatch(value)
                           for value in fallback_hosts)
                or len(fallback_hosts) != len(set(fallback_hosts))
                or host["id"] in fallback_hosts
                or not lane.get("min_queued_age_seconds")):
            fail(
                f"lane {lane_id}: fallback_preferred_hosts must be a non-empty "
                "list of other fleet host ids on an event-class-v2 lane with "
                "min_queued_age_seconds > 0"
            )
        fallback_age = lane.get("fallback_peer_max_age_seconds")
        if fallback_age is not None and (
                fallback_hosts is None
                or type(fallback_age) is not int
                or not 30 <= fallback_age <= 300):
            fail(
                f"lane {lane_id}: fallback_peer_max_age_seconds must be an "
                "integer from 30 through 300 beside fallback_preferred_hosts"
            )
        warm_vm = lane.get("warm_vm")
        if warm_vm is not None and type(warm_vm) is not bool:
            fail(f"lane {lane_id}: warm_vm must be a boolean")
        warm_age = lane.get("warm_vm_max_park_seconds")
        if warm_age is not None and (
                warm_vm is not True
                or type(warm_age) is not int
                or not 300 <= warm_age <= 14400):
            fail(
                f"lane {lane_id}: warm_vm_max_park_seconds must be an integer "
                "from 300 through 14400 beside warm_vm = true"
            )
        overlap = lane.get("admission_precheck_overlap")
        if overlap is not None and type(overlap) is not bool:
            fail(f"lane {lane_id}: admission_precheck_overlap must be a boolean")
        overlap_backoff = lane.get("admission_precheck_overlap_backoff_seconds")
        if overlap_backoff is not None and (
                overlap is not True
                or type(overlap_backoff) is not int
                or not 0 <= overlap_backoff <= 3600):
            fail(
                f"lane {lane_id}: admission_precheck_overlap_backoff_seconds must be "
                "an integer from 0 through 3600 beside admission_precheck_overlap = true"
            )
        guest_stale = lane.get("guest_heartbeat_stale_seconds")
        if guest_stale is not None and (
                type(guest_stale) is not int or not 120 <= guest_stale <= 3600):
            fail(
                f"lane {lane_id}: guest_heartbeat_stale_seconds must be an "
                "integer from 120 through 3600"
            )
        stale_action = lane.get("stale_action")
        if stale_action is not None and stale_action not in ("cancel-run", "stop-runner"):
            fail(
                f"lane {lane_id}: stale_action must be \"cancel-run\" or \"stop-runner\""
            )
        # Three hours: self-update and pool usage assume no VM lives longer.
        job_timeout = lane.get("job_timeout_seconds")
        if job_timeout is not None and (
                type(job_timeout) is not int or not 1800 <= job_timeout <= 10800):
            fail(
                f"lane {lane_id}: job_timeout_seconds must be an integer from "
                "1800 through 10800"
            )
        idle_timeout = lane.get("runner_idle_timeout_seconds")
        if idle_timeout is not None and (
                type(idle_timeout) is not int or not 1 <= idle_timeout <= 3600):
            fail(
                f"lane {lane_id}: runner_idle_timeout_seconds must be an "
                "integer from 1 through 3600"
            )
        yield_workflow = lane.get("yield_to_workflow")
        yield_labels = lane.get("yield_to_labels")
        if (yield_workflow is None) != (yield_labels is None):
            fail(
                f"lane {lane_id}: yield_to_workflow and yield_to_labels must "
                "be declared together"
            )
        if yield_workflow is not None and (
                not isinstance(yield_workflow, str)
                or not yield_workflow.strip()
                or any(char in yield_workflow for char in "\r\n|")):
            fail(f"lane {lane_id}: yield_to_workflow must be one workflow name")
        if yield_labels is not None and (
                not isinstance(yield_labels, list)
                or not yield_labels
                or not all(isinstance(value, str) and LABEL.fullmatch(value)
                           for value in yield_labels)
                or len(yield_labels) != len(set(yield_labels))
                or not REQUIRED_BASE_LABELS.issubset(yield_labels)):
            fail(
                f"lane {lane_id}: yield_to_labels must be unique and include "
                f"{sorted(REQUIRED_BASE_LABELS)}"
            )
        # Last-slot yield: on a two-supervisor lane, a supervisor whose boot
        # would take the host's last guest slot (running guests or live
        # reservations hold cap - 1; the slot VM slot lending lends the gate
        # reserve to) yields while another repository's priority work is
        # queued. Fails closed: an unreadable queue or count yields. With two
        # slots free the supervisor boots as before.
        second_yield = lane.get("last_slot_yield")
        if second_yield is not None:
            if (not isinstance(second_yield, dict)
                    or not {"repo", "workflow", "labels"} <= set(second_yield)
                    or not set(second_yield) <= {"repo", "workflow", "labels",
                                                 "merge_group_labels",
                                                 "release_labels"}
                    or not isinstance(second_yield["repo"], str)
                    or not REPO.fullmatch(second_yield["repo"])
                    or not isinstance(second_yield["workflow"], str)
                    or not second_yield["workflow"].strip()
                    or any(char in second_yield["workflow"] for char in "\r\n|")
                    or not isinstance(second_yield["labels"], list)
                    or not all(isinstance(v, str) and LABEL.fullmatch(v)
                               for v in second_yield["labels"])
                    or len(second_yield["labels"]) != len(set(second_yield["labels"]))
                    or not REQUIRED_BASE_LABELS.issubset(second_yield["labels"])):
                fail(f"lane {lane_id}: last_slot_yield must be a table of repo "
                     "(OWNER/REPO), workflow and unique labels including "
                     f"{sorted(REQUIRED_BASE_LABELS)}")
            # merge_group_labels: what the lane yields to while its selected
            # class is a merge group. It may only narrow the yield (a subset of
            # labels), keeps the required base labels, and needs a merge-group
            # tier to mean anything.
            mg_labels = second_yield.get("merge_group_labels")
            if mg_labels is not None and (
                    not isinstance(mg_labels, list)
                    or not all(isinstance(v, str) and LABEL.fullmatch(v)
                               for v in mg_labels)
                    or len(mg_labels) != len(set(mg_labels))
                    or not REQUIRED_BASE_LABELS.issubset(mg_labels)
                    or not set(mg_labels) <= set(second_yield["labels"])
                    or not any(str(t.get("label", "")).endswith("-merge-group")
                               for t in lane.get("tier") or []
                               if isinstance(t, dict))):
                fail(f"lane {lane_id}: last_slot_yield merge_group_labels must be "
                     "unique labels, a subset of its labels including "
                     f"{sorted(REQUIRED_BASE_LABELS)}, on a lane with a "
                     "*-merge-group tier")
            # release_labels: the same while its selected class is a release
            # tag. It may name a label that `labels` lacks: m5's list leaves out
            # Pulp merge groups, which a release must still yield to. It may
            # never name the PR-head class, the one thing it exists to leave out.
            release_labels = second_yield.get("release_labels")
            if release_labels is not None and (
                    not isinstance(release_labels, list)
                    or not all(isinstance(v, str) and LABEL.fullmatch(v)
                               for v in release_labels)
                    or len(release_labels) != len(set(release_labels))
                    or not REQUIRED_BASE_LABELS.issubset(release_labels)
                    or any(v.endswith("-pr-head") for v in release_labels)
                    or not any(str(t.get("label", "")).endswith("-release")
                               for t in lane.get("tier") or []
                               if isinstance(t, dict))):
                fail(f"lane {lane_id}: last_slot_yield release_labels must be "
                     f"unique labels including {sorted(REQUIRED_BASE_LABELS)} and "
                     "no *-pr-head label, on a lane with a *-release tier")
            if lane.get("supervisors", 1) != 2 or yield_workflow is not None:
                fail(f"lane {lane_id}: last_slot_yield needs supervisors = 2 and "
                     "no yield_to_workflow")
            if lane.get("warm_vm") is True:
                # A warm hand-off reuses the parked VM's own reservation, which
                # the post-claim release would delete.
                fail(f"lane {lane_id}: last_slot_yield cannot be combined with warm_vm")
        # Bounded yield: how long this lane's own oldest queued job may wait
        # behind priority demand before the lane stops yielding. 0 keeps the
        # unbounded behavior; the key means nothing without a yield target, and
        # the runner implements it for tier and single-label lanes only.
        yield_max_wait = lane.get("yield_max_wait_seconds")
        if yield_max_wait is not None and (
                type(yield_max_wait) is not int
                or yield_max_wait < 0
                or yield_workflow is None
                or assignment_mode == "event-class-v2"):
            fail(
                f"lane {lane_id}: yield_max_wait_seconds must be a "
                "non-negative integer on a lane with yield_to_workflow and "
                "without event-class-v2"
            )
        # Claim delay: seconds this lane waits before claiming queued work so a
        # faster host wins it first. 0/unset = off.
        claim_delay = lane.get("claim_delay_seconds")
        if claim_delay is not None and (
                type(claim_delay) is not int or claim_delay < 0):
            fail(
                f"lane {lane_id}: claim_delay_seconds must be a "
                "non-negative integer"
            )
        # The faster hosts whose free supply a claim delay waits for. Without
        # them the delay never sleeps (claim-delay.lib.sh), so a delay with no
        # peers is a configuration that does nothing and is refused.
        claim_peers = lane.get("claim_delay_peers")
        if claim_peers is not None and (
                not isinstance(claim_peers, list)
                or not claim_peers
                or not all(isinstance(value, str) and SAFE_ID.fullmatch(value)
                           for value in claim_peers)
                or len(claim_peers) != len(set(claim_peers))
                or host["id"] in claim_peers
                or not claim_delay):
            fail(
                f"lane {lane_id}: claim_delay_peers must be a non-empty list "
                "of other fleet host ids beside claim_delay_seconds > 0"
            )
        # Host-speed rank for this lane: 0 is the fastest host. A lane with
        # rank N > 0 defers to every other host whose same-id lane has a lower
        # rank, and only while one of those has a free, healthy slot. Unset
        # keeps today's behaviour (no deferral).
        claim_rank = lane.get("claim_rank")
        if claim_rank is not None and (
                type(claim_rank) is not int or not 0 <= claim_rank <= 9
                or claim_peers is not None):
            fail(
                f"lane {lane_id}: claim_rank must be an integer from 0 through 9 "
                "and is not combined with claim_delay_peers (it derives them)"
            )
        if claim_delay and claim_peers is None and not claim_rank:
            fail(
                f"lane {lane_id}: claim_delay_seconds needs claim_delay_peers "
                "or claim_rank (the faster hosts it waits for)"
            )
        # Per-job ccache write layers, promoted into the shared store only on a
        # green job (providers/tart-macos/ccache-layer.lib.sh). Off unless true.
        ccache_isolation = lane.get("ccache_write_isolation")
        if ccache_isolation is not None and type(ccache_isolation) is not bool:
            fail(f"lane {lane_id}: ccache_write_isolation must be a boolean")
        runtime_measure = lane.get("runtime_measure")
        if runtime_measure is not None and type(runtime_measure) is not bool:
            fail(f"lane {lane_id}: runtime_measure must be a boolean")
        runtime_gh_enrich = lane.get("runtime_gh_enrich")
        if runtime_gh_enrich is not None and type(runtime_gh_enrich) is not bool:
            fail(f"lane {lane_id}: runtime_gh_enrich must be a boolean")
        if runtime_gh_enrich and runtime_measure is not True:
            fail(f"lane {lane_id}: runtime_gh_enrich requires runtime_measure = true")
        runtime_tags = lane.get("runtime_tags")
        if runtime_tags is not None and (
                not isinstance(runtime_tags, str)
                or not runtime_tags.strip()
                or any(char in runtime_tags for char in "\r\n")):
            fail(f"lane {lane_id}: runtime_tags must be a non-empty single line")
        omit_labels = lane.get("assignment_omit_labels", [])
        if (not isinstance(omit_labels, list)
                or not all(isinstance(value, str) and LABEL.fullmatch(value)
                           for value in omit_labels)
                or len(omit_labels) != len(set(omit_labels))):
            fail(f"lane {lane_id}: assignment_omit_labels must contain unique labels")
        jit_github_cli = lane.get("jit_github_cli")
        if jit_github_cli is not None and (
                not isinstance(jit_github_cli, str)
                or not SAFE_ID.fullmatch(jit_github_cli)):
            fail(
                f"lane {lane_id}: jit_github_cli must be a secret-free executable name"
            )
        chrome_app_dir = lane.get("chrome_app_dir")
        if chrome_app_dir is not None:
            if lane["repo"] != "Generous-Corp/forge":
                fail(f"lane {lane_id}: chrome_app_dir is restricted to the Forge lane")
            if not isinstance(chrome_app_dir, str):
                fail(f"lane {lane_id}: chrome_app_dir must be an absolute Google Chrome.app path")
            normalized_chrome = PurePosixPath(posixpath.normpath(chrome_app_dir))
            if (not normalized_chrome.is_absolute()
                    or normalized_chrome.as_posix() != chrome_app_dir
                    or normalized_chrome.name != "Google Chrome.app"
                    or any(char in chrome_app_dir for char in ":\r\n")):
                fail(f"lane {lane_id}: chrome_app_dir must be an absolute Google Chrome.app path")
        cft = [lane.get(k) for k in (
            "chrome_for_testing_dir", "chrome_for_testing_version", "chrome_for_testing_sha256")]
        if any(value is not None for value in cft):
            if lane["repo"] != "Generous-Corp/vellum":
                fail(f"lane {lane_id}: chrome_for_testing_* is restricted to the Vellum lane")
            cft_dir, cft_version, cft_sha = cft
            if (not all(isinstance(value, str) for value in cft)
                    or not posixpath.isabs(cft_dir)
                    or posixpath.normpath(cft_dir) != cft_dir
                    or any(char in cft_dir for char in ":\r\n")
                    or not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", cft_version)
                    or not re.fullmatch(r"[0-9a-f]{64}", cft_sha)):
                fail(
                    f"lane {lane_id}: chrome_for_testing_dir, _version and _sha256 must all be set "
                    "(absolute normalized dir, four-part version, 64 lowercase hex digest)"
                )
        workflows = lane.get("workflows") or []
        tiers = lane.get("tier") or []
        if workflows and (not isinstance(workflows, list)
                          or not all(isinstance(value, str) and value.strip()
                                     and not any(char in value for char in "\r\n|")
                                     for value in workflows)):
            fail(f"lane {lane_id}: workflows must be a nonempty string array")
        if tiers and not isinstance(tiers, list):
            fail(f"lane {lane_id}: tier must be an array of tables")
        if bool(workflows) == bool(tiers):
            fail(f"lane {lane_id}: declare exactly one of workflows or [[lane.tier]]")
        replacements = (
            lane["replaces_launchd_labels"]
            if "replaces_launchd_labels" in lane
            else []
        )
        if (not isinstance(replacements, list)
                or not all(isinstance(value, str)
                           and REPLACED_AGENT.fullmatch(value)
                           for value in replacements)
                or len(replacements) != len(set(replacements))):
            fail(f"lane {lane_id}: replaces_launchd_labels must contain unique owned LaunchAgent labels")
        overlap = replaced.intersection(replacements)
        if overlap:
            fail(f"replacement LaunchAgent labels must be unique across lanes: {sorted(overlap)}")
        generated_overlap = generated_labels.intersection(replacements)
        if generated_overlap:
            fail(f"replacement LaunchAgent labels may not name rendered fleet agents: {sorted(generated_overlap)}")
        replaced.update(replacements)
        for tier in tiers:
            if not isinstance(tier, dict):
                fail(f"lane {lane_id}: each tier must be a table")
            unknown = set(tier) - TIER_KEYS
            if unknown:
                fail(f"lane {lane_id}: unknown tier keys: {sorted(unknown)}")
            label = tier.get("label", "")
            if str(label).lower() == "spectr-release":
                fail(f"lane {lane_id}: spectr-release requires a host-native runner")
            workflow = tier.get("workflow", "")
            if (not isinstance(label, str) or not SAFE_ID.fullmatch(label)
                    or not isinstance(workflow, str) or not workflow.strip()
                    or any(char in workflow for char in "\r\n|")):
                fail(f"lane {lane_id}: invalid workflow tier")
            if label in labels:
                fail(f"lane {lane_id}: tier label must be exclusive, not a base label")
            tier_group_id = tier.get("runner_group_id")
            if tier_group_id is not None and (
                    type(tier_group_id) is not int or tier_group_id < 1):
                fail(
                    f"lane {lane_id}: tier runner_group_id must be a positive integer"
                )
        tier_groups = [tier.get("runner_group_id") for tier in tiers]
        if any(group_id is not None for group_id in tier_groups) and any(
                group_id is None for group_id in tier_groups):
            fail(
                f"lane {lane_id}: every tier must declare runner_group_id when any tier does"
            )
        tier_group_by_label = {}
        for tier in tiers:
            label = tier["label"]
            group_id = tier.get("runner_group_id")
            if (
                label in tier_group_by_label
                and tier_group_by_label[label] != group_id
            ):
                fail(
                    f"lane {lane_id}: workflows sharing tier class label {label} "
                    "must use the same runner_group_id"
                )
            tier_group_by_label[label] = group_id
        if assignment_mode == "event-class-v2":
            validate_v2_tiers(lane_id, lane["repo"], tiers,
                              v2_gate_classes(lane_id, lane.get("v2_gate_classes")))
            if "pulp-gate-fast" not in omit_labels:
                fail(f"lane {lane_id}: event-class-v2 must omit pulp-gate-fast")
            if any(group_id != 1 for group_id in tier_groups):
                fail(
                    f"lane {lane_id}: event-class-v2 requires repository-scoped "
                    "registration for every event class"
                )
        slot_orders = lane.get("assignment_slot_tier_order")
        if slot_orders is not None:
            # A per-slot class PREFERENCE, never a reservation: each order must
            # name every tier class exactly once so the slot still falls back to
            # any class with demand. Slot keys are the supervisor numbers.
            class_labels = list(dict.fromkeys(tier["label"] for tier in tiers))
            if assignment_mode != "event-class-v2" or not isinstance(slot_orders, dict):
                fail(
                    f"lane {lane_id}: assignment_slot_tier_order must be a table "
                    "of slot -> class order on an event-class-v2 lane"
                )
            for slot_key, order in slot_orders.items():
                if (not isinstance(slot_key, str) or not slot_key.isdigit()
                        or not 1 <= int(slot_key) <= supervisors
                        or str(int(slot_key)) != slot_key):
                    fail(
                        f"lane {lane_id}: assignment_slot_tier_order slot "
                        f"{slot_key!r} must be a supervisor number from 1 "
                        f"through {supervisors}"
                    )
                if (not isinstance(order, list)
                        or not all(isinstance(item, str) for item in order)
                        or len(set(order)) != len(order)
                        or sorted(order) != sorted(class_labels)):
                    fail(
                        f"lane {lane_id}: assignment_slot_tier_order slot {slot_key} "
                        "must name every tier class exactly once"
                    )
        release_tiers = [
            (tier["label"], tier["workflow"], tier.get("runner_group_id"))
            for tier in tiers
            if tier["label"].startswith("pulp-release-")
        ]
        if lane_id == "pulp-release":
            expected_release_tiers = [
                ("pulp-release-tagged", "Release CLI", 1),
                ("pulp-release-tagged", "Sign and Release", 1),
                ("pulp-release-pr-gate", "Release-path PR gate", 1),
            ]
            expected_yield_labels = [
                "self-hosted", "macOS", "ARM64", "pulp-build",
                "pulp-build-vm", "pulp-gate-fast", "pulp-build-pr-head",
                "pulp-build-merge-group",
            ]
            if (
                lane["repo"] != "Generous-Corp/pulp"
                or runner_group_id != 1
                or registration_scope != "repository"
                or lane["labels"] != [
                    "self-hosted", "macOS", "ARM64", "pulp-build-vm-release"
                ]
                or release_tiers != expected_release_tiers
                or len(release_tiers) != len(tiers)
                or supervisors != 1
                or idle_timeout != 60
                or yield_workflow != "Build and Test"
                or yield_labels != expected_yield_labels
                or priority is not None
                or assignment_mode is not None
                or replacements != [
                    "com.danielraffel.pulp.tart-runner-macos-release"
                ]
            ):
                fail(
                    "lane pulp-release must preserve the repository-scoped "
                    "group-1 M5 release controller contract"
                )
        elif release_tiers and assignment_mode != "event-class-v2":
            # An event-class-v2 lane's release classes were checked above.
            fail(
                "pulp release workflow tiers are reserved for lane pulp-release "
                "or an event-class-v2 lane"
            )
    validate_linux_lanes(data)
    return data


def _int_in(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def validate_linux_lanes(data: dict) -> None:
    """Validate an isolated [[linux_lane]] and its queue scope.

    Fails closed on any unknown or missing key, and on any value that would
    share a label with another lane, take gate capacity, or leave a job
    unbounded.
    """
    lanes = data.get("linux_lane") or []
    if not isinstance(lanes, list):
        fail("linux_lane must be an array of tables")
    taken_ids = {lane.get("id") for lane in data.get("lane") or []}
    # GitHub matches labels case-insensitively, so exclusivity is case-folded.
    taken_labels = {str(label).lower() for lane in data.get("lane") or []
                    for label in lane.get("labels") or []}
    taken_labels |= {str(tier.get("label")).lower() for lane in data.get("lane") or []
                     for tier in lane.get("tier") or []}
    macos_repos = {lane.get("repo") for lane in data.get("lane") or []}
    seen_labels: set[str] = set()
    for lane in lanes:
        if not isinstance(lane, dict):
            fail("linux_lane entries must be tables")
        lane_id = lane.get("id")
        if not isinstance(lane_id, str) or not SAFE_ID.fullmatch(lane_id):
            fail("linux_lane.id must be a stable lowercase identifier")
        unknown = set(lane) - LINUX_LANE_KEYS
        if unknown:
            fail(f"linux_lane {lane_id}: unknown keys {sorted(unknown)}")
        missing = LINUX_LANE_REQUIRED - set(lane)
        if missing:
            fail(f"linux_lane {lane_id}: missing keys {sorted(missing)}")
        if lane_id in taken_ids:
            fail(f"linux_lane {lane_id}: id is already a lane")
        taken_ids.add(lane_id)
        if type(lane["enabled"]) is not bool:
            fail(f"linux_lane {lane_id}: enabled must be a boolean")
        if not isinstance(lane["repo"], str) or not REPO.fullmatch(lane["repo"]):
            fail(f"linux_lane {lane_id}: repo must be owner/name")
        if lane["repo"] not in LINUX_LANE_REPOS:
            fail(f"linux_lane {lane_id}: repo {lane['repo']} is not in LINUX_LANE_REPOS")
        if lane["repo"] in macos_repos:
            fail(f"linux_lane {lane_id}: repo {lane['repo']} already has a macOS lane")
        if ("workflow" in lane) == ("workflows" in lane):
            fail(f"linux_lane {lane_id}: declare exactly one of workflow or workflows")
        if "workflow" in lane:
            workflow = lane["workflow"]
            if (not isinstance(workflow, str) or not workflow.strip()
                    or any(char in workflow for char in "\r\n,")):
                fail(f"linux_lane {lane_id}: workflow must be one workflow name")
        else:
            workflows = lane["workflows"]
            if (not isinstance(workflows, list) or not workflows
                    or any(not isinstance(name, str) or not name.strip()
                           or "\r" in name or "\n" in name for name in workflows)
                    or len(set(workflows)) != len(workflows)):
                fail(f"linux_lane {lane_id}: workflows must be a nonempty array of distinct workflow names")
        labels = lane["labels"]
        if (not isinstance(labels, list) or len(labels) != 4
                or labels[:3] != LINUX_LANE_BASE_LABELS
                or not isinstance(labels[3], str) or not LABEL.fullmatch(labels[3])):
            fail(f"linux_lane {lane_id}: labels must be exactly "
                 f"{LINUX_LANE_BASE_LABELS} plus one lane label")
        own = labels[3].lower()
        if own.startswith("pulp-") or own in taken_labels or own in seen_labels \
                or own in {"self-hosted", "linux", "arm64", "x64", "macos"}:
            fail(f"linux_lane {lane_id}: label {labels[3]} is not exclusive to this lane")
        seen_labels.add(own)
        if not isinstance(lane["golden"], str) or not LINUX_LANE_GOLDEN.fullmatch(lane["golden"]):
            fail(f"linux_lane {lane_id}: golden must be a local Tart image name, not a registry path")
        if not _int_in(lane["runner_group_id"], 1, 1_000_000):
            fail(f"linux_lane {lane_id}: runner_group_id must be a positive integer")
        if not _int_in(lane["vm_cores"], 1, 2):
            fail(f"linux_lane {lane_id}: vm_cores must be 1 or 2")
        if not _int_in(lane["supervisors"], 1, 2):
            fail(f"linux_lane {lane_id}: supervisors must be 1 or 2")
        if lane["vm_cores"] * lane["supervisors"] > LINUX_LANE_MAX_CORES:
            fail(f"linux_lane {lane_id}: vm_cores x supervisors exceeds {LINUX_LANE_MAX_CORES}")
        # The host's non-gate core budget (`tartci leases status`), declared so
        # an oversized lane is refused here instead of never getting a lease.
        if not _int_in(lane["host_non_gate_cores"], 1, 256):
            fail(f"linux_lane {lane_id}: host_non_gate_cores must be a positive integer")
        if lane["vm_cores"] * lane["supervisors"] > lane["host_non_gate_cores"]:
            fail(f"linux_lane {lane_id}: vm_cores x supervisors exceeds the host's "
                 f"{lane['host_non_gate_cores']} non-gate cores")
        if not _int_in(lane["max_job_seconds"], 600, 14400):
            fail(f"linux_lane {lane_id}: max_job_seconds must be from 600 through 14400")
        if not isinstance(lane["min_runner_version"], str) \
                or not VERSION_XYZ.fullmatch(lane["min_runner_version"]):
            fail(f"linux_lane {lane_id}: min_runner_version must be X.Y.Z")
        if lane["golden_checks"] not in LINUX_LANE_GOLDEN_CHECKS:
            fail(f"linux_lane {lane_id}: golden_checks must be one of {list(LINUX_LANE_GOLDEN_CHECKS)}")
        if not _int_in(lane["queued_alarm_seconds"], 300, 7200):
            fail(f"linux_lane {lane_id}: queued_alarm_seconds must be from 300 through 7200")
        if "runner_idle_timeout_seconds" in lane and not _int_in(
                lane["runner_idle_timeout_seconds"], 60, 900):
            fail(f"linux_lane {lane_id}: runner_idle_timeout_seconds must be from 60 through 900")
        # The key that signs each minted runner's id (jit-attest.lib.sh). It
        # lives in a ~/.config directory; the supervisor checks its owner and mode.
        if "jit_attest_key" in lane:
            key = lane["jit_attest_key"]
            parts = key.split("/") if isinstance(key, str) else []
            if (not isinstance(key, str) or not key.startswith("/") or "/.config/" not in key
                    or ".." in parts or not parts[-1]):
                fail(f"linux_lane {lane_id}: jit_attest_key must be an absolute path "
                     "to a file in a ~/.config directory")


def linux_lane_plist(data: dict, lane: dict, *, slot: int = 1,
                     launch_entrypoint: Path | None = None) -> dict:
    """The LaunchAgent of one supervisor of a [[linux_lane]]."""
    host = data["host"]
    lane_id = lane["id"]
    suffix = "" if slot == 1 else f".slot{slot}"
    identity = lane_id if slot == 1 else f"{lane_id}-slot{slot}"
    label = f"com.danielraffel.tartci.tart-runner-linux-fleet.{host['id']}.{lane_id}{suffix}"
    state = f"{host['home']}/.tartci/state/linux-fleet/{identity}"
    env = {
        "HOME": host["home"],
        # The root-owned Softnet comes first, so tart runs it and not Homebrew's.
        "PATH": (f"{LINUX_LANE_SOFTNET_DIR}:/opt/homebrew/bin:/usr/local/bin:"
                 f"{host['home']}/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"),
        "TART_HOME": host["tart_home"],
        "TARTCI_HOME": f"{host['home']}/.tartci",
        "TARTCI_GH_CLI": "ghapp",
        "SHIPYARD_GH_APP_REPO": lane["repo"],
        "TARTCI_LAUNCHD": "1",
        "TARTCI_LAUNCHD_LABEL": label,
        "TARTCI_LAUNCH_PROVIDER": "linux",
        "TARTCI_RUNNER_REPO": lane["repo"],
        "TARTCI_RUNNER_GROUP_ID": str(lane["runner_group_id"]),
        "TARTCI_RUNNER_LABELS": ",".join(lane["labels"]),
        "TARTCI_RUNNER_QUEUE_MATCH_LABELS": "1",
        "TARTCI_RUNNER_IDLE_TIMEOUT_SECS": str(lane.get("runner_idle_timeout_seconds", 300)),
        "TARTCI_RUNNER_SLOT": str(slot),
        "TARTCI_QUEUE_LANE_ID": f"{host['id']}-{identity}",
        "TARTCI_SHARED_QUEUE_CACHE": f"{host['home']}/.tartci/state/queue-discovery.json",
        "TARTCI_STATE_DIR": state,
        "TARTCI_LINUX_LOGS": f"{host['log_root']}/linux-fleet-jobs/{identity}",
        "TARTCI_LINUX_GOLDEN": lane["golden"],
        "TARTCI_LINUX_VM_CORES": str(lane["vm_cores"]),
        # No guest memory here: the lease derives it from the granted cores
        # (vm-lease.lib.sh), as for every lane (test_macos_gate_slot2).
        "TARTCI_LINUX_BUILD_PARALLEL_LEVEL": str(lane["vm_cores"]),
        # Never gate capacity: the lane takes only the host's non-gate budget.
        "TARTCI_VM_LEASE_PRIORITY": "vm",
        "TARTCI_ADMISSION_CLEAN_MODE": "disabled",
        # The isolated-lane contract (providers/tart-linux/lane-isolation.lib.sh);
        # the supervisor refuses to start unless every value below holds.
        "TARTCI_LINUX_ISOLATED_LANE": "1",
        "TARTCI_LINUX_HOST_CACHE": "0",
        "TARTCI_LINUX_GUEST_NET": "softnet",
        "TARTCI_LINUX_GUEST_HARDEN": "1",
        "TARTCI_LINUX_GOLDEN_CHECKS": lane["golden_checks"],
        "TARTCI_LINUX_MIN_RUNNER_VERSION": lane["min_runner_version"],
        "TARTCI_LINUX_MAX_JOB_SECS": str(lane["max_job_seconds"]),
        "TARTCI_LINUX_MAX_LOG_MB": str(LINUX_LANE_MAX_LOG_MB),
        "TARTCI_LINUX_HOST_KEY_SOURCE": "virtio",
        "TARTCI_SOFTNET_BIN": f"{LINUX_LANE_SOFTNET_DIR}/softnet",
        "TARTCI_SOFTNET_SHA256": LINUX_LANE_SOFTNET_SHA256,
    }
    if "workflows" in lane:
        env["TARTCI_RUNNER_WORKFLOW_NAMES"] = "\n".join(lane["workflows"])
    else:
        env["TARTCI_RUNNER_WORKFLOW_NAME"] = lane["workflow"]
    if "jit_attest_key" in lane:
        env["TARTCI_JIT_ATTEST_KEY"] = lane["jit_attest_key"]
    pinned_python = os.environ.get("TARTCI_RENDER_PYTHON")
    if pinned_python:
        env["TARTCI_PYTHON"] = pinned_python
        env["SHIPYARD_GHAPP_PYTHON_BINARY"] = pinned_python
        env["PATH"] = f"{Path(pinned_python).parent}:{env['PATH']}"
    github_app = data.get("github_app")
    if github_app is not None:
        env.update({
            "SHIPYARD_GITHUB_APP_ID": github_app["id"],
            "SHIPYARD_GITHUB_APP_PRIVATE_KEY_PATH": github_app["private_key_path"],
            "SHIPYARD_GITHUB_APP_CACHE_DIR": github_app["cache_dir"],
        })
    if host.get("runner_breaker") is False:
        env["TARTCI_RUNNER_BREAKER"] = "0"
    if "github_api_timeout_seconds" in host:
        env["TARTCI_GH_TIMEOUT_SECS"] = str(host["github_api_timeout_seconds"])
    launch = str(launch_entrypoint or Path(host["home"]) / ".local/bin/tartci")
    helper = data.get("launch_helper")
    program_arguments = (
        [f"{helper['path']}/Contents/MacOS/tartci-launcher", "--lane",
         env["TARTCI_QUEUE_LANE_ID"]]
        if helper is not None else
        ["/bin/bash", launch, "serve", "linux", "--loop"]
    )
    return {
        "Label": label,
        "ProgramArguments": program_arguments,
        "WorkingDirectory": host["home"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": f"{host['log_root']}/linux-fleet-{identity}.log",
        "StandardErrorPath": f"{host['log_root']}/linux-fleet-{identity}.log",
        "ProcessType": DEFAULT_PROCESS_TYPE,
        "ExitTimeOut": 30,
        "AbandonProcessGroup": False,
        "EnvironmentVariables": env,
    }


def v2_gate_classes(lane_id: str, declared: object) -> tuple[str, ...]:
    """The gate classes an event-class-v2 lane serves; both unless it says so.

    A lane may drop a gate class only by naming the ones it keeps, in the
    canonical order, so an omitted tier is a stated decision and never a
    typo. m1 serves PR-head only: its 3-core guest ran merge_group jobs in
    33-35 min against 15-22 min elsewhere.
    """
    if declared is None:
        return V2_GATE_CLASSES
    if (not isinstance(declared, list) or not declared
            or len(set(declared)) != len(declared)
            or any(item not in V2_GATE_CLASSES for item in declared)
            or list(declared) != [c for c in V2_GATE_CLASSES if c in declared]):
        fail(
            f"lane {lane_id}: v2_gate_classes must be a non-empty subset of "
            f"{list(V2_GATE_CLASSES)} in that order"
        )
    return tuple(declared)


def validate_v2_tiers(lane_id: str, repo: str, tiers: list[dict],
                      gate_classes: tuple[str, ...] = V2_GATE_CLASSES) -> None:
    """The event-class-v2 tier contract: gate classes first, then extras.

    The lane's gate classes (both, unless `v2_gate_classes` names fewer) lead,
    one workflow row each. Any further rows belong to declared extra classes:
    each must be a known class, listed contiguously, with exactly that class's
    workflows in order and never twice.
    """
    labels = [tier["label"] for tier in tiers]
    n = len(gate_classes)
    expected = " then ".join(
        {"pulp-build-merge-group": "merge-group", "pulp-build-pr-head": "PR-head"}[c]
        for c in gate_classes)
    if labels[:n] != list(gate_classes):
        fail(f"lane {lane_id}: event-class-v2 requires {expected} tiers")
    if any(label in V2_GATE_CLASSES for label in labels[n:]):
        fail(f"lane {lane_id}: event-class-v2 requires {expected} tiers")
    extras = list(dict.fromkeys(labels[n:]))
    if not extras:
        return
    if repo != "Generous-Corp/pulp":
        fail(f"lane {lane_id}: extra event classes are Pulp classes")
    grouped = [label for label in extras for _ in range(labels[n:].count(label))]
    if grouped != labels[n:]:
        fail(f"lane {lane_id}: event class {labels[n:]} rows must be contiguous and unique")
    for label in extras:
        expected = V2_EXTRA_CLASS_WORKFLOWS.get(label)
        if expected is None:
            fail(f"lane {lane_id}: unknown event-class-v2 class {label}")
        workflows = tuple(tier["workflow"] for tier in tiers if tier["label"] == label)
        if workflows != expected:
            fail(
                f"lane {lane_id}: event class {label} must declare exactly the "
                f"workflows {list(expected)}"
            )


def rendered_plists(
    data: dict, *, launch_entrypoint: Path | None = None,
    source: fleet_source.FleetSource | None = None,
) -> dict[str, bytes]:
    host_id = data["host"]["id"]
    result: dict[str, bytes] = {}
    for lane in data["lane"]:
        for slot in range(1, lane.get("supervisors", 1) + 1):
            suffix = "" if slot == 1 else f".slot{slot}"
            name = (
                f"com.danielraffel.tartci.tart-runner-macos-fleet."
                f"{host_id}.{lane['id']}{suffix}.plist"
            )
            result[name] = plistlib.dumps(
                lane_plist(
                    data, lane, slot=slot, launch_entrypoint=launch_entrypoint,
                    source=source,
                ),
                sort_keys=False,
            )
    # A Linux lane is rendered (and so installed) only once enabled: the
    # launcher must first know the linux provider (`tartci serve` refuses a
    # provider mismatch, so an older launcher cannot run it as macOS).
    for lane in data.get("linux_lane") or []:
        if not lane["enabled"]:
            continue
        for slot in range(1, lane["supervisors"] + 1):
            suffix = "" if slot == 1 else f".slot{slot}"
            name = (f"com.danielraffel.tartci.tart-runner-linux-fleet."
                    f"{host_id}.{lane['id']}{suffix}.plist")
            result[name] = plistlib.dumps(
                linux_lane_plist(data, lane, slot=slot, launch_entrypoint=launch_entrypoint),
                sort_keys=False,
            )
    return result


# Every LaunchAgent family a profile renders. The receipt compares the
# installed set against the rendered set, so it must list the same families
# rendered_plists emits: a family missing here makes every install of a profile
# that renders it fail at write-receipt, after the drain and the launcher swap
# (m5studio, 2026-12-06, when its [[linux_lane]] was enabled).
MANAGED_PLIST_GLOBS = (
    "com.danielraffel.tartci.tart-runner-macos-fleet.*.plist",
    "com.danielraffel.tartci.tart-runner-linux-fleet.*.plist",
)


def installed_managed_names(agents_dir: Path) -> set[str]:
    """Names of the installed profile-rendered LaunchAgents, every family."""
    return {path.name for pattern in MANAGED_PLIST_GLOBS for path in agents_dir.glob(pattern)}


def installed_managed_plists(agents_dir: Path) -> list[Path]:
    """Installed profile-rendered plists, family by family (macOS lanes first)."""
    return [path for pattern in MANAGED_PLIST_GLOBS for path in sorted(agents_dir.glob(pattern))]


def unmanaged_rendered_names(rendered: Iterable[str]) -> list[str]:
    """Rendered plist names no managed family covers (the receipt would refuse them)."""
    return sorted(name for name in rendered
                  if not any(fnmatch.fnmatchcase(name, pattern) for pattern in MANAGED_PLIST_GLOBS))


def undeclared_lane_removals(installed: dict, target: dict) -> list[str]:
    """Lane ids the installed profile serves that the target profile drops
    without naming them in `host.removed_lanes`.

    A lane that vanishes from a profile is left out of `pool on`, and the
    update that did it rolled back three times on m5 and halted the host for
    6.1 days (fleet-ssh e2f8adb0, 2026-12-06). Dropping a lane on purpose is
    one line: `removed_lanes = ["<id>"]` in the target's [host] table.
    """
    declared = set(target["host"].get("removed_lanes", []))
    return sorted(defined_lane_ids(installed) - defined_lane_ids(target) - declared)


def undeclared_release_label_losses(installed: dict, target: dict,
                                    others: Iterable[dict]) -> list[str]:
    """Release labels this host serves, the target drops and no other host serves.

    A job that asks for a label no runner has waits forever, so the last host
    of a release label keeps it until something else serves it: a lane of
    another host's profile, or the host-native service `<label>-native`
    (docs/spectr-release-runner.md) that a profile declares. Dropping it on
    purpose is one line: `removed_release_labels = ["<label>"]` in the
    target's [host] table.
    """
    profiles = [target, *others]
    kept = set().union(*(served_release_labels(data) for data in profiles))
    services = {label for data in profiles
                for label in data["host"].get("persistent_runner_labels", []) or []}
    declared = {label.lower() for label in target["host"].get("removed_release_labels", [])}
    return sorted(label for repo, label in served_release_labels(installed) - kept
                  if label not in declared
                  and f"actions.runner.{repo.replace('/', '-')}.{label}-native" not in services)


def replacements(data: dict) -> list[str]:
    return [label for lane in data["lane"] for label in lane.get("replaces_launchd_labels", [])]


def is_retirable_label(label: str) -> bool:
    """A label a receipt may record as retired: a managed family or a legacy replacement."""
    return bool(REPLACED_AGENT.fullmatch(label)) or any(
        fnmatch.fnmatchcase(f"{label}.plist", pattern) for pattern in MANAGED_PLIST_GLOBS)


def retired_managed_labels(data: dict, previous_names: Iterable[str] = ()) -> list[str]:
    """Return managed labels intentionally absent from the new rendered profile.

    ``previous_names`` is captured before the installer moves old plists aside.
    Profile-declared replacements remain explicit, while the generation diff
    covers ordinary lane removals. Both sources are filtered to the managed
    plist families and to labels the new profile does not render.
    """
    rendered = set(rendered_plists(data))
    explicit = set(replacements(data))
    generation = {name.removesuffix(".plist") for name in previous_names}
    return sorted(
        label for label in explicit | generation
        if f"{label}.plist" not in rendered
        and (label in explicit and is_retirable_label(label)
             or any(fnmatch.fnmatchcase(f"{label}.plist", pattern)
                    for pattern in MANAGED_PLIST_GLOBS))
    )


def persistent_plist_records(data: dict, agents_dir: Path) -> dict[str, dict]:
    records: dict[str, dict] = {}
    for label in data["host"].get("persistent_runner_labels", []):
        name = f"{label}.plist"
        installed = agents_dir / name
        if installed.is_symlink() or not installed.is_file():
            fail(f"declared persistent runner plist is unavailable: {installed}")
        try:
            value = plistlib.loads(installed.read_bytes())
        except plistlib.InvalidFileException as exc:
            fail(f"declared persistent runner plist is malformed: {installed}: {exc}")
        if value.get("Label") != label:
            fail(f"declared persistent runner plist label does not match: {installed}")
        info = installed.stat()
        mode = stat.S_IMODE(info.st_mode)
        if not stat.S_ISREG(info.st_mode):
            fail(f"declared persistent runner plist is not a regular file: {installed}")
        if info.st_uid != os.getuid():
            fail(f"declared persistent runner plist is not owned by the caller: {installed}")
        if not (mode & stat.S_IRUSR) or mode & (stat.S_IWGRP | stat.S_IWOTH):
            fail(
                f"declared persistent runner plist must be owner-readable and "
                f"not group/world-writable: "
                f"{installed} has {mode:04o}"
            )
        records[name] = {
            "sha256": hashlib.sha256(installed.read_bytes()).hexdigest(),
            "mode": mode,
            "owner_uid": info.st_uid,
        }
    return records


def _sealed_bundle_root(program: Path) -> Path | None:
    """Return the app bundle whose sealed cohort `program` would execute."""
    parents = program.parents
    if len(parents) < 3:
        return None
    bundle = parents[2]
    if parents[0].name != "MacOS" or parents[1].name != "Contents":
        return None
    return bundle if bundle.suffix == ".app" else None


def assert_executed_generation(
    agents_dir: Path,
    names: Iterable[str],
    *,
    launch_entrypoint: Path,
    source_commit: str,
    manifest_sha256: str,
) -> dict[str, dict]:
    """Prove every installed LaunchAgent executes the support generation it records.

    Staging a generation no LaunchAgent can reach is a no-op that still writes a
    receipt, so the evidence is the exec path in the installed plist's
    ProgramArguments rather than any exit code. A signed launcher bundle execs
    its own sealed copy of the cohort, and that copy counts as the generation
    only while it carries the exact installed commit and manifest digest; a
    bundle sealed around an older cohort keeps running the older code no matter
    what a newer generation put on disk.
    """
    launch_entrypoint = launch_entrypoint.resolve()
    records: dict[str, dict] = {}
    for name in sorted(names):
        installed = agents_dir / name
        if installed.is_symlink() or not installed.is_file():
            fail(f"install_ineffective: fleet LaunchAgent is unavailable: {installed}")
        try:
            value = plistlib.loads(installed.read_bytes())
        except (plistlib.InvalidFileException, ValueError) as exc:
            fail(f"install_ineffective: fleet LaunchAgent is malformed: {installed}: {exc}")
        arguments = value.get("ProgramArguments")
        if (not isinstance(arguments, list) or not arguments
                or not all(isinstance(argument, str) for argument in arguments)):
            fail(
                "install_ineffective: fleet LaunchAgent declares no executable "
                f"program: {installed}"
            )
        if any(
            argument == str(launch_entrypoint)
            or (argument.startswith("/") and Path(argument).resolve() == launch_entrypoint)
            for argument in arguments
        ):
            records[name] = {
                "kind": "generation", "executes": str(launch_entrypoint),
            }
            continue
        program = Path(arguments[0])
        bundle = _sealed_bundle_root(program)
        if bundle is None:
            fail(
                f"install_ineffective: launcher execs {program} which is not the "
                f"installed generation {launch_entrypoint} ({name})"
            )
        v2_policy = _launcher_v2_policy(bundle)
        if v2_policy is not None:
            records[name] = _launch_set_execution(
                v2_policy, name, launch_entrypoint, source_commit, manifest_sha256)
            continue
        sealed_launch = bundle / SEALED_SUPPORT / support_manifest.LAUNCH_NAME
        if sealed_launch.is_symlink() or not sealed_launch.is_file():
            fail(
                f"install_ineffective: launcher execs {sealed_launch} which is not "
                f"the installed generation {launch_entrypoint}: the sealed cohort "
                f"has no launch entrypoint ({name})"
            )
        try:
            metadata = json.loads((bundle / SEALED_METADATA).read_text())
        except (OSError, json.JSONDecodeError) as exc:
            fail(
                f"install_ineffective: launcher execs {sealed_launch} which is not "
                f"the installed generation {launch_entrypoint}: sealed cohort "
                f"metadata is unreadable: {exc} ({name})"
            )
        if not isinstance(metadata, dict):
            fail(
                f"install_ineffective: launcher execs {sealed_launch} which is not "
                f"the installed generation {launch_entrypoint}: sealed cohort "
                f"metadata is malformed ({name})"
            )
        sealed_commit = str(metadata.get("source_commit", "")) or "<missing>"
        sealed_manifest = str(metadata.get("support_manifest_sha256", "")) or "<missing>"
        if sealed_commit != source_commit or sealed_manifest != manifest_sha256:
            fail(
                f"install_ineffective: launcher execs {sealed_launch} which is not "
                f"the installed generation {launch_entrypoint}: sealed cohort "
                f"{sealed_commit}/{sealed_manifest} is not installed cohort "
                f"{source_commit}/{manifest_sha256} ({name})"
            )
        records[name] = {
            "kind": "sealed-bundle", "executes": str(sealed_launch),
        }
    if not records:
        fail(
            "install_ineffective: no fleet LaunchAgent executes the installed "
            f"generation {launch_entrypoint}"
        )
    return records


def _launcher_v2_policy(bundle: Path) -> dict | None:
    """A v2 app's policy.json (schema 2), or None for any other bundle."""
    try:
        value = json.loads((bundle / "Contents/Resources/policy.json").read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) and value.get("schema") == 2 else None


def _launch_set_execution(
    policy: dict, name: str, launch_entrypoint: Path, source_commit: str, manifest_sha256: str,
) -> dict:
    """What a v2 lane executes: the pointer's generation, which must be this install's."""
    pointer = launch_set.read_pointer(Path(str(policy.get("pointer", ""))))
    generation = Path((pointer or {}).get("generation") or "")
    if not pointer or generation.resolve() != launch_entrypoint.parent:
        fail(
            f"install_ineffective: launcher v2 points at {generation or '<no pointer>'}, "
            f"not the installed generation {launch_entrypoint.parent} ({name})"
        )
    try:
        value = json.loads((generation / launch_set.SET_NAME).read_text())
    except (OSError, ValueError) as exc:
        fail(f"install_ineffective: launcher v2 launch set is unreadable: {exc} ({name})")
    if (not isinstance(value, dict) or value.get("source_commit") != source_commit
            or value.get("manifest_sha256") != manifest_sha256):
        fail(
            f"install_ineffective: launcher v2 launch set in {generation} is not the "
            f"installed cohort {source_commit}/{manifest_sha256} ({name})"
        )
    return {"kind": "launch-set", "executes": str(generation / launch_set.ENTRYPOINT)}


def launch_helper_record(
    helper: dict, config: Path, data: dict, support_root: Path, source_commit: str,
    layout: str = "v1",
) -> dict:
    """The installed launch helper, verified for its layout.

    v1: the sealed app, bound to the support commit. v2: the stable app, built
    from this support tree's launcher inputs, plus the signed launch set of
    the generation the pointer names, which must be this support root.
    """
    if layout == "v2":
        record = macos_launcher_identity.verify_v2(
            Path(helper["path"]), identifier=helper["identifier"],
            team_id=helper["team_id"], profile=tomllib.loads(config.read_text()),
            support_root=support_root,
        )
        record["launch_set"] = launch_set_record(Path(data["host"]["home"]), support_root)
        return record
    return macos_launcher_identity.verify(
        Path(helper["path"]), identifier=helper["identifier"],
        team_id=helper["team_id"],
        profile_policy_sha256=macos_launcher_identity.profile_policy_digest(config),
        source_commit=source_commit,
        tart_home=data["host"]["tart_home"],
    )


def launch_set_record(home: Path, support_root: Path) -> dict:
    """The pointer and launch set a v2 host runs, checked as the launcher does
    (the signature is the launcher's to check on every lane start)."""
    pointer = home / ".config/tartci/launcher-generation.json"
    value = launch_set.read_pointer(pointer)
    generation = Path((value or {}).get("generation") or "")
    if not value or generation.resolve() != support_root.resolve():
        fail(f"launcher v2 pointer {pointer} does not name the installed generation {support_root}")
    root = (home / ".local/share/tartci-generations").resolve()
    problem = launch_set.verify_contents(support_root.resolve(), root)
    if problem:
        fail(f"launcher v2 launch set does not verify: {problem}")
    set_path = support_root / launch_set.SET_NAME
    set_bytes = set_path.read_bytes()
    return {
        "pointer": str(pointer),
        "generation": str(support_root),
        "sequence": json.loads(set_bytes)["sequence"],
        "set_sha256": hashlib.sha256(set_bytes).hexdigest(),
        "signature_sha256": hashlib.sha256(
            (support_root / launch_set.SIG_NAME).read_bytes()).hexdigest(),
    }


def write_receipt(
    config: Path,
    agents_dir: Path,
    output: Path,
    support_root: Path,
    manifest_path: Path,
    entrypoint: Path,
    entrypoint_source: Path,
    launch_entrypoint: Path,
    source_authority_commit: str,
    launcher_layout: str = "v1",
    retired_labels_path: Path | None = None,
) -> None:
    data = load(config)
    support_root = support_root.resolve()
    launch_entrypoint = launch_entrypoint.resolve()
    previous_render_python = os.environ.get("TARTCI_RENDER_PYTHON")
    if previous_render_python is None:
        for installed in installed_managed_plists(agents_dir):
            try:
                installed_env = plistlib.loads(installed.read_bytes()).get("EnvironmentVariables", {})
            except (OSError, plistlib.InvalidFileException):
                continue
            pinned = installed_env.get("TARTCI_PYTHON")
            if pinned:
                os.environ["TARTCI_RENDER_PYTHON"] = pinned
                break
    try:
        expected = rendered_plists(data, launch_entrypoint=launch_entrypoint)
    finally:
        if previous_render_python is None:
            os.environ.pop("TARTCI_RENDER_PYTHON", None)
        else:
            os.environ["TARTCI_RENDER_PYTHON"] = previous_render_python
    digests: dict[str, str] = {}
    for name, body in expected.items():
        installed = agents_dir / name
        if installed.is_symlink() or not installed.is_file() or installed.read_bytes() != body:
            fail(f"installed plist does not match rendered profile: {installed}")
        digests[name] = hashlib.sha256(body).hexdigest()
    installed_names = installed_managed_names(agents_dir)
    if installed_names != set(expected):
        fail("installed fleet plist set does not exactly match the profile")
    for label in replacements(data):
        if (agents_dir / f"{label}.plist").exists():
            fail(f"declared legacy LaunchAgent is still installable: {label}")
    manifest_path = manifest_path.resolve()
    if manifest_path != support_root / support_manifest.MANIFEST_NAME:
        fail("support manifest must be installed inside the immutable support root")
    support = support_manifest.verify(
        support_root, manifest_path, immutable=True
    )
    if source_authority_commit != support["source_commit"]:
        fail("authenticated source authority does not match the support commit")
    wrapper = support_manifest.staged_wrapper_record(
        entrypoint_source, entrypoint, support_root
    )
    launch = support_manifest.launch_record(launch_entrypoint, support_root)
    interpreter = Path(os.environ.get("TARTCI_RENDER_PYTHON", "/usr/bin/python3"))
    try:
        interpreter_info = interpreter.lstat()
    except FileNotFoundError:
        fail(
            f"fleet launch interpreter unavailable: {interpreter}; "
            "remedy: reinstall the current TartCI generation to refresh its pin"
        )
    if interpreter.is_symlink() or not interpreter.is_file():
        fail("fleet launch interpreter must be a regular non-symlink file")
    interpreter_record = {
        "path": str(interpreter),
        "mode": stat.S_IMODE(interpreter_info.st_mode),
        "sha256": hashlib.sha256(interpreter.read_bytes()).hexdigest(),
        "owner_uid": interpreter_info.st_uid,
    }
    helper = data.get("launch_helper")
    helper_record = None
    if helper is not None:
        helper_record = launch_helper_record(
            helper, config, data, support_root, source_authority_commit, launcher_layout)
    persistent_records = persistent_plist_records(data, agents_dir)
    manifest_sha256 = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    fleet_source_state = fleet_source.resolve(TARTCI_ROOT)
    # The public source is copied into the immutable support generation before
    # this receipt is written. Record that installed root so a later `pool on`
    # validates the same files it will execute. A configured private source is
    # intentionally kept as the external authority and retains its provenance.
    if not fleet_source_state.configured:
        fleet_source_state = fleet_source.resolve(support_root, allow_environment=False)
    assert_executed_generation(
        agents_dir, expected,
        launch_entrypoint=launch_entrypoint,
        source_commit=support["source_commit"],
        manifest_sha256=manifest_sha256,
    )
    previous_names: list[str] = []
    if retired_labels_path is not None:
        value = json.loads(retired_labels_path.read_text())
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            fail("retired LaunchAgent label input must be a JSON list of strings")
        previous_names = value
    receipt = {
        "schema": 4 if persistent_records else 3,
        "profile": data.get("name", config.stem),
        "config_path": str(config.resolve()),
        "config_sha256": hashlib.sha256(config.read_bytes()).hexdigest(),
        "agents_dir": str(agents_dir.resolve()),
        "plists": digests,
        "persistent_plists": persistent_records,
        "retired_launchd_labels": retired_managed_labels(data, previous_names),
        "launch_helper": helper_record,
        "support": {
            "root": str(support_root),
            "manifest_path": str(manifest_path),
            "manifest_sha256": manifest_sha256,
            "repository": support["repository"],
            "source_commit": support["source_commit"],
            "members": support["members"],
            "entrypoint": wrapper,
            "launch_entrypoint": launch,
            "interpreter": interpreter_record,
            # Lets a later interpreter mismatch be attributed to an OS update.
            "os_build": os_build(),
            "source_authority": {
                "kind": "github_app_commit_read",
                "repository": support["repository"],
                "commit": source_authority_commit,
            },
        },
        "fleet_source": {
            "root": str(fleet_source_state.root),
            "configured": fleet_source_state.configured,
            "commit": fleet_source_state.source_commit,
            "repository": fleet_source_state.repository,
            "tree_sha256": fleet_source_state.tree_sha256,
            "published_supply_sha256": fleet_source_state.published_supply_sha256,
            "profiles_dir": str(fleet_source_state.profiles_dir),
            "published_supply": str(fleet_source_state.published_supply),
        },
    }
    output.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")


def verify_receipt(
    path: Path, config: Path, agents_dir: Path, support_root: Path
) -> dict:
    try:
        receipt = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"could not read install receipt {path}: {exc}")
    if not isinstance(receipt, dict):
        fail("install receipt must be an object")
    data = load(config)
    helper = data.get("launch_helper")
    persistent_expected = bool(data["host"].get("persistent_runner_labels"))
    supported_schemas = ({4} if persistent_expected else ({3} if helper is not None else {2, 3}))
    if receipt.get("schema") not in supported_schemas:
        expected = "4" if persistent_expected else ("3" if helper is not None else "2 or 3")
        fail(f"install receipt schema must be {expected} for this profile")
    config = config.resolve()
    agents_dir = agents_dir.resolve()
    support_root = support_root.resolve()
    if (Path(receipt.get("config_path", "")).resolve() != config
            or Path(receipt.get("agents_dir", "")).resolve() != agents_dir):
        fail("install receipt paths do not match the canonical installed paths")
    if not config.is_file() or not agents_dir.is_dir():
        fail("install receipt config_path and agents_dir must exist")
    recorded_source = receipt.get("fleet_source")
    source_keys = {
        "root", "configured", "commit", "repository", "tree_sha256",
        "published_supply_sha256", "profiles_dir", "published_supply",
    }
    if recorded_source is None:
        # Older public receipts predate source provenance. They always verify
        # against the immutable support cohort, never ambient environment.
        active_source = fleet_source.resolve(support_root, allow_environment=False)
    elif not isinstance(recorded_source, dict) or set(recorded_source) != source_keys:
        fail("install receipt fleet source is missing or malformed")
    elif recorded_source.get("configured") is True:
        # Standalone self-update verification does not inherit the environment
        # used by the installer. Reconstruct the selected source from the
        # receipt so it does not falsely compare against public profiles.
        active_source = fleet_source.resolve_recorded(recorded_source, TARTCI_ROOT)
    else:
        # Public installs execute from the immutable support generation. Use
        # that same root while verifying the receipt, including during the
        # install transaction before the staged wrapper becomes active.
        active_source = fleet_source.resolve(support_root, allow_environment=False)
    if isinstance(recorded_source, dict):
        expected_source = {
            "root": str(active_source.root),
            "configured": active_source.configured,
            "commit": active_source.source_commit,
            "repository": active_source.repository,
            "tree_sha256": active_source.tree_sha256,
            "published_supply_sha256": active_source.published_supply_sha256,
            "profiles_dir": str(active_source.profiles_dir),
            "published_supply": str(active_source.published_supply),
        }
        if recorded_source != expected_source:
            fail("installed fleet source does not match its receipt")
    support = receipt.get("support")
    support_keys = {
        "root", "manifest_path", "manifest_sha256", "repository", "source_commit",
        "members", "entrypoint", "launch_entrypoint", "interpreter",
        "source_authority",
    }
    if not isinstance(support, dict) or set(support) not in (
            support_keys, support_keys | {"os_build"}):
        fail("install receipt support cohort is missing or malformed")
    if Path(str(support.get("root", ""))).resolve() != support_root:
        fail("install receipt support root does not match the active TartCI root")
    manifest_path = Path(str(support.get("manifest_path", ""))).resolve()
    if manifest_path != support_root / support_manifest.MANIFEST_NAME:
        fail("install receipt manifest is outside the immutable support root")
    verified_support = support_manifest.verify(
        support_root, manifest_path, immutable=True
    )
    if (
        hashlib.sha256(manifest_path.read_bytes()).hexdigest()
        != support.get("manifest_sha256")
        or verified_support.get("repository") != support.get("repository")
        or verified_support.get("source_commit") != support.get("source_commit")
        or verified_support.get("members") != support.get("members")
    ):
        fail("installed TartCI support cohort does not match its receipt")
    if support.get("source_authority") != {
        "kind": "github_app_commit_read",
        "repository": verified_support["repository"],
        "commit": verified_support["source_commit"],
    }:
        fail("installed TartCI source authority does not match its receipt")
    if helper is None:
        if receipt.get("launch_helper") is not None:
            fail("install receipt unexpectedly records a launch helper")
    else:
        # The receipt names the layout; each layout's checks refuse the other's app.
        layout = "v2" if (receipt.get("launch_helper") or {}).get("layout") == "v2" else "v1"
        helper_record = launch_helper_record(
            helper, config, data, support_root, verified_support["source_commit"], layout)
        if helper_record != receipt.get("launch_helper"):
            fail("installed launch helper does not match its receipt")
    expected_entrypoint = Path(data["host"]["home"]) / ".local/bin/tartci"
    verified_entrypoint = support_manifest.wrapper_record(
        expected_entrypoint, support_root
    )
    if verified_entrypoint != support.get("entrypoint"):
        fail("installed TartCI entrypoint does not match its receipt")
    launch_entrypoint = support_root / support_manifest.LAUNCH_NAME
    if (
        support_manifest.launch_record(launch_entrypoint, support_root)
        != support.get("launch_entrypoint")
    ):
        fail("installed TartCI launch entrypoint does not match its receipt")
    recorded_interpreter = support.get("interpreter")
    interpreter = Path(
        recorded_interpreter["path"]
        if isinstance(recorded_interpreter, dict) and recorded_interpreter.get("path")
        else os.environ.get("TARTCI_RENDER_PYTHON", "/usr/bin/python3")
    )
    try:
        interpreter_info = interpreter.lstat()
    except FileNotFoundError:
        fail(
            f"fleet launch interpreter unavailable: {interpreter}; "
            "remedy: reinstall the current TartCI generation to refresh its pin"
        )
    interpreter_record = {
        "path": str(interpreter),
        "mode": stat.S_IMODE(interpreter_info.st_mode),
        "sha256": hashlib.sha256(interpreter.read_bytes()).hexdigest(),
        "owner_uid": interpreter_info.st_uid,
    }
    if interpreter.is_symlink() or not interpreter.is_file() \
            or interpreter_record != support.get("interpreter"):
        evidence = None if interpreter.is_symlink() else interpreter_changed_by_os(
            path, support.get("interpreter"), interpreter_record)
        if evidence:
            raise InterpreterChangedByOSUpdate(
                f"{INTERPRETER_CHANGED_BY_OS_UPDATE}: the OS-managed {interpreter} changed "
                f"with a macOS update ({evidence}), so the receipt no longer describes it; "
                "remedy: reinstall the same generation to refresh the receipt "
                "(tartci fleet-macos self-update --apply does this at the next idle window)")
        fail("fleet launch interpreter does not match its receipt")
    if hashlib.sha256(config.read_bytes()).hexdigest() != receipt.get("config_sha256"):
        fail("installed fleet profile digest does not match its receipt")
    expected_persistent = persistent_plist_records(data, agents_dir)
    recorded_persistent = receipt.get("persistent_plists", {})
    if recorded_persistent != expected_persistent:
        fail("installed persistent runner plist set does not match the profile receipt")
    # Render with the same rule as write_receipt: pin only when the installed
    # plist cohort carries TARTCI_PYTHON. Unpinned source renders must verify
    # as unpinned rather than being silently rewritten during verification.
    previous_render_python = os.environ.get("TARTCI_RENDER_PYTHON")
    if previous_render_python is None:
        for installed in installed_managed_plists(agents_dir):
            try:
                pinned = plistlib.loads(installed.read_bytes()).get("EnvironmentVariables", {}).get("TARTCI_PYTHON")
            except (OSError, plistlib.InvalidFileException):
                pinned = None
            if pinned:
                os.environ["TARTCI_RENDER_PYTHON"] = pinned
                break
    try:
        expected = rendered_plists(
            data, launch_entrypoint=launch_entrypoint, source=active_source
        )
    finally:
        if previous_render_python is None:
            os.environ.pop("TARTCI_RENDER_PYTHON", None)
        else:
            os.environ["TARTCI_RENDER_PYTHON"] = previous_render_python
    recorded = receipt.get("plists")
    if not isinstance(recorded, dict) or set(recorded) != set(expected):
        fail("install receipt plist set does not match the profile")
    installed_names = installed_managed_names(agents_dir)
    if installed_names != set(expected):
        fail("installed fleet plist set does not exactly match the profile")
    for name, body in expected.items():
        installed = agents_dir / name
        digest = hashlib.sha256(body).hexdigest()
        installed_body = None
        if not installed.is_symlink() and installed.is_file():
            installed_body = installed.read_bytes()
        if installed_body is not None and installed_body != body:
            installed_body = _verified_network_overlay(installed, body, config)
        if recorded.get(name) != digest or installed_body is None:
            fail(f"installed fleet plist failed receipt verification: {installed}")
    assert_executed_generation(
        agents_dir, expected,
        launch_entrypoint=launch_entrypoint,
        source_commit=verified_support["source_commit"],
        manifest_sha256=hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
    )
    recorded_retired = receipt.get("retired_launchd_labels")
    if (not isinstance(recorded_retired, list)
            or not all(isinstance(label, str) for label in recorded_retired)
            or len(set(recorded_retired)) != len(recorded_retired)):
        fail("install receipt retired-label set is malformed")
    rendered_names = set(expected)
    for label in recorded_retired:
        if f"{label}.plist" in rendered_names or not is_retirable_label(label):
            fail("install receipt retired-label set contains a rendered or unmanaged label")
    expected_explicit = {
        label for label in replacements(data)
        if f"{label}.plist" not in rendered_names and is_retirable_label(label)
    }
    if not expected_explicit.issubset(recorded_retired):
        fail("install receipt retired-label set omits a declared replacement")
    for label in recorded_retired:
        if (agents_dir / f"{label}.plist").exists():
            fail(f"declared legacy LaunchAgent became installable again: {label}")
    return receipt


def _loaded_has(output: str, value: str, description: str) -> None:
    if value not in output:
        fail(
            f"loaded LaunchAgent {description} does not match its receipt "
            f"(missing {value!r})"
        )


def _loaded_exit_timeout_matches(output: str, seconds: int) -> bool:
    """Accept launchd's macOS 26 (`seconds`) and macOS 27 (bare) renderings."""
    return re.search(
        rf"^\texit timeout = {seconds}(?: seconds)?$", output, re.MULTILINE
    ) is not None


def _verify_loaded_output(
    name: str, payload: bytes, output: str, agents_dir: Path
) -> str:
        label = name.removesuffix(".plist")
        value = plistlib.loads(payload)
        loaded_path = re.search(r"^\tpath = (.+)$", output, re.MULTILINE)
        if (
            loaded_path is None
            or Path(loaded_path.group(1)).resolve() != (agents_dir / name).resolve()
        ):
            fail(f"loaded LaunchAgent {label} path does not match its receipt")
        _loaded_has(output, f"\tprogram = {value['ProgramArguments'][0]}\n", f"{label} program")
        arguments = "\targuments = {\n" + "".join(
            f"\t\t{argument}\n" for argument in value["ProgramArguments"]
        ) + "\t}\n"
        _loaded_has(output, arguments, f"{label} arguments")
        for key, plist_key in (
            ("working directory", "WorkingDirectory"),
            ("stdout path", "StandardOutPath"),
            ("stderr path", "StandardErrorPath"),
        ):
            _loaded_has(output, f"\t{key} = {value[plist_key]}\n", f"{label} {key}")
        environment = value["EnvironmentVariables"]
        for key, expected_value in environment.items():
            _loaded_has(
                output,
                f"\t\t{key} => {expected_value}\n",
                f"{label} environment {key}",
            )
        environment_start = output.find("\n\tenvironment = {\n")
        environment_end = output.find("\n\t}\n", environment_start + 2)
        if environment_start < 0 or environment_end < 0:
            fail(f"loaded LaunchAgent {label} has no readable environment")
        loaded_environment = output[environment_start:environment_end]
        loaded_keys = set(re.findall(
            r"^\t\t([A-Z][A-Z0-9_]*) =>", loaded_environment, re.MULTILINE
        ))
        unexpected_governed = {
            key for key in loaded_keys - set(environment)
            if key.startswith(("TARTCI_", "SHIPYARD_", "TART_HOME"))
        }
        if unexpected_governed:
            fail(
                f"loaded LaunchAgent {label} retains obsolete governed environment: "
                f"{sorted(unexpected_governed)}"
            )
        properties = next(
            (line for line in output.splitlines() if line.startswith("\tproperties = ")),
            "",
        )
        if "keepalive" not in properties or "runatload" not in properties:
            fail(f"loaded LaunchAgent {label} lost keepalive/runatload properties")
        if not _loaded_exit_timeout_matches(output, 30):
            fail(
                f"loaded LaunchAgent {label} exit timeout does not match its receipt "
                "(expected 30 seconds)"
            )
        return hashlib.sha256(output.encode()).hexdigest()


def _verify_persistent_loaded_output(
    name: str, payload: bytes, output: str, agents_dir: Path
) -> str:
    label = name.removesuffix(".plist")
    value = plistlib.loads(payload)
    if not re.search(r"^\s*state = running\s*$", output, re.MULTILINE):
        fail(f"loaded persistent LaunchAgent {label} is not running")
    if not re.search(r"^\s*pid = [0-9]+\s*$", output, re.MULTILINE):
        fail(f"loaded persistent LaunchAgent {label} has no numeric pid")
    loaded_path = re.search(r"^\tpath = (.+)$", output, re.MULTILINE)
    if (
        loaded_path is None
        or Path(loaded_path.group(1)).resolve() != (agents_dir / name).resolve()
    ):
        fail(f"loaded persistent LaunchAgent {label} path does not match its receipt")
    arguments = value.get("ProgramArguments")
    if (
        not isinstance(arguments, list)
        or not arguments
        or not all(isinstance(argument, str) and argument for argument in arguments)
    ):
        fail(f"persistent LaunchAgent {label} has invalid ProgramArguments")
    _loaded_has(output, f"\tprogram = {arguments[0]}\n", f"{label} program")
    rendered_arguments = "\targuments = {\n" + "".join(
        f"\t\t{argument}\n" for argument in arguments
    ) + "\t}\n"
    _loaded_has(output, rendered_arguments, f"{label} arguments")
    for key, plist_key in (
        ("working directory", "WorkingDirectory"),
        ("stdout path", "StandardOutPath"),
        ("stderr path", "StandardErrorPath"),
    ):
        expected = value.get(plist_key)
        if not isinstance(expected, str) or not expected:
            fail(f"persistent LaunchAgent {label} has invalid {plist_key}")
        _loaded_has(output, f"\t{key} = {expected}\n", f"{label} {key}")
    environment = value.get("EnvironmentVariables", {})
    if not isinstance(environment, dict) or not all(
        isinstance(key, str) and isinstance(item, str)
        for key, item in environment.items()
    ):
        fail(f"persistent LaunchAgent {label} has invalid EnvironmentVariables")
    environment_start = output.find("\n\tenvironment = {\n")
    environment_end = output.find("\n\t}\n", environment_start + 2)
    if environment_start < 0 or environment_end < 0:
        fail(f"loaded persistent LaunchAgent {label} has no readable environment")
    loaded_environment = output[environment_start:environment_end]
    loaded_keys = set(re.findall(
        r"^\t\t([^\s=]+) =>", loaded_environment, re.MULTILINE
    ))
    allowed_launchd_environment = {"OSLogRateLimit", "XPC_SERVICE_NAME"}
    unexpected_loaded = loaded_keys - set(environment) - allowed_launchd_environment
    missing_loaded = set(environment) - loaded_keys
    if unexpected_loaded or missing_loaded:
        fail(
            f"loaded persistent LaunchAgent {label} environment does not match "
            f"its receipt: missing={sorted(missing_loaded)} "
            f"unexpected={sorted(unexpected_loaded)}"
        )
    for key, expected in environment.items():
        _loaded_has(output, f"\t\t{key} => {expected}\n", f"{label} environment {key}")
    properties = next(
        (line for line in output.splitlines() if line.startswith("\tproperties = ")),
        "",
    )
    if value.get("RunAtLoad") is not True or "runatload" not in properties:
        fail(f"loaded persistent LaunchAgent {label} lost runatload")
    keep_alive = value.get("KeepAlive", False)
    if type(keep_alive) is not bool or ("keepalive" in properties) != keep_alive:
        fail(f"loaded persistent LaunchAgent {label} keepalive does not match")
    session_create = value.get("SessionCreate", False)
    if type(session_create) is not bool or (
        "creates session" in properties
    ) != session_create:
        fail(f"loaded persistent LaunchAgent {label} session creation does not match")
    process_type = value.get("ProcessType")
    if process_type != "Interactive" or not re.search(
        r"^\tspawn type = interactive(?: \([0-9]+\))?$", output, re.MULTILINE
    ):
        fail(f"loaded persistent LaunchAgent {label} process type does not match")
    exit_timeout = value.get("ExitTimeOut", 5)
    if type(exit_timeout) is not int or not _loaded_exit_timeout_matches(output, exit_timeout):
        fail(f"loaded persistent LaunchAgent {label} exit timeout does not match")
    return hashlib.sha256(output.encode()).hexdigest()


def verify_loaded_snapshot(
    receipt_path: Path,
    config: Path,
    agents_dir: Path,
    support_root: Path,
    outputs: dict[str, str],
    allow_subset: bool = False,
) -> dict[str, str]:
    receipt = verify_receipt(receipt_path, config, agents_dir, support_root)
    expected = {
        name: (agents_dir / name).read_bytes()
        for name in receipt["plists"]
    }
    expected_labels = {name.removesuffix(".plist") for name in expected}
    if (set(outputs) - expected_labels) or (
        not allow_subset and set(outputs) != expected_labels
    ):
        fail("loaded LaunchAgent snapshot does not match the receipt service set")
    return {
        name: _verify_loaded_output(
            name, payload, outputs[name.removesuffix(".plist")], agents_dir
        )
        for name, payload in expected.items()
        if name.removesuffix(".plist") in outputs
    }


def verify_loaded(
    receipt_path: Path,
    config: Path,
    agents_dir: Path,
    support_root: Path,
) -> dict:
    receipt = verify_receipt(receipt_path, config, agents_dir, support_root)
    outputs: dict[str, str] = {}
    for name in receipt["plists"]:
        label = name.removesuffix(".plist")
        try:
            result = subprocess.run(
                ["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                text=True, capture_output=True, check=False, timeout=5,
            )
        except subprocess.TimeoutExpired as exc:
            fail(f"timed out reading loaded LaunchAgent {label}: {exc}")
        if result.returncode != 0:
            fail(
                f"could not read loaded LaunchAgent {label}: "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )
        outputs[label] = result.stdout
    loaded = verify_loaded_snapshot(
        receipt_path, config, agents_dir, support_root, outputs
    )
    persistent_loaded: dict[str, str] = {}
    for name in receipt.get("persistent_plists", {}):
        label = name.removesuffix(".plist")
        # `pool on` kickstarts a persistent Actions service moments before
        # this check; its listener takes seconds to reach `state = running`.
        # Reading it once raced that start and failed `pool on` (m5,
        # 2026-09-25), which then closed admission. Wait a bounded time for
        # it to run; any other difference still fails on the last read.
        deadline = time.monotonic() + PERSISTENT_START_GRACE_SECONDS
        while True:
            try:
                result = subprocess.run(
                    ["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                    text=True, capture_output=True, check=False, timeout=5,
                )
            except subprocess.TimeoutExpired as exc:
                fail(f"timed out reading loaded persistent LaunchAgent {label}: {exc}")
            if result.returncode != 0:
                fail(
                    f"could not read loaded persistent LaunchAgent {label}: "
                    f"{result.stderr.strip() or result.stdout.strip()}"
                )
            if re.search(r"^\s*state = running\s*$", result.stdout, re.MULTILINE) \
                    or time.monotonic() >= deadline:
                break
            time.sleep(PERSISTENT_START_POLL_SECONDS)
        persistent_loaded[name] = _verify_persistent_loaded_output(
            name, (agents_dir / name).read_bytes(), result.stdout, agents_dir
        )
    return {
        "schema": 1,
        "verified_at_unix": int(time.time()),
        "install_receipt_path": str(receipt_path.resolve()),
        "install_receipt_sha256": hashlib.sha256(receipt_path.read_bytes()).hexdigest(),
        "support_root": str(support_root.resolve()),
        "loaded_services": {**loaded, **persistent_loaded},
    }


def probe_launch_helper(
    receipt_path: Path,
    config: Path,
    agents_dir: Path,
    support_root: Path,
    timeout_seconds: float | None = None,
) -> dict:
    """Prove external-volume access with the receipted launchd identity."""
    receipt = verify_receipt(receipt_path, config, agents_dir, support_root)
    helper = receipt.get("launch_helper")
    if helper is None:
        return {"schema": 1, "required": False, "passed": True}
    return macos_launcher_probe.run(helper, load(config), timeout_seconds)


ANCESTRY_WALK_LIMIT = 64


def pid_is_self_or_descendant(
    writer_pid: int, job_pid: int, parents: dict[int, int]
) -> bool:
    """Is writer_pid the launchd job itself, or a process it forked?

    A lane whose Tart home is on an external volume runs through a signed
    launch_helper, so launchd's job pid is the helper and the heartbeat is
    written by a child of it. A lane on the internal disk writes from the job
    pid directly. Both are correct, so identity is ancestry rather than
    equality -- but it stays scoped to THIS lane's job pid, so a wedged lane
    cannot be verified by a neighbour's writer. The walk is bounded because a
    reparenting cycle would otherwise loop forever.
    """
    if writer_pid == job_pid:
        return True
    seen: set[int] = set()
    current = writer_pid
    for _ in range(ANCESTRY_WALK_LIMIT):
        if current in seen:
            return False
        seen.add(current)
        parent = parents.get(current)
        if parent is None or parent <= 1:
            return False
        if parent == job_pid:
            return True
        current = parent
    return False


def launchd_managed_pids() -> set[int]:
    """Pids launchd is currently running, under any label.

    Reparenting to init is normal for a launchd job, so ppid == 1 is not
    evidence of abandonment. Without this, every managed supervisor outside
    the fleet lanes -- the release lane in particular -- reports as orphaned.
    """
    try:
        listed = subprocess.run(
            ["launchctl", "list"],
            text=True, capture_output=True, check=False, timeout=5,
        )
    except (subprocess.TimeoutExpired, OSError):
        return set()
    if listed.returncode != 0:
        return set()
    managed: set[int] = set()
    for line in listed.stdout.splitlines()[1:]:
        field = line.split("\t", 1)[0].strip()
        if field.isdigit():
            managed.add(int(field))
    return managed


def disk_denial_during_streak(receipt_dir: str, runner: str,
                              blocked_at: dt.datetime) -> str | None:
    """The lane's disk denial reason when its LATEST lease attempt was refused
    for disk at or after blocked_at, else None.

    The runner rewrites <receipt_dir>/<runner>.disk-admission.json on every
    lease attempt (scripts/disk_denial_receipt.py), so a later successful
    acquisition replaces a denial and this reads None again.
    """
    if not receipt_dir or not runner:
        return None
    try:
        receipt = json.loads((Path(receipt_dir) / f"{runner}.disk-admission.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(receipt, dict) or receipt.get("status") != "denied":
        return None
    try:
        observed = dt.datetime.fromisoformat(
            str(receipt.get("observed_at", "")).replace("Z", "+00:00"))
    except ValueError:
        return None
    if observed.tzinfo is None or observed < blocked_at:
        return None
    return str(receipt.get("reason") or "disk_denied")


def disk_denial_details(receipt_dir: str, runner: str,
                        blocked_at: dt.datetime) -> dict[str, str]:
    """Return the latest denied probe identity for pool status attribution."""
    if not receipt_dir or not runner:
        return {}
    try:
        receipt = json.loads((Path(receipt_dir) / f"{runner}.disk-admission.json").read_text())
        if not isinstance(receipt, dict):
            return {}
        observed = dt.datetime.fromisoformat(
            str(receipt.get("observed_at", "")).replace("Z", "+00:00"))
    except (OSError, ValueError, TypeError):
        return {}
    if (receipt.get("status") != "denied"
            or observed.tzinfo is None or observed < blocked_at):
        return {}
    return {
        key: str(receipt[key]) for key in ("probe_path", "volume_path", "volume_name")
        if receipt.get(key)
    }


def host_off_problem(pool_state: str) -> dict | None:
    """`host_off_unexpected` when a failed self-update left this host OFF."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import host_off  # noqa: PLC0415 - sibling module
        value = host_off.status(host_off.state_dir(), host_off.pool_state_file(),
                                pool_state=pool_state)
    except Exception as exc:  # noqa: BLE001 - readiness must not crash on this report
        # Not None: None reads as "not left off", which is the one answer a
        # check that did not run cannot give.
        return {"code": "host_off_unverified",
                "detail": f"could not tell whether a failed self-update left this host "
                          f"off: {type(exc).__name__}: {exc}"}
    if not value.get("unexpected"):
        return None
    return {"code": "host_off_unexpected", "detail": value["detail"],
            "minutes": value["minutes"], "since": value["since"], "loud": value["loud"]}


def idle_sleep_problem(custom_text: str | None = None) -> dict | None:
    """`host_idle_sleep_enabled` when the host is set to sleep on AC.

    A sleeping host mints nothing and answers no peer: m5studio's sleeps
    stalled every host's self-update for 7-9 h on 2026-10-01, because each
    peer probe of it timed out. Readiness reports it as a host condition,
    not a problem (see fleet_readiness).
    """
    try:
        value = power_status.status(custom_text)
    except Exception as exc:  # noqa: BLE001 - readiness must not crash on this report
        return {"code": "power_unverified", "detail": f"{type(exc).__name__}: {exc}"}
    if value.get("state") != "sleeps":
        return None
    return {"code": "host_idle_sleep_enabled",
            "detail": (f"this host sleeps after {value['sleep_minutes']} min idle on AC "
                       "(`pmset -c sleep 0`, or System Settings > Energy > Prevent automatic "
                       "sleeping when the display is off)")}


DISK_WARN_PERCENT = 85
DISK_PROBLEM_PERCENT = 92
# The home volume holds builds, the per-user temp dir and every tool's state:
# at this fill a Shipyard release build on m3 failed with ENOSPC (2026-10-01).
HOME_DISK_PROBLEM_PERCENT = 97


# Raw statfs free space below the floor is pressure whatever macOS says it
# could purge; see disk_available.py.
import disk_available  # noqa: E402
from disk_available import DISK_RAW_FLOOR_BYTES, important_free_bytes  # noqa: E402,F401


# A volume over its percent limit is a readiness problem only while it also has
# less free space than one more VM needs (the lease's own floor plus one VM's
# growth, disk_headroom). A 4 TB store at 94% used still has hundreds of GiB
# free: m5studio's 232 GiB free at 93.8% kept fleet_ready false on 2026-12-14
# and made peers refuse to update as the last server.
import disk_headroom  # noqa: E402
DISK_PERCENT_RULE_MIN_FREE_GIB = disk_headroom.DEFAULT_FLOOR_GB + disk_headroom.DEFAULT_GROWTH_GB


def disk_pressure(config: Path, home: Path | None = None) -> list[dict]:
    """Used % of the VM store volume (host.tart_home) and the home volume.

    m3's VM store (Workshop) went from 70% to 84% used in two days, and in the
    same window its I/O stalled for hours (a directory scan took 70-204 min
    instead of 1-2) under the system's own space-reclaim pressure. A volume
    this full is a readiness fact about the host, not only a lease denial.
    At DISK_PROBLEM_PERCENT the VM store volume is a readiness problem. The
    home volume warns from DISK_WARN_PERCENT, because much of what fills it
    (iCloud, caches) is outside what this fleet can act on, and becomes a
    problem only at HOME_DISK_PROBLEM_PERCENT, where builds start failing
    with ENOSPC.
    """
    rows = []
    seen: set[int] = set()
    try:
        # Only the one key: full validation (load) is readiness's other job.
        tart_home = (tomllib.loads(Path(config).read_text()).get("host") or {}).get("tart_home")
    except Exception:  # noqa: BLE001 - an unreadable profile reports no store row
        tart_home = None
    for role, raw in (("vm_store", tart_home), ("home", str(home or Path.home()))):
        if not isinstance(raw, str) or not raw:
            continue
        path = Path(raw).expanduser()
        try:
            device = path.stat().st_dev
            if device in seen:
                continue
            seen.add(device)
            usage = shutil.disk_usage(path)
        except OSError as exc:
            rows.append({"role": role, "path": str(path), "state": "unknown",
                         "detail": str(exc)})
            continue
        # Purgeable space counts toward "available", never past the volume; the
        # reading is cached and honours TARTCI_DISK_PURGEABLE=0 (disk_available).
        measured = disk_available.measure(path, usage.free, usage.total)
        important = measured["important_free_bytes"]
        available, below_floor = measured["available_bytes"], measured["below_raw_floor"]
        percent = 100.0 * (usage.total - available) / usage.total if usage.total else 0.0
        limit = DISK_PROBLEM_PERCENT if role == "vm_store" else HOME_DISK_PROBLEM_PERCENT
        roomy = available / 1024 ** 3 >= DISK_PERCENT_RULE_MIN_FREE_GIB
        state = ("problem" if below_floor or (percent >= limit and not roomy)
                 else "warn" if percent >= DISK_WARN_PERCENT else "ok")
        rows.append({"role": role, "path": str(path), "state": state,
                     "used_percent": round(percent, 1),
                     "raw_used_percent": round(100.0 * (usage.total - usage.free)
                                               / usage.total, 1) if usage.total else 0.0,
                     "free_gib": round(available / 1024 ** 3, 1),
                     "raw_free_gib": round(usage.free / 1024 ** 3, 1),
                     "important_free_gib": (None if important is None
                                            else round(important / 1024 ** 3, 1)),
                     "below_raw_floor": below_floor})
    return rows


def _vm_reservation_owners(home: str) -> set[int]:
    """Supervisor pids that hold a macOS VM reservation (macos-vm-cap.lib.sh)."""
    owners: set[int] = set()
    directory = Path(home or Path.home()) / ".config/tartci/macos-vm-reservations"
    try:
        names = os.listdir(directory)
    except OSError:
        return owners
    for name in names:
        if not name.startswith("resv."):
            continue
        try:
            first = (directory / name).read_text().split()[0]
        except (OSError, IndexError):
            continue
        if first.isdigit():
            owners.add(int(first))
    return owners


def _state_writers(state_dir: Path) -> list[int]:
    """The supervisor pids recorded in a lane's heartbeat state files."""
    writers: list[int] = []
    for state_path in sorted(state_dir.glob("*.state.json")):
        try:
            writer = int(str(json.loads(state_path.read_text()).get("supervisor_pid")))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            continue
        writers.append(writer)
    return writers


def fleet_readiness(
    receipt_path: Path,
    config: Path,
    agents_dir: Path,
    support_root: Path,
    participating: bool,
    pool_state: str,
    stale_heartbeat_seconds: int = 300,
    blocked_serving_seconds: int = 5400,
    blocked_serving_streak: int = 6,
) -> dict:
    """Report realized receipt-backed capacity separately from pool intent."""
    problems: list[dict[str, str]] = []
    serving_blocked_lanes: list[dict[str, object]] = []
    serving_unmeasurable_lanes: list[str] = []
    try:
        receipt = verify_receipt(receipt_path, config, agents_dir, support_root)
    except (OSError, ValueError) as exc:
        # An unverifiable receipt is a fact about the observer, not the fleet.
        # Reporting 0 here renders identically to "no supervisors are running",
        # which is the one reading that provokes an operator to bounce a pool.
        # None means "not checked from here" and is rendered as unknown.
        return {
            "managed": True,
            "fleet_ready": False,
            "verified_running_supervisors": None,
            "expected_supervisors": None,
            "serving": {
                "blocked": None,
                "blocked_lanes": [],
                "unmeasurable_lanes": [],
                "streak_threshold": blocked_serving_streak,
                "blocked_seconds_threshold": blocked_serving_seconds,
            },
            "problems": [{"code": INTERPRETER_CHANGED_BY_OS_UPDATE
                          if isinstance(exc, InterpreterChangedByOSUpdate)
                          else ("lane_python_unavailable"
                                if "interpreter unavailable" in str(exc)
                                else "receipt_mismatch"),
                          "detail": str(exc)}],
            "config": config_verdicts(config, support_root),
        }

    recorded_source = receipt.get("fleet_source")
    try:
        if isinstance(recorded_source, dict):
            active_source = fleet_source.resolve_recorded(recorded_source, support_root)
        else:
            active_source = fleet_source.resolve(support_root, allow_environment=False)
    except (OSError, ValueError) as exc:
        # The source can disappear or change between receipt verification and
        # this second resolution. Keep readiness fail-closed and observable;
        # do not let a transient source race escape as an operator traceback.
        return {
            "managed": True,
            "fleet_ready": False,
            "verified_running_supervisors": None,
            "expected_supervisors": None,
            "serving": {
                "blocked": None,
                "blocked_lanes": [],
                "unmeasurable_lanes": [],
                "streak_threshold": blocked_serving_streak,
                "blocked_seconds_threshold": blocked_serving_seconds,
            },
            "problems": [{"code": "receipt_mismatch", "detail": str(exc)}],
            "config": config_verdicts(config, support_root),
        }

    labels = sorted(name.removesuffix(".plist") for name in receipt["plists"])
    persistent_labels = sorted(
        name.removesuffix(".plist")
        for name in receipt.get("persistent_plists", {})
    )
    required_labels = labels + persistent_labels
    admission_open = participating and pool_state == "on"
    left_off = host_off_problem(pool_state)
    if left_off is not None:
        problems.append(left_off)
    # Reported beside `problems`, like config drift: a host condition no
    # install can cause or fix. Folded into fleet_ready it failed every
    # self-update's verification on m5 (AC sleep 1) and rolled it back.
    host_conditions = [c for c in (idle_sleep_problem(),) if c is not None]
    disks = disk_pressure(config)
    for disk in disks:
        if disk["state"] == "problem":
            problems.append({
                "code": "disk_pressure", "label": disk["path"],
                "detail": (f"{disk['used_percent']}% used, {disk['free_gib']} GiB available "
                           f"({disk['raw_free_gib']} GiB raw free, "
                           f"{disk['important_free_gib']} GiB available for important usage) "
                           + (f"(raw free under {DISK_RAW_FLOOR_BYTES // 1024 ** 3} GiB)"
                              if disk.get("below_raw_floor") else
                              f"(>= {DISK_PROBLEM_PERCENT}% stalls I/O on this volume and under "
                              f"{DISK_PERCENT_RULE_MIN_FREE_GIB} GiB is free)"
                              if disk["role"] == "vm_store" else
                              f"(>= {HOME_DISK_PROBLEM_PERCENT}% fails builds with ENOSPC and under "
                              f"{DISK_PERCENT_RULE_MIN_FREE_GIB} GiB is free)")),
            })
    if participating != (pool_state == "on"):
        problems.append({
            "code": "admission_state_mismatch",
            "detail": f"state={pool_state} participating={int(participating)}",
        })
    loaded_outputs: dict[str, str] = {}
    persistent_loaded_outputs: dict[str, str] = {}
    for label in required_labels:
        try:
            result = subprocess.run(
                ["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                text=True, capture_output=True, check=False, timeout=5,
            )
        except subprocess.TimeoutExpired:
            problems.append({"code": "launchctl_probe_timeout", "label": label})
            continue
        if result.returncode == 0:
            if label in persistent_labels:
                persistent_loaded_outputs[label] = result.stdout
            else:
                loaded_outputs[label] = result.stdout
            if pool_state == "off":
                problems.append({"code": "unexpected_loaded_service", "label": label})
        elif result.returncode == 113 and "Could not find service" in result.stderr:
            if admission_open:
                problems.append({"code": "unloaded_service", "label": label})
        else:
            problems.append({
                "code": "launchctl_probe_error", "label": label,
                "detail": result.stderr.strip() or f"exit={result.returncode}",
            })

    state_dirs: set[Path] = set()
    fleet_homes: set[str] = set()
    for label in labels:
        plist = plistlib.loads((agents_dir / f"{label}.plist").read_bytes())
        environment = plist.get("EnvironmentVariables") or {}
        raw_state_dir = environment.get("TARTCI_STATE_DIR")
        raw_home = environment.get("HOME")
        if isinstance(raw_home, str) and raw_home:
            fleet_homes.add(raw_home)
        if isinstance(raw_state_dir, str) and raw_state_dir:
            state_dirs.add(Path(raw_state_dir))
        else:
            problems.append({"code": "state_dir_missing", "label": label})
    expected_pids = {
        int(match.group(1))
        for output in loaded_outputs.values()
        if (match := re.search(r"^\s*pid = ([0-9]+)\s*$", output, re.MULTILINE))
    }
    process_starts: dict[int, str] = {}
    process_parents: dict[int, int] = {}
    managed_supervisor_pids: set[int] = set()
    orphan_pids: set[int] = set()
    try:
        process_table = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,lstart=,command="],
            text=True, capture_output=True, check=False, timeout=5,
        )
    except subprocess.TimeoutExpired:
        problems.append({"code": "process_table_probe_timeout"})
    else:
        if process_table.returncode != 0:
            problems.append({"code": "process_table_probe_error"})
        else:
            home = next(iter(fleet_homes), "")
            # A sealed-launcher host runs its supervisors from inside the app
            # (TartCILauncher.app/Contents/Resources/support), not from a
            # generation directory. Matching only generations made this check
            # blind there: m5studio, 2026-10-22, ran an orphaned slot2
            # supervisor beside its replacement for hours, reported only as
            # heartbeat_missing.
            generation_prefixes = (f"{home}/.local/share/tartci-generations/",
                                   f"{home}/.local/libexec/TartCILauncher.app/")
            provider_suffix = "/providers/tart-macos/runner.sh --loop"
            for line in process_table.stdout.splitlines():
                match = re.match(
                    r"^\s*([0-9]+)\s+([0-9]+)\s+(.{24})\s+(.+)$", line
                )
                if match is None:
                    continue
                pid = int(match.group(1))
                ppid = int(match.group(2))
                process_starts[pid] = " ".join(match.group(3).split())
                process_parents[pid] = ppid
                command = match.group(4)
                if (
                    ppid == 1
                    and any(prefix in command for prefix in generation_prefixes)
                    and provider_suffix in command
                ):
                    managed_supervisor_pids.add(pid)
            candidates = managed_supervisor_pids - expected_pids
            if candidates:
                candidates -= launchd_managed_pids()
            # Reported after the lanes, against the lane an orphan still
            # writes for when there is one (see orphan_problem below).
            orphan_pids = set(candidates)
    reservation_owners = _vm_reservation_owners(next(iter(fleet_homes), ""))
    reported_orphans: set[int] = set()

    def orphan_problem(pid: int, label: str) -> dict[str, str]:
        reported_orphans.add(pid)
        holds = "; it holds a VM reservation" if pid in reservation_owners else ""
        lane = f" serving {label}" if label != str(pid) else ""
        return {"code": "orphaned_supervisor", "label": label,
                "detail": f"orphaned supervisor pid {pid} (started {process_starts.get(pid, '?')})"
                          f"{lane}; its launcher exited{holds}. It steps aside between jobs; "
                          f"if it does not, stop it after its job: kill -TERM {pid}"}

    verified_running = 0
    persistent_verified = 0
    if admission_open and loaded_outputs:
        try:
            verify_loaded_snapshot(
                receipt_path, config, agents_dir, support_root, loaded_outputs,
                allow_subset=True,
            )
        except (OSError, ValueError) as exc:
            problems.append({"code": "loaded_receipt_mismatch", "detail": str(exc)})
        else:
            now = dt.datetime.now(dt.timezone.utc)
            for label, output in loaded_outputs.items():
                if not re.search(r"^\s*state = running\s*$", output, re.MULTILINE):
                    problems.append({"code": "supervisor_not_running", "label": label})
                    continue
                pid_match = re.search(r"^\s*pid = ([0-9]+)\s*$", output, re.MULTILINE)
                if pid_match is None:
                    problems.append({"code": "supervisor_pid_missing", "label": label})
                    continue
                pid = int(pid_match.group(1))
                plist = plistlib.loads((agents_dir / f"{label}.plist").read_bytes())
                state_dir = Path(
                    (plist.get("EnvironmentVariables") or {}).get("TARTCI_STATE_DIR", "")
                )
                # A supervisor can own more than one state file: its persistent
                # heartbeat and, while it holds a VM, that VM's state. The
                # freshest one is the supervisor's liveness; the first by name
                # is arbitrary and read a long job's stale VM file as a dead lane.
                matching_state = None
                matching_ts = ""
                for state_path in sorted(state_dir.glob("*.state.json")):
                    try:
                        candidate = json.loads(state_path.read_text())
                    except (OSError, json.JSONDecodeError):
                        continue
                    try:
                        writer_pid = int(str(candidate.get("supervisor_pid")))
                    except (TypeError, ValueError):
                        continue
                    if (
                        pid_is_self_or_descendant(writer_pid, pid, process_parents)
                        and " ".join(str(candidate.get(
                            "supervisor_pid_started_at", ""
                        )).split()) == process_starts.get(writer_pid, "")
                    ):
                        candidate_ts = str(candidate.get("ts", ""))
                        if matching_state is None or candidate_ts > matching_ts:
                            matching_state, matching_ts = candidate, candidate_ts
                if matching_state is None:
                    # Name the process that is writing this lane's heartbeat
                    # instead, when it is not this lane's supervisor.
                    writers = _state_writers(state_dir)
                    orphan_writer = next((w for w in writers if w in orphan_pids), None)
                    if orphan_writer is not None:
                        problems.append(orphan_problem(orphan_writer, label))
                    elif state_dir.is_dir() and any(state_dir.glob("*.handoff")):
                        writer = writers[0] if writers else None
                        problems.append({"code": "supervisor_handoff_pending", "label": label,
                                         "detail": f"supervisor pid {writer} still serves "
                                                   "this lane; its replacement takes over "
                                                   "when it exits after its current job. If "
                                                   "that job is stuck: kill -TERM "
                                                   f"{writer} (tears down its VM)"})
                    else:
                        problems.append({"code": "heartbeat_missing", "label": label})
                    continue
                try:
                    heartbeat_at = dt.datetime.fromisoformat(
                        str(matching_state["ts"]).replace("Z", "+00:00")
                    )
                except (KeyError, TypeError, ValueError):
                    problems.append({"code": "heartbeat_invalid", "label": label})
                    continue
                age = (now - heartbeat_at).total_seconds()
                if age < -30:
                    problems.append({
                        "code": "heartbeat_from_future", "label": label,
                        "detail": f"skew_seconds={int(-age)}",
                    })
                    continue
                age = max(0.0, age)
                if age > stale_heartbeat_seconds:
                    problems.append({
                        "code": "heartbeat_stale", "label": label,
                        "detail": f"age_seconds={int(age)}",
                    })
                    continue
                # A fresh heartbeat proves the supervisor is alive, not that it
                # is serving. One that keeps taking a slot against real queued
                # demand and then failing before assignment heartbeats normally
                # forever, so age alone cannot see it. Absent field = a
                # generation that predates it; treat that as "not measurable"
                # rather than "not blocked".
                #
                # This does NOT decrement verified_running and does NOT become a
                # `problems` entry, so it cannot clear `fleet_ready`. The two
                # answer different questions: `fleet_ready` is host-local and
                # host-fixable, while the dominant cause of a blocked lane is
                # upstream and hits every lane on every host at once. Gating the
                # fleet on an upstream condition it cannot fix converts a
                # serving outage into a control-plane outage, and destroys the
                # warm supervisors that are the recovery path. It is reported
                # instead as its own named state, which is loud on its own.
                streak_raw = matching_state.get("serving_blocked_streak")
                if streak_raw is None:
                    serving_unmeasurable_lanes.append(label)
                blocked_since = str(matching_state.get("serving_blocked_since", "") or "")
                if blocked_since:
                    try:
                        blocked_at = dt.datetime.fromisoformat(
                            blocked_since.replace("Z", "+00:00")
                        )
                    except (TypeError, ValueError):
                        problems.append({
                            "code": "serving_blocked_invalid", "label": label,
                            "detail": blocked_since,
                        })
                        continue
                    streak: int | None
                    if streak_raw is None:
                        streak = None
                    else:
                        try:
                            streak = int(streak_raw)
                        except (TypeError, ValueError):
                            problems.append({
                                "code": "serving_blocked_streak_invalid",
                                "label": label, "detail": str(streak_raw),
                            })
                            continue
                    blocked_for = (now - blocked_at).total_seconds()
                    # A disk-capacity denial is host-local and deterministic,
                    # not an upstream blip, so it needs no transience gate:
                    # while the lane's latest lease attempt was refused for
                    # disk inside the current blocked streak, the lane is
                    # blocked now. Without this, a full disk read as
                    # "serving: ok" for the first 90 minutes of an outage.
                    blocked_cause = str(matching_state.get("serving_blocked_cause", "") or "")
                    # DHCP breaker open is a host-local hard stop: report the
                    # lane NOT SERVING immediately, without waiting for the
                    # generic transient streak threshold.
                    if blocked_cause == "dhcp_breaker":
                        serving_blocked_lanes.append({
                            "label": label,
                            "blocked_seconds": int(blocked_for),
                            "streak": streak,
                            "last_phase": str(matching_state.get("serving_blocked_last_phase", "") or ""),
                            "cause": "dhcp_breaker",
                            "reason": "DHCP breaker open",
                        })
                        verified_running += 1
                        continue
                    disk_reason = disk_denial_during_streak(
                        (plist.get("EnvironmentVariables") or {}).get(
                            "TARTCI_DISK_DENIAL_RECEIPT_DIR", ""),
                        str(matching_state.get("runner", "") or ""),
                        blocked_at,
                    )
                    disk_details = disk_denial_details(
                        (plist.get("EnvironmentVariables") or {}).get(
                            "TARTCI_DISK_DENIAL_RECEIPT_DIR", ""),
                        str(matching_state.get("runner", "") or ""),
                        blocked_at,
                    )
                    # A lane the DHCP breaker holds back while the host's VM
                    # admission refuses its verification probe for disk has
                    # no lease attempt of its own to read: the supervisor
                    # names the cause itself (runner.sh, VM_DHCP_BLOCKED_BY).
                    if disk_reason is None and blocked_cause == "disk":
                        disk_reason = "disk_capacity_insufficient"
                    if disk_reason is not None:
                        serving_blocked_lanes.append({
                            "label": label,
                            "blocked_seconds": int(blocked_for),
                            "streak": streak,
                            "last_phase": str(
                                matching_state.get("serving_blocked_last_phase", "") or ""
                            ),
                            "cause": "disk",
                            "reason": disk_reason,
                            **disk_details,
                        })
                        verified_running += 1
                        continue
                    # Two gates doing two jobs. The streak is the SHAPE gate: it
                    # counts consecutive work entries that served nothing, so a
                    # lane whose failures are interleaved with served jobs never
                    # reaches it however many errors it logs. The duration is the
                    # TRANSIENCE gate, so an upstream blip cannot raise a
                    # fleet-wide alarm. A pre-streak generation has only the
                    # duration gate, which is the behaviour it already had.
                    admission_block = blocked_cause == "admission failing" and (
                        (streak is not None and streak >= blocked_serving_streak)
                        or blocked_for > blocked_serving_seconds
                    )
                    generic_block = blocked_for > blocked_serving_seconds and (
                        streak is None or streak >= blocked_serving_streak
                    )
                    if admission_block or generic_block:
                        serving_blocked_lanes.append({
                            "label": label,
                            "blocked_seconds": int(blocked_for),
                            "streak": streak,
                            "last_phase": str(
                                matching_state.get("serving_blocked_last_phase", "") or ""
                            ),
                            "cause": blocked_cause or "unserved",
                            "reason": ("admission failing" if blocked_cause == "admission failing" else ""),
                        })
                verified_running += 1

    for orphan_pid in sorted(orphan_pids - reported_orphans):
        problems.append(orphan_problem(orphan_pid, str(orphan_pid)))

    if admission_open and len(persistent_loaded_outputs) == len(persistent_labels):
        for label, output in persistent_loaded_outputs.items():
            name = f"{label}.plist"
            try:
                _verify_persistent_loaded_output(
                    name, (agents_dir / name).read_bytes(), output, agents_dir
                )
            except (OSError, ValueError) as exc:
                problems.append({
                    "code": "persistent_loaded_receipt_mismatch",
                    "label": label,
                    "detail": str(exc),
                })
            else:
                persistent_verified += 1

    try:
        domain = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}"],
            text=True, capture_output=True, check=False, timeout=5,
        )
    except subprocess.TimeoutExpired:
        problems.append({"code": "launchctl_domain_probe_timeout"})
    else:
        if domain.returncode != 0:
            problems.append({"code": "launchctl_domain_probe_error"})
        else:
            prefix = "com.danielraffel.tartci.tart-runner-macos-fleet."
            loaded_managed = {
                match.group(1)
                for line in domain.stdout.splitlines()
                if (match := re.search(
                    rf"({re.escape(prefix)}[A-Za-z0-9_.-]+)\s*$", line
                ))
                and re.match(r"^\s*[0-9-]+\s+[0-9-]+\s+", line)
            }
            for unexpected in sorted(loaded_managed - set(labels)):
                problems.append({
                    "code": "unexpected_managed_service", "label": unexpected,
                })

    for retired in receipt.get("retired_launchd_labels", []):
        try:
            result = subprocess.run(
                ["launchctl", "print", f"gui/{os.getuid()}/{retired}"],
                text=True, capture_output=True, check=False, timeout=5,
            )
        except subprocess.TimeoutExpired:
            problems.append({"code": "launchctl_probe_timeout", "label": retired})
            continue
        if result.returncode == 0:
            problems.append({"code": "retired_service_loaded", "label": retired})
        elif not (result.returncode == 113 and "Could not find service" in result.stderr):
            problems.append({"code": "launchctl_probe_error", "label": retired})

    return {
        "managed": True,
        "fleet_ready": (
            admission_open
            and verified_running == len(labels)
            and persistent_verified == len(persistent_labels)
            and not problems
            and not any(lane.get("cause") in {"dhcp_breaker", "admission failing"}
                        for lane in serving_blocked_lanes)
        ),
        "verified_running_supervisors": verified_running,
        "expected_supervisors": len(labels),
        "serving": {
            "blocked": bool(serving_blocked_lanes),
            "blocked_lanes": serving_blocked_lanes,
            "unmeasurable_lanes": sorted(serving_unmeasurable_lanes),
            "streak_threshold": blocked_serving_streak,
            "blocked_seconds_threshold": blocked_serving_seconds,
        },
        "problems": problems,
        "host_conditions": host_conditions,
        "disk": disks,
        # Reported beside `problems`, not in it: fleet_ready gates callers,
        # and refusing on configuration drift would turn it into an outage.
        "config": config_verdicts(config, support_root, source=active_source),
    }


def atomic_write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, staged_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    staged = Path(staged_name)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(json.dumps(value, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        staged.chmod(0o644)
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


# A ranked lane's default delay: one step per rank, capped at the supervisor's
# own ceiling (claim-delay.lib.sh CLAIM_DELAY_MAX_SECONDS), so the slowest host
# waits longest for a faster host to notice the job.
CLAIM_RANK_STEP_SECONDS = 30
CLAIM_RANK_MAX_DELAY = 90


def claim_rank_peers(host_id: str, lane_id: str, rank: int,
                     profiles_dir: Path | None = None) -> list[str]:
    """Other hosts whose `lane_id` lane is ranked faster than `rank`, fastest first.

    Read from the checked-in profiles at render time, like fallback_peer_target.
    A host whose lane carries no claim_rank is unranked and never a faster
    peer, so ranking one host alone changes nothing until its peers are ranked.
    """
    ranked: list[tuple[int, str]] = []
    for path in sorted((profiles_dir or DEFAULT_PROFILES_DIR).glob("*-macos-fleet.toml")):
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        other = (data.get("host") or {}).get("id")
        if not isinstance(other, str) or other == host_id:
            continue
        for lane in data.get("lane") or []:
            peer_rank = lane.get("claim_rank") if isinstance(lane, dict) else None
            if (lane.get("id") == lane_id and type(peer_rank) is int
                    and peer_rank < rank):
                ranked.append((peer_rank, other))
                break
    return [other for _rank, other in sorted(ranked)]


def fallback_peer_target(host_id: str, profiles_dir: Path | None = None) -> str:
    """The SSH target a fallback lane reaches a preferred host by.

    The same rule self-update uses for its peers: the host's published
    host.ssh from its checked-in profile, else the tartci-<host_id> alias
    convention. Resolved at render time, so the LaunchAgent carries the exact
    target and the supervisor never re-reads profiles.
    """
    for path in sorted((profiles_dir or DEFAULT_PROFILES_DIR).glob("*-macos-fleet.toml")):
        try:
            host = tomllib.loads(path.read_text(encoding="utf-8")).get("host") or {}
        except (OSError, tomllib.TOMLDecodeError):
            continue
        if host.get("id") == host_id and isinstance(host.get("ssh"), str):
            return host["ssh"]
    return f"tartci-{host_id}"


def host_overflow(host: dict) -> bool:
    """`host.overflow = true`: this host serves only work that has already waited."""
    return host.get("overflow") is True


def effective_min_queued_age(host: dict, lane: dict) -> int:
    """The lane's own minimum queued age, raised to the host's overflow age.

    An overflow host (a travelling laptop, a remote machine) takes only jobs
    that have already waited `overflow_min_queued_age_seconds` (default 1200),
    so it never competes with healthy hosts for fresh work. A lane that asks
    for longer keeps its own. Without `overflow` the lane's value is unchanged.
    """
    age = int(lane.get("min_queued_age_seconds", 0) or 0)
    if not host_overflow(host):
        return age
    floor = host.get("overflow_min_queued_age_seconds", DEFAULT_OVERFLOW_MIN_QUEUED_AGE_SECONDS)
    return max(age, int(floor))


def lane_plist(
    data: dict,
    lane: dict,
    *,
    slot: int = 1,
    launch_entrypoint: Path | None = None,
    source: fleet_source.FleetSource | None = None,
) -> dict:
    host = data["host"]
    lane_id = lane["id"]
    suffix = "" if slot == 1 else f".slot{slot}"
    identity = lane_id if slot == 1 else f"{lane_id}-slot{slot}"
    label = (
        f"com.danielraffel.tartci.tart-runner-macos-fleet."
        f"{host['id']}.{lane_id}{suffix}"
    )
    state = f"{host['home']}/.tartci/state/macos-fleet/{identity}"
    env = {
        "HOME": host["home"],
        "PATH": f"/opt/homebrew/bin:/usr/local/bin:{host['home']}/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "TART_HOME": host["tart_home"],
        "TARTCI_HOME": f"{host['home']}/.tartci",
        "TARTCI_GH_CLI": "ghapp",
        # launchd starts from the host home rather than a repository checkout.
        # Bind the App wrapper to the same exact repository as this lane so
        # every API call, including generate-jitconfig, has unambiguous
        # authority without relying on cwd discovery.
        "SHIPYARD_GH_APP_REPO": lane["repo"],
        "TARTCI_LAUNCHD_LABEL": label,
        "TARTCI_RUNNER_REPO": lane["repo"],
        "TARTCI_RUNNER_GROUP_ID": str(lane["runner_group_id"]),
        "TARTCI_RUNNER_LABELS": ",".join(lane["labels"]),
        "TARTCI_MACOS_GOLDEN": lane["golden"],
        "TARTCI_CI_CACHE": lane.get("cache_root", host["cache_root"]),
        "TARTCI_STATE_DIR": state,
        "TARTCI_DISK_DENIAL_RECEIPT_DIR": f"{host['home']}/.tartci/state/disk-admission",
        "TARTCI_RECEIPT_HOST_ID": host["id"],
        "TARTCI_EVENT_LOG": f"{state}/events.jsonl",
        "TARTCI_MACOS_LOGS": f"{host['log_root']}/macos-fleet-jobs/{identity}",
        "TARTCI_QUEUE_LANE_ID": f"{host['id']}-{identity}",
        "TARTCI_SHARED_QUEUE_CACHE": f"{host['home']}/.tartci/state/queue-discovery.json",
        "TARTCI_RUNNER_NAME_PREFIX": f"{host['id']}-{identity}",
        "TARTCI_RUNNER_SLOT": str(slot),
        "TARTCI_ADMISSION_CLEAN_MODE": "required",
        # Marks a LaunchAgent run: the interpreter picker refuses to search
        # PATH under it (providers/common/toml-python.lib.sh).
        "TARTCI_LAUNCHD": "1",
        "TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS": str(effective_min_queued_age(host, lane)),
    }
    if host_overflow(host):
        # Visible in the plist and the lane's environment; the age above is
        # what makes the lane overflow-only.
        env["TARTCI_HOST_OVERFLOW"] = "1"
        # `tartci host mode home` goes back to the lane's own age.
        env["TARTCI_RUNNER_LANE_MIN_QUEUED_AGE_SECONDS"] = str(lane.get("min_queued_age_seconds", 0))
    if "overflow_min_queued_age_seconds" in host:
        # The age `tartci host mode away` applies (runner default 1200).
        env["TARTCI_HOST_OVERFLOW_MIN_QUEUED_AGE_SECONDS"] = str(host["overflow_min_queued_age_seconds"])
    if host.get("lead_relay_command"):
        # The variable lead_relay.command() reads first.
        env["TARTCI_LEAD_RELAY_COMMAND"] = host["lead_relay_command"]
    if lane.get("runtime_measure"):
        env["TARTCI_RUNTIME_MEASURE"] = "1"
        env["TARTCI_RUNTIME_STORE"] = f"{host['home']}/.tartci/runtime"
        env["TARTCI_RUNTIME_TAGS"] = lane.get("runtime_tags") or host["id"]
        if lane.get("runtime_gh_enrich"):
            env["TARTCI_RUNTIME_GH_ENRICH"] = "1"
    configured_source = os.environ.get("TARTCI_FLEET_SOURCE_ROOT", "").strip()
    if source is None and configured_source:
        source = fleet_source.resolve(TARTCI_ROOT)
    if source is not None and source.configured:
        env.update({
            "TARTCI_FLEET_SOURCE_ROOT": str(source.root),
            "TARTCI_FLEET_SOURCE_COMMIT": source.source_commit or "",
            "TARTCI_FLEET_SOURCE_REPOSITORY": source.repository or "",
            "TARTCI_ADVERTISED_LABELS": str(source.published_supply),
            "TARTCI_JOB_CLAIM_SUPPLY": str(source.published_supply),
        })
    # The installer resolves and probes one interpreter before rendering. Keep
    # that exact path in every LaunchAgent so TartCILauncher and ghapp cannot
    # follow a later PATH relink.
    pinned_python = os.environ.get("TARTCI_RENDER_PYTHON")
    if pinned_python:
        env["TARTCI_PYTHON"] = pinned_python
        env["SHIPYARD_GHAPP_PYTHON_BINARY"] = pinned_python
        env["PATH"] = f"{Path(pinned_python).parent}:{env['PATH']}"
    cleanup = data.get("worktree_cleanup")
    if cleanup is not None and cleanup["apply"] and lane["repo"] == cleanup["repo"] and lane["id"] == "pulp-gate":
        env.update({
            "TARTCI_WORKTREE_CLEANUP_PROVIDER": cleanup["provider"],
            "TARTCI_WORKTREE_CLEANUP_REPO": cleanup["repo"],
            "TARTCI_WORKTREE_CLEANUP_PRIMARY": cleanup["primary"],
            "TARTCI_WORKTREE_CLEANUP_PREFIX": cleanup["prefix"],
            "TARTCI_WORKTREE_CLEANUP_MAIN_REF": cleanup["main_ref"],
            "TARTCI_WORKTREE_CLEANUP_APPLY": "1" if cleanup["apply"] else "0",
            "TARTCI_WORKTREE_CLEANUP_MAX_TREES": str(cleanup["max_trees"]),
            "TARTCI_WORKTREE_CLEANUP_MAX_GIB": str(cleanup["max_gib"]),
            "TARTCI_WORKTREE_CLEANUP_TIMEOUT_SECS": str(cleanup["timeout_seconds"]),
            "TARTCI_WORKTREE_CLEANUP_COOLDOWN_SECS": str(cleanup["cooldown_seconds"]),
            "TARTCI_WORKTREE_CLEANUP_TART_HOME": host["tart_home"],
        })
    github_app = data.get("github_app")
    if github_app is not None:
        # References only: key/token contents remain in private host-local files.
        env.update({
            "SHIPYARD_GITHUB_APP_ID": github_app["id"],
            "SHIPYARD_GITHUB_APP_PRIVATE_KEY_PATH": github_app["private_key_path"],
            "SHIPYARD_GITHUB_APP_CACHE_DIR": github_app["cache_dir"],
        })
    scan_app = data.get("github_scan_app")
    # The reader App is installed on Generous-Corp repositories only; a lane on
    # any other owner keeps scanning on GH_CLI instead of failing closed.
    if scan_app is not None and str(lane.get("repo", "")).startswith(SCAN_APP_REPO_PREFIX):
        # Read-only App for queue scans; the lane resolves the wrapper itself
        # (providers/tart-macos/runner.sh). References only, never key bytes.
        env.update({
            "TARTCI_SCAN_APP_ID": scan_app["id"],
            "TARTCI_SCAN_APP_PRIVATE_KEY_PATH": scan_app["private_key_path"],
            "TARTCI_SCAN_APP_CACHE_DIR": scan_app["cache_dir"],
        })
    if host.get("vm_dhcp_breaker") is False:
        env["TARTCI_VM_DHCP_BREAKER"] = "0"
    if host.get("runner_breaker") is False:
        env["TARTCI_RUNNER_BREAKER"] = "0"
    if "github_api_timeout_seconds" in host:
        env["TARTCI_GH_TIMEOUT_SECS"] = str(host["github_api_timeout_seconds"])
    if "home_volume_floor_mode" in host:
        env["TARTCI_HOME_VOLUME_FLOOR_MODE"] = host["home_volume_floor_mode"]
    if "current_job_attempt_timeout_seconds" in host:
        env["TARTCI_CAPTURE_CURRENT_JOB_ATTEMPT_TIMEOUT_SECS"] = str(
            host["current_job_attempt_timeout_seconds"]
        )
    if "current_job_lifecycle_budget_seconds" in host:
        env["TARTCI_CAPTURE_CURRENT_JOB_LIFECYCLE_BUDGET_SECS"] = str(
            host["current_job_lifecycle_budget_seconds"]
        )
    # An omitted priority delegates to the provider's exact-label policy.
    # Checked-in non-V2 lanes declare their fixed class; Pulp V2 must derive it.
    if "priority" in lane:
        env["TARTCI_VM_LEASE_PRIORITY"] = lane["priority"]
    if lane.get("short_jobs"):
        # queue_scan.py counts these jobs in its detail file and slot_priority.py
        # ranks a lane that saw one queued; shadow unless the lane says otherwise.
        env["TARTCI_SHORT_JOBS"] = "\n".join(
            f"{row.get('workflow', '')}|{row['job']}" for row in lane["short_jobs"]
        )
        env["TARTCI_SHORT_JOB_FIRST"] = lane.get("short_job_first", "shadow")
    if lane.get("pr_class_yield_to_merge_group") is True and not host_overflow(host):
        # Not on an overflow host: a hold would idle the whole grace period,
        # since a just-queued merge-group job cannot count under its minimum age.
        # providers/tart-macos/pr-class-yield.lib.sh: before a PR-class VM starts,
        # one fresh read for queued merge-group runs; yield and hold if any.
        env["TARTCI_PR_CLASS_YIELD"] = "1"
        env["TARTCI_PR_CLASS_YIELD_GRACE_SECS"] = str(lane.get("merge_group_grace_secs", 120))
    if "queue_merge_group_quota" in lane:
        # queue_scan.py reads the oldest N merge_group runs' jobs on every
        # refresh; absent, the lane keeps the plain newest-then-rotation order.
        env["TARTCI_QUEUE_MERGE_GROUP_QUOTA"] = str(lane["queue_merge_group_quota"])
    if lane.get("refresh_after_every_serve") and not host_overflow(host):
        # Not on an overflow host: a just-queued job cannot count under its
        # minimum age, so a post-serve refresh there is pure cost.
        # runner.sh refresh_after_serve: after any served job, not only a
        # merge-group one, the next selection rescans uncached once.
        env["TARTCI_REFRESH_AFTER_EVERY_SERVE"] = "1"
    if lane.get("refresh_after_every_serve") or lane.get("pr_class_yield_to_merge_group") is True:
        # The lane's repository's forced discoveries an hour (post-serve refreshes,
        # and the uncached scan each yield asks for), fleet-wide; queue_scan.py adds
        # them to its fleet API budget check.
        env["TARTCI_QUEUE_FORCED_DISCOVERIES_PER_HOUR"] = str(lane["forced_discoveries_per_hour"])
    if "vm_cores" in lane:
        env["TARTCI_MACOS_VM_CORES"] = str(lane["vm_cores"])
    if "vm_cores_from" in lane:
        # Derived at lease time from this host's live gate reserve
        # (gate_reserve_fit.share_cores), so the rendered plist names the rule
        # and the slot count, never a size measured on another machine.
        env["TARTCI_MACOS_VM_CORES_FROM"] = lane["vm_cores_from"]
        env["TARTCI_MACOS_VM_CORES_SLOTS"] = str(lane.get("supervisors", 1))
    if lane.get("tier"):
        env["TARTCI_RUNNER_WORKFLOW_TIERS"] = "\n".join(
            f"{row['label']}|{row['workflow']}" for row in lane["tier"]
        )
        tier_groups = [row.get("runner_group_id") for row in lane["tier"]]
        if any(group_id is not None for group_id in tier_groups):
            tier_group_by_label = {}
            for row in lane["tier"]:
                tier_group_by_label.setdefault(
                    row["label"], row["runner_group_id"]
                )
            env["TARTCI_RUNNER_WORKFLOW_TIER_GROUPS"] = "\n".join(
                f"{label}|{group_id}"
                for label, group_id in tier_group_by_label.items()
            )
    else:
        env["TARTCI_RUNNER_WORKFLOW_NAMES"] = "\n".join(lane["workflows"])
    if "jit_github_cli" in lane:
        env["TARTCI_JIT_GH_CLI"] = lane["jit_github_cli"]
    if "cache_root" in lane:
        # runner.sh refuses to boot when the lane root resolves into or around
        # this one (lane-cache-root.lib.sh).
        env["TARTCI_HOST_CI_CACHE"] = host["cache_root"]
    if "chrome_app_dir" in lane:
        env["TARTCI_RUNNER_CHROME_APP_DIR"] = lane["chrome_app_dir"]
    if "chrome_for_testing_dir" in lane:
        env["TARTCI_RUNNER_CFT_DIR"] = lane["chrome_for_testing_dir"]
        env["TARTCI_RUNNER_CFT_VERSION"] = lane["chrome_for_testing_version"]
        env["TARTCI_RUNNER_CFT_SHA256"] = lane["chrome_for_testing_sha256"]
    if "assignment_mode" in lane:
        omit = ",".join(lane.get("assignment_omit_labels", []))
        class_labels = ",".join(dict.fromkeys(row["label"] for row in lane["tier"]))
        env["TARTCI_RUNNER_ASSIGNMENT_MODE"] = lane["assignment_mode"]
        env["TARTCI_ASSIGNMENT_V2_OMIT_LABELS"] = omit
        env["TARTCI_ASSIGNMENT_V2_REQUIRED_OMIT_LABELS"] = omit
        env["TARTCI_ASSIGNMENT_V2_CLASS_LABELS"] = class_labels
    if "assignment_scan_timeout_seconds" in lane:
        env["TARTCI_ASSIGNMENT_SCAN_TIMEOUT_SECS"] = str(
            lane["assignment_scan_timeout_seconds"]
        )
    if "assignment_scan_max_workers" in lane:
        env["TARTCI_ASSIGNMENT_SCAN_MAX_WORKERS"] = str(
            lane["assignment_scan_max_workers"]
        )
    if "assignment_top_tier_receipt_max_age_seconds" in lane:
        env["TARTCI_ASSIGNMENT_V2_TOP_TIER_RECEIPT_MAX_AGE_SECS"] = str(
            lane["assignment_top_tier_receipt_max_age_seconds"]
        )
    if lane.get("assignment_feed_rescue"):
        env["TARTCI_ASSIGNMENT_FEED_RESCUE"] = "1"
    if lane.get("assignment_pre_clone_demand_check"):
        env["TARTCI_ASSIGNMENT_V2_PRE_CLONE_CHECK"] = "1"
    if lane.get("assignment_fleet_claim_peers"):
        env["TARTCI_JOB_CLAIM_FLEET_PEERS"] = "1"
    if lane.get("job_claim_labels"):
        env["TARTCI_JOB_CLAIM_LABELS"] = ",".join(lane["job_claim_labels"])
    if lane.get("assignment_idle_retarget_seconds"):
        env["TARTCI_ASSIGNMENT_V2_IDLE_RETARGET_SECS"] = str(
            lane["assignment_idle_retarget_seconds"]
        )
    if lane.get("fallback_preferred_hosts"):
        env["TARTCI_FALLBACK_PEERS"] = ",".join(
            f"{host_id}={fallback_peer_target(host_id)}"
            for host_id in lane["fallback_preferred_hosts"]
        )
        if "fallback_peer_max_age_seconds" in lane:
            env["TARTCI_FALLBACK_PEER_MAX_AGE_SECS"] = str(
                lane["fallback_peer_max_age_seconds"]
            )
    # One parked VM per host at most: only supervisor slot 1 of the one lane
    # that opted in parks (validation refuses a second warm lane).
    if lane.get("warm_vm") and slot == 1:
        env["TARTCI_WARM_VM"] = "1"
        env["TARTCI_WARM_VM_DIR"] = f"{host['home']}/.tartci/state/warm-vm"
        if "warm_vm_max_park_seconds" in lane:
            env["TARTCI_WARM_VM_MAX_PARK_SECS"] = str(lane["warm_vm_max_park_seconds"])
    # Skip the serial pre-clone admission precheck; the parallel boundary
    # proof answers it beside the clone and boot (boundary-proof.lib.sh).
    if lane.get("admission_precheck_overlap"):
        env["TARTCI_ADMISSION_PRECHECK_OVERLAP"] = "1"
        if "admission_precheck_overlap_backoff_seconds" in lane:
            env["TARTCI_ADMISSION_PRECHECK_OVERLAP_BACKOFF_SECS"] = str(
                lane["admission_precheck_overlap_backoff_seconds"]
            )
    env.update(pr_head_yield_env(data, lane, slot))
    slot_order = (lane.get("assignment_slot_tier_order") or {}).get(str(slot))
    if slot_order:
        env["TARTCI_ASSIGNMENT_V2_TIER_ORDER"] = ",".join(slot_order)
    if "guest_heartbeat_stale_seconds" in lane:
        env["TARTCI_GUEST_HEARTBEAT_STALE_SECS"] = str(lane["guest_heartbeat_stale_seconds"])
    if "stale_action" in lane:
        env["TARTCI_STALE_ACTION"] = lane["stale_action"]
    if "job_timeout_seconds" in lane:
        env["TARTCI_JOB_TIMEOUT_SECS"] = str(lane["job_timeout_seconds"])
    if "runner_idle_timeout_seconds" in lane:
        env["TARTCI_RUNNER_IDLE_TIMEOUT_SECS"] = str(
            lane["runner_idle_timeout_seconds"]
        )
    if "yield_to_workflow" in lane:
        env["TARTCI_YIELD_TO_WORKFLOW_NAME"] = lane["yield_to_workflow"]
        env["TARTCI_YIELD_TO_LABELS"] = ",".join(lane["yield_to_labels"])
    second_yield = lane.get("last_slot_yield")
    if second_yield:
        env["TARTCI_YIELD_LAST_SLOT_ONLY"] = "1"
        env["TARTCI_YIELD_TO_REPO"] = second_yield["repo"]
        env["TARTCI_YIELD_TO_WORKFLOW_NAME"] = second_yield["workflow"]
        env["TARTCI_YIELD_TO_LABELS"] = ",".join(second_yield["labels"])
        if second_yield.get("merge_group_labels"):
            env["TARTCI_YIELD_TO_LABELS_MERGE_GROUP"] = ",".join(
                second_yield["merge_group_labels"])
        if second_yield.get("release_labels"):
            env["TARTCI_YIELD_TO_LABELS_RELEASE"] = ",".join(
                second_yield["release_labels"])
    if lane.get("yield_max_wait_seconds"):
        env["TARTCI_YIELD_MAX_WAIT_SECONDS"] = str(lane["yield_max_wait_seconds"])
    if lane.get("claim_rank"):
        faster = claim_rank_peers(host["id"], lane_id, lane["claim_rank"])
        if faster:
            delay = lane.get("claim_delay_seconds") or min(
                CLAIM_RANK_MAX_DELAY, CLAIM_RANK_STEP_SECONDS * lane["claim_rank"])
            env["TARTCI_CLAIM_DELAY_SECONDS"] = str(delay)
            env["TARTCI_CLAIM_DELAY_PEERS"] = ",".join(
                f"{host_id}={fallback_peer_target(host_id)}" for host_id in faster
            )
    elif lane.get("claim_delay_seconds"):
        env["TARTCI_CLAIM_DELAY_SECONDS"] = str(lane["claim_delay_seconds"])
        env["TARTCI_CLAIM_DELAY_PEERS"] = ",".join(
            f"{host_id}={fallback_peer_target(host_id)}"
            for host_id in lane["claim_delay_peers"]
        )
    if lane.get("ccache_write_isolation"):
        env["TARTCI_CCACHE_WRITE_ISOLATION"] = "1"
    launch = str(launch_entrypoint or Path(host["home"]) / ".local/bin/tartci")
    helper = data.get("launch_helper")
    program_arguments = (
        [f"{helper['path']}/Contents/MacOS/tartci-launcher", "--lane",
         env["TARTCI_QUEUE_LANE_ID"]]
        if helper is not None else
        ["/bin/bash", launch, "serve", "macos", "--loop"]
    )
    return {
        "Label": label,
        "ProgramArguments": program_arguments,
        "WorkingDirectory": host["home"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": f"{host['log_root']}/macos-fleet-{identity}.log",
        "StandardErrorPath": f"{host['log_root']}/macos-fleet-{identity}.log",
        "ProcessType": lane.get("process_type", DEFAULT_PROCESS_TYPE),
        # Give the supervisor's TERM trap a deterministic cleanup window and
        # retain launchd ownership of ordinary provider descendants.
        "ExitTimeOut": 30,
        "AbandonProcessGroup": False,
        "EnvironmentVariables": env,
    }


# ── Advertised labels (offline) ─────────────────────────────────────────────
#
# What GitHub sees at generate-jitconfig is decided by the provider supervisor,
# not by the profile: providers/tart-macos/runner.sh `select_work` and
# assignment-v2.lib.sh turn the rendered lane environment into the label set of
# each JIT registration. The snapshot below replays that exact rule over the
# environment `lane_plist` renders, so a renderer change and a profile change
# are both reflected, and no host or GitHub call is needed.

ADVERTISED_LABELS_SCHEMA = "tartci.advertised-labels/v1"
ADVERTISED_LABELS_REPO = "danielraffel/tartci"
# runner.sh defaults for a variable the rendered environment leaves unset.
_RUNNER_DEFAULT_LABELS = "self-hosted,macOS,ARM64,pulp-build-vm"
_RUNNER_DEFAULT_WORKFLOW = "Build and Test"
_RUNNER_DEFAULT_OMIT = "pulp-gate-fast"
_RUNNER_DEFAULT_CLASSES = "pulp-build-merge-group,pulp-build-pr-head"


def _csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _dedupe_labels(labels: Iterable[str]) -> list[str]:
    """GitHub label sets are case-insensitive; keep the first spelling."""
    seen: set[str] = set()
    out: list[str] = []
    for label in labels:
        key = label.lower()
        if key not in seen:
            seen.add(key)
            out.append(label)
    return out


def registrations_from_env(env: dict[str, str]) -> list[dict]:
    """Replay runner.sh's registration-label rule over a lane environment.

    Returns one row per distinct registration: its assignment mode, class
    label, the exact label set passed to generate-jitconfig, and the workflow
    names that registration mints for.
    """
    labels = _csv(env.get("TARTCI_RUNNER_LABELS") or _RUNNER_DEFAULT_LABELS)
    mode = env.get("TARTCI_RUNNER_ASSIGNMENT_MODE") or "legacy"
    if mode not in ("legacy", "observe", "event-class-v2"):
        raise ValueError(f"unsupported assignment mode: {mode}")
    tiers: list[tuple[str, str]] = []
    for raw in (env.get("TARTCI_RUNNER_WORKFLOW_TIERS") or "").splitlines():
        entry = raw.rstrip("\r")
        if not entry:
            continue
        if "|" not in entry:
            raise ValueError(f"invalid workflow tier entry: {entry}")
        tier_label, workflow = entry.split("|", 1)
        if not tier_label or not workflow or "," in tier_label:
            raise ValueError(f"invalid workflow tier entry: {entry}")
        tiers.append((tier_label, workflow))
    if not tiers:
        if mode == "event-class-v2":
            raise ValueError("event-class-v2 requires workflow tiers")
        names = [
            line.rstrip("\r")
            for line in (env.get("TARTCI_RUNNER_WORKFLOW_NAMES") or "").splitlines()
            if line.rstrip("\r")
        ] or [env.get("TARTCI_RUNNER_WORKFLOW_NAME") or _RUNNER_DEFAULT_WORKFLOW]
        return [{
            "assignment_mode": "legacy",
            "class_label": None,
            "labels": _dedupe_labels(labels),
            "workflows": list(dict.fromkeys(names)),
        }]
    ordered: list[str] = []
    workflows: dict[str, list[str]] = {}
    for tier_label, workflow in tiers:
        if tier_label not in workflows:
            ordered.append(tier_label)
            workflows[tier_label] = []
        if workflow not in workflows[tier_label]:
            workflows[tier_label].append(workflow)
    if mode == "event-class-v2":
        omitted = {item.lower() for item in _csv(
            env.get("TARTCI_ASSIGNMENT_V2_OMIT_LABELS", _RUNNER_DEFAULT_OMIT))}
        classes = {item.lower() for item in _csv(
            env.get("TARTCI_ASSIGNMENT_V2_CLASS_LABELS", _RUNNER_DEFAULT_CLASSES))}
        base = [label for label in labels if label.lower() not in omitted | classes]
        if not base:
            raise ValueError("V2 assignment omitted every configured runner label")
        effective = "event-class-v2"
    else:
        # `observe` mints the legacy selection; only its log line differs.
        base = labels
        effective = "legacy"
    return [{
        "assignment_mode": effective,
        "class_label": tier_label,
        "labels": _dedupe_labels([*base, tier_label]),
        "workflows": workflows[tier_label],
    } for tier_label in ordered]


def advertised_registrations(data: dict) -> list[dict]:
    """Every JIT registration a loaded profile's lanes can mint."""
    if data["host"].get("published", True) is False:
        return []
    host_id = data["host"]["id"]
    profile = data.get("name") or host_id
    rows: list[dict] = []
    for lane in data["lane"]:
        env = lane_plist(data, lane)["EnvironmentVariables"]
        for registration in registrations_from_env(env):
            rows.append({
                "profile": profile,
                "host_id": host_id,
                "lane": lane["id"],
                "repo": lane["repo"],
                **registration,
            })
    return rows


def git_head(root: Path) -> str | None:
    """HEAD of the checkout holding ROOT, or None outside a git checkout."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = proc.stdout.strip()
    return value if proc.returncode == 0 and is_full_object_id(value) else None


def _display_path(path: Path, root: Path | None = None) -> str:
    root = (root or Path(__file__).resolve().parents[1]).resolve()
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        return str(path)


TARTCI_ROOT = Path(__file__).resolve().parents[1]
PUBLISHED_SUPPLY = fleet_source.resolve(TARTCI_ROOT, allow_environment=False).published_supply
FLEET_PROFILE_GLOB = "*-macos-fleet.toml"
_PERSISTENT_RUNNER_NAME = re.compile(
    r"^actions\.runner\.[A-Za-z0-9_.-]+\.(?P<name>[A-Za-z0-9_.-]+)$")


def fleet_profiles(root: Path | None = None) -> list[Path]:
    """Every checked-in macOS fleet profile. Discovery is the glob: no host list."""
    source = fleet_source.resolve(root or TARTCI_ROOT, allow_environment=root is None)
    return sorted(source.profiles_dir.glob(FLEET_PROFILE_GLOB))


def persistent_runners(data: dict) -> list[dict]:
    """Host-owned persistent Actions services a profile declares.

    Their registered name is the launchd label's last component; their labels
    are set at registration outside tartci, so only the name is declared.
    """
    host_id = data["host"]["id"]
    if data["host"].get("published", True) is False:
        return []
    rows = []
    for label in data["host"].get("persistent_runner_labels", []) or []:
        match = _PERSISTENT_RUNNER_NAME.fullmatch(label)
        rows.append({
            "profile": data.get("name") or host_id,
            "host_id": host_id,
            "launchd_label": label,
            "runner_name": match.group("name") if match else None,
        })
    return rows


def advertised_labels_snapshot(paths: list[Path], commit: str | None,
                               root: Path | None = None,
                               repository: str = ADVERTISED_LABELS_REPO) -> dict:
    registrations: list[dict] = []
    persistent: list[dict] = []
    hosts: list[dict] = []
    for path in paths:
        data = load(path)
        registrations.extend(advertised_registrations(data))
        persistent.extend(persistent_runners(data))
        if data["host"].get("published", True):
            hosts.append({"profile": data.get("name") or data["host"]["id"],
                          "host_id": data["host"]["id"],
                          "ssh": data["host"].get("ssh")})
    return {
        "schema": ADVERTISED_LABELS_SCHEMA,
        "generated_from": {
            "repo": repository,
            "commit": commit,
            "profiles": [_display_path(path, root) for path in paths],
            "profiles_sha256": fleet_source.FleetSource(
                root or TARTCI_ROOT,
                (root or TARTCI_ROOT) / "profiles",
                (root or TARTCI_ROOT) / "fleet" / "advertised-labels.json",
                bool(commit),
            ).profiles_sha256,
        },
        "registrations": registrations,
        # Additive to v1: runners a host owns whose labels tartci does not set.
        "persistent_runners": persistent,
        # Additive to v1: how fleet hosts reach each other (self-update's
        # one-at-a-time check). ssh null means the alias tartci-<host_id>.
        "hosts": hosts,
    }


def published_snapshot(root: Path | None = None) -> dict:
    """The committed form containing every fleet profile.

    Public checkouts keep the historical null commit. An explicitly configured
    private source carries its pinned source commit and repository.
    """
    root = root or TARTCI_ROOT
    source = fleet_source.resolve(root, allow_environment=root == TARTCI_ROOT)
    paths = sorted(source.profiles_dir.glob(FLEET_PROFILE_GLOB))
    if not paths:
        raise ValueError(f"no macOS fleet profiles found under {source.profiles_dir}")
    snapshot = advertised_labels_snapshot(
        paths, source.source_commit if source.configured else None, source.root,
        source.repository or ADVERTISED_LABELS_REPO)
    if not snapshot["registrations"] and not snapshot["hosts"]:
        raise ValueError("fleet source publishes no registrations or hosts")
    rollout = tool_rollout(source.root / "fleet" / TOOL_ROLLOUT_FILE,
                           {row["host_id"] for row in snapshot["hosts"]})
    if rollout is not None:
        # Additive to v1: which host applies Shipyard and pulp releases first and
        # which hosts run the merge steward (scripts/tool_freshness_canary.py).
        # One published copy, so no two hosts can name different canaries.
        snapshot["tool_rollout"] = rollout
    return snapshot


TOOL_ROLLOUT_FILE = "tool-rollout.json"


def tool_rollout(path: Path, hosts: set[str]) -> dict | None:
    """The validated tool rollout roles, or None when the source has no file."""
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{path}: unreadable: {exc}") from exc
    if not isinstance(value, dict) or set(value) - {"canary", "steward_hosts",
                                                    "former_canaries"}:
        raise ValueError(f"{path}: must be an object with canary, steward_hosts and "
                         "optional former_canaries only")
    canary, stewards = value.get("canary"), value.get("steward_hosts", [])
    if canary not in hosts:
        raise ValueError(f"{path}: canary {canary!r} is not a published host ({sorted(hosts)})")
    former = value.get("former_canaries", [])
    if not isinstance(former, list) or any(h not in hosts or h == canary for h in former):
        raise ValueError(f"{path}: former_canaries {former!r} must list published hosts "
                         "other than the canary")
    if not isinstance(stewards, list) or any(h not in hosts for h in stewards):
        raise ValueError(f"{path}: steward_hosts {stewards!r} must list published hosts")
    if not stewards:
        # An empty list silently drops the steward stage for the whole fleet:
        # a Shipyard release that breaks the merge steward would reach every
        # host after the canary's soak. Name the host that runs the steward.
        raise ValueError(f"{path}: steward_hosts must name at least one host that runs "
                         "the merge steward")
    roles = {"canary": canary, "steward_hosts": list(stewards)}
    if former:
        roles["former_canaries"] = list(former)
    return roles


def render_published(snapshot: dict) -> str:
    return json.dumps(snapshot, indent=2) + "\n"


def read_published(source: str | Path) -> dict:
    """A published supply read from a local file.

    URLs are refused: the supply a host checks comes from its selected fleet
    source (fleet_source), never from a network fetch of the public copy.
    """
    if str(source).startswith(("https://", "http://")):
        raise ValueError("a published supply is read from a file, not a URL; "
                         "the default is the selected fleet source's")
    value = json.loads(Path(source).read_text())
    if not isinstance(value, dict) or value.get("schema") != ADVERTISED_LABELS_SCHEMA:
        raise ValueError(f"not a {ADVERTISED_LABELS_SCHEMA} document")
    if not isinstance(value.get("registrations"), list):
        raise ValueError("published snapshot has no registrations array")
    return value


# ── Supply verification: installed vs declared ──────────────────────────────

MATCH = "MATCH"
INSTALLED_ONLY = "INSTALLED_ONLY"
DECLARED_ONLY = "DECLARED_ONLY"
LABELS_DIFFER = "LABELS_DIFFER"
SUPPLY_UNKNOWN = "UNKNOWN"


def _registration_key(row: dict) -> tuple[str, str]:
    return row["lane"], row.get("class_label") or ""


def _registration_facts(row: dict) -> dict:
    return {
        "repo": row["repo"].lower(),
        "labels": sorted(label.lower() for label in row["labels"]),
        "workflows": sorted(row["workflows"]),
        "assignment_mode": row["assignment_mode"],
    }


DEFAULT_INSTALL_RECEIPT = Path.home() / ".config" / "tartci" / "macos-fleet-install.json"


def published_commit(source: str | Path) -> str | None:
    """The tartci commit a published supply was generated at, when knowable.

    A file inside an installed generation takes that generation's manifest
    source_commit; a file in a git checkout takes its HEAD; a configured
    fleet source takes its pinned commit. The committed file itself carries
    no commit, so this is always read from where the file came from.
    """
    text = str(source)
    configured_root = os.environ.get("TARTCI_FLEET_SOURCE_ROOT", "").strip()
    configured_commit = os.environ.get("TARTCI_FLEET_SOURCE_COMMIT", "").strip()
    configured_supply = (Path(configured_root).expanduser().resolve()
                         / "fleet" / "advertised-labels.json") if configured_root else None
    if (configured_supply is not None and configured_commit
            and is_full_object_id(configured_commit)
            and Path(text).expanduser().resolve() == configured_supply):
        return configured_commit
    if text.startswith(("https://", "http://")):
        return None
    root = Path(text).resolve().parent.parent
    manifest = root / support_manifest.MANIFEST_NAME
    if manifest.is_file():
        try:
            value = json.loads(manifest.read_text()).get("source_commit")
            return value if isinstance(value, str) and is_full_object_id(value) else None
        except (OSError, json.JSONDecodeError):
            return None
    return git_head(root)


def host_tartci_commit(receipt: Path = DEFAULT_INSTALL_RECEIPT) -> str | None:
    """The tartci source commit this host's installed fleet generation runs."""
    try:
        support = json.loads(receipt.read_text()).get("support") or {}
    except (OSError, json.JSONDecodeError, AttributeError):
        return None
    value = support.get("source_commit") if isinstance(support, dict) else None
    return value if isinstance(value, str) and is_full_object_id(value) else None


def verify_supply(installed: Path, published: dict | None,
                  published_error: str = "", *, published_from: str | None = None,
                  host_commit: str | None = None) -> dict:
    """Compare this host's installed registrations with the declared ones.

    `state` is `match`, `mismatch`, or `unknown`; unknown is never a match.
    """
    result: dict = {"schema": "tartci.supply-verify/v1", "installed": str(installed),
                    "host_id": None, "state": "unknown", "reason": None, "lanes": [],
                    "published_commit": published_from, "host_tartci_commit": host_commit,
                    "commits_differ": bool(published_from and host_commit
                                           and published_from != host_commit)}
    if published is None:
        result["reason"] = f"published supply unreadable: {published_error}"
        return result
    try:
        data = load(installed)
    except FileNotFoundError:
        result["reason"] = "installed profile does not exist"
        return result
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        result["reason"] = f"installed profile invalid: {exc}"
        return result
    host_id = data["host"]["id"]
    result["host_id"] = host_id
    declared = [row for row in published["registrations"] if row.get("host_id") == host_id]
    if not declared:
        result["reason"] = (f"host_id {host_id!r} declares no registrations in the "
                            "published supply, so nothing can be fact-checked")
        return result
    have = {_registration_key(row): row for row in advertised_registrations(data)}
    want = {_registration_key(row): row for row in declared}
    rows = []
    for key in sorted(set(have) | set(want)):
        lane, class_label = key
        entry: dict = {"lane": lane, "class_label": class_label or None}
        if key not in want:
            entry.update(verdict=INSTALLED_ONLY, installed=have[key]["labels"])
        elif key not in have:
            entry.update(verdict=DECLARED_ONLY, declared=want[key]["labels"])
        else:
            h, w = _registration_facts(have[key]), _registration_facts(want[key])
            if h == w:
                entry.update(verdict=MATCH, labels=have[key]["labels"])
            else:
                entry.update(verdict=LABELS_DIFFER, differs={
                    field: {"installed": h[field], "declared": w[field]}
                    for field in h if h[field] != w[field]})
        rows.append(entry)
    result["lanes"] = rows
    result["state"] = ("match" if all(row["verdict"] == MATCH for row in rows)
                       else "mismatch")
    return result


def config_verdicts(config: Path, support_root: Path,
                    receipt: Path = DEFAULT_INSTALL_RECEIPT,
                    source: fleet_source.FleetSource | None = None) -> dict:
    """Profile drift and supply verdicts for status surfaces. Never raises.

    Reported, never enforced: a status or admission path that refused on
    these would turn configuration drift into a capacity outage.
    """
    if source is None:
        try:
            source = fleet_source.resolve(support_root)
        except Exception as exc:  # noqa: BLE001 - a broken check reads as unknown
            reason = f"{type(exc).__name__}: {exc}"
            return {
                "profile_drift": {"state": "unknown", "reason": reason},
                "supply": {"state": "unknown", "reason": reason},
                "self_update": self_update_summary(),
                "gate_reserve": {"lines": ["gate reserve: unknown (source unavailable)"],
                                 "problem": "source_unavailable"},
                "tool_freshness": tool_freshness_summary(),
                "host_vitals": host_vitals_summary(),
            }
    if not config.is_file():
        return {"profile_drift": {"state": "not_applicable", "reason": "no installed profile"},
                "supply": {"state": "not_applicable", "reason": "no installed profile"},
                "self_update": self_update_summary(),
                "gate_reserve": {"lines": ["gate reserve: n/a (no installed fleet profile)"],
                                 "problem": None},
                "tool_freshness": tool_freshness_summary(),
                "host_vitals": host_vitals_summary()}
    value: dict = {}
    try:
        drift = profile_drift(config, source.profiles_dir)
        value["profile_drift"] = {
            "state": drift["state"], "reason": drift["reason"],
            "checked_in": drift["checked_in"],
            "keys": sorted([*drift["missing_in_installed"], *drift["extra_in_installed"],
                            *drift["changed"]]),
        }
    except Exception as exc:  # noqa: BLE001 - a broken check reads as unknown
        value["profile_drift"] = {"state": "unknown", "reason": f"{type(exc).__name__}: {exc}"}
    source_path = source.published_supply
    try:
        try:
            published, error = read_published(source_path), ""
        except Exception as exc:  # noqa: BLE001
            published, error = None, f"{source_path}: {exc}"
        supply = verify_supply(config, published, error,
                               published_from=(source.source_commit
                                               or published_commit(source_path)),
                               host_commit=host_tartci_commit(receipt))
        value["supply"] = {
            "state": supply["state"], "reason": supply["reason"],
            "mismatched": [f"{row['lane']}{'[' + row['class_label'] + ']' if row['class_label'] else ''}"
                           f"={row['verdict']}" for row in supply["lanes"]
                           if row["verdict"] != MATCH],
            "published_commit": supply["published_commit"],
            "host_tartci_commit": supply["host_tartci_commit"],
            "commits_differ": supply["commits_differ"],
        }
    except Exception as exc:  # noqa: BLE001
        value["supply"] = {"state": "unknown", "reason": f"{type(exc).__name__}: {exc}"}
    value["self_update"] = self_update_summary()
    value["gate_reserve"] = gate_reserve_summary(config)
    value["tool_freshness"] = tool_freshness_summary()
    value["host_vitals"] = host_vitals_summary()
    return value


def tool_freshness_summary() -> dict:
    """Cached installed-vs-released freshness of Shipyard and the pulp CLI.

    Also carries the queue tick's line when its installed copy is not this
    tartci's (scripts/queue_tick_refresh.py).
    """
    try:
        import tool_freshness
        value = tool_freshness.summary()
    except Exception as exc:  # noqa: BLE001 - a status line must not break status
        value = {"lines": [f"tools: freshness UNKNOWN ({type(exc).__name__}: {exc})"],
                 "problem": None}
    try:
        import queue_tick_refresh  # noqa: PLC0415 - sibling module
        line = queue_tick_refresh.status_line()
    except Exception as exc:  # noqa: BLE001
        line = f"queue tick: UNVERIFIED ({type(exc).__name__}: {exc})"
    if line:
        value["lines"] = [*value.get("lines", []), line]
    return value


FSEVENTSD_WARN_MB = 1024
# The host-vitals sensor publishes every 60 s (Pulp com.pulp.host-vitals).
HOST_VITALS_INTERVAL_S = 60


def host_vitals_summary(path: Path | None = None) -> dict:
    """The host-vitals sensor: its fseventsd reading, and whether it is Pulp's.

    Drift of the installed sensor from Pulp origin/main is reported on its own
    line (scripts/host_vitals_sensor.py); a stale copy is what hid fseventsd
    on every host until the reclaim pass started reinstalling it.
    """
    value = _fseventsd_summary(path)
    try:
        import host_vitals_sensor  # noqa: PLC0415 - sibling module
        line = host_vitals_sensor.status_line()
    except Exception as exc:  # noqa: BLE001 - a status line must not break status
        line = f"host-vitals sensor: UNVERIFIED ({type(exc).__name__}: {exc})"
    if line:
        value["lines"] = [*value["lines"], line]
    return value


def _fseventsd_summary(path: Path | None = None) -> dict:
    """fseventsd from the host-vitals sensor's published reading. Never probes.

    The sensor (Pulp's host_vitals_sensor.sh, every 60 s) owns the probe; a
    runaway fseventsd needs a sudo restart, so it is reported for a person
    and never folded into readiness.
    """
    path = path or Path(os.environ.get("TARTCI_HOST_VITALS_STATE")
                        or Path.home() / ".local/state/pulp/host_vitals.json")
    try:
        reading = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {"lines": [f"fseventsd: UNKNOWN (no host-vitals reading at {path})"],
                "problem": None}
    import state_age

    sampled = reading.get("sampled_at") if isinstance(reading, dict) else None
    age = f", sampled {int(time.time() - sampled)}s ago" if isinstance(sampled, int) else ""
    aged = state_age.stale_note(sampled, HOST_VITALS_INTERVAL_S, "host-vitals sensor")
    fsev = reading.get("fseventsd") if isinstance(reading, dict) else None
    if not isinstance(fsev, dict) or not isinstance(fsev.get("rss_mb"), int):
        return {"lines": [f"fseventsd: UNKNOWN (host-vitals reading has no fseventsd field{age}; "
                          "reinstall the sensor)"], "problem": None}
    limit = fsev.get("warn_mb") if isinstance(fsev.get("warn_mb"), int) else FSEVENTSD_WARN_MB
    text = f"fseventsd: {fsev['rss_mb']} MB RSS, {fsev.get('cpu_pct')}% CPU{age}"
    if aged:
        # A reading the sensor stopped refreshing says nothing about now.
        return {"lines": [f"{text} {aged}"], "problem": f"host vitals {aged}", "fseventsd": fsev}
    if fsev["rss_mb"] > limit:
        problem = f"fseventsd {fsev['rss_mb']} MB RSS > {limit} MB"
        return {"lines": [f"{text} WARN (> {limit} MB; restart with sudo killall fseventsd)"],
                "problem": problem, "fseventsd": fsev}
    return {"lines": [text], "problem": None, "fseventsd": fsev}


DEFAULT_INSTALLED_PROFILE = Path.home() / ".config" / "tartci" / "macos-fleet-profile.toml"


def live_host_profile(config: Path, override: Path | None = None) -> dict:
    if override is not None:
        return json.loads(override.read_text())
    import host_profile
    return host_profile.build_profile(fleet_profile=str(config))


def check_reserve(target: dict, installed_path: Path, host_json: Path | None,
                  config: Path) -> int:
    """`validate --check-reserve`: report every overcommit, refuse only a worse one."""
    import gate_reserve_fit
    host = live_host_profile(config, host_json)
    installed = None
    if installed_path.is_file():
        with installed_path.open("rb") as fh:
            installed = tomllib.load(fh)
    rows, refusals = gate_reserve_fit.ratchet(installed, target, host)
    for line in gate_reserve_fit.not_applicable_lines(target, host):
        print(line)
    for line in gate_reserve_fit.finding_lines(rows):
        print(line)
    unreachable = gate_reserve_fit.unreachable_lines(
        gate_reserve_fit.unreachable_concurrency(target, host))
    for line in unreachable:
        print(line)
        print(line, file=sys.stderr)
    if unreachable:
        print("refusing: a lane's slots can never run together inside the non-gate lease "
              "budget; lower its vm_cores or supervisors (or enable vm_slot_lending)",
              file=sys.stderr)
        return 1
    for line in refusals:
        print(line, file=sys.stderr)
    if refusals:
        print("refusing: this profile overcommits the gate reserve more than the installed "
              "one; resizing gate lanes is a profile decision with the host's owner",
              file=sys.stderr)
        return 1
    return 0


def gate_reserve_summary(config: Path) -> dict:
    """The installed profile's fit against this host's live gate reserve."""
    try:
        import gate_reserve_fit
        with config.open("rb") as fh:
            profile = tomllib.load(fh)
        host = live_host_profile(config)
        lines = gate_reserve_fit.finding_lines(gate_reserve_fit.fit(profile, host))
        unreachable = gate_reserve_fit.unreachable_lines(
            gate_reserve_fit.unreachable_concurrency(profile, host))
        not_applicable = gate_reserve_fit.not_applicable_lines(profile, host)
    except Exception as exc:  # noqa: BLE001 - a status line must not break status
        return {"lines": [f"gate reserve: UNKNOWN ({type(exc).__name__}: {exc})"],
                "problem": None}
    extra = [f"lane budget: UNREACHABLE {line.split(' ', 1)[1]}" for line in unreachable]
    if not_applicable and not_applicable[0].startswith("gate reserve: n/a"):
        if not unreachable:
            return {"lines": not_applicable, "problem": None}
        return {"lines": [*not_applicable, *extra],
                "problem": "; ".join(line.split(" ", 1)[1] for line in unreachable)}
    if not lines:
        return {"lines": ["gate reserve: every gate lane fits", *extra, *not_applicable],
                "problem": "; ".join(line.split(" ", 1)[1] for line in unreachable) or None}
    return {"lines": [f"gate reserve: OVERCOMMITTED {line.split(' ', 1)[1]}" for line in lines]
            + extra + not_applicable,
            "problem": "; ".join(line.split(" ", 1)[1] for line in lines + unreachable)}


def self_update_summary() -> dict:
    """Cached tartci skew and last self-update attempt. Never fetches."""
    try:
        import fleet_self_update
        return fleet_self_update.summary()
    except Exception as exc:  # noqa: BLE001 - a status line must not break status
        return {"lines": [f"tartci: skew UNKNOWN ({type(exc).__name__}: {exc})"],
                "problem": None}


def render_config_verdicts(value: dict | None) -> str:
    """Two status lines. A missing or unreadable verdict prints UNKNOWN, never ok."""
    value = value if isinstance(value, dict) else {}
    lines = []
    for key, name, bad in (("profile_drift", "profile drift", "drift"),
                           ("supply", "supply", "mismatch")):
        row = value.get(key) if isinstance(value.get(key), dict) else {}
        state = row.get("state")
        if state in ("in_sync", "match"):
            text = "ok"
        elif state == "not_applicable":
            text = "n/a (no installed fleet profile)"
        elif state == bad:
            detail = row.get("keys") or row.get("mismatched") or []
            text = f"{bad.upper()} ({', '.join(detail)})"
        else:
            text = f"UNKNOWN ({row.get('reason') or 'not checked from here'})"
        lines.append(f"{name}: {text}")
    self_update = value.get("self_update") if isinstance(value.get("self_update"), dict) else {}
    lines.extend(self_update.get("lines") or
                 ["tartci: skew UNKNOWN (not checked from here)"])
    for key in ("gate_reserve", "tool_freshness", "host_vitals"):
        row = value.get(key) if isinstance(value.get(key), dict) else {}
        lines.extend(row.get("lines") or [f"{key}: UNKNOWN (not checked from here)"])
    supply = value.get("supply") if isinstance(value.get("supply"), dict) else {}
    if supply.get("commits_differ"):
        lines.append(f"  supply published at {supply['published_commit'][:12]}, host generation "
                     f"{supply['host_tartci_commit'][:12]}")
    return "\n".join(lines)


def render_supply(result: dict) -> str:
    lines = [f"supply verify: {result['state'].upper()} host_id={result['host_id'] or '-'}",
             f"  installed: {result['installed']}"]
    published_at = result.get("published_commit")
    host_at = result.get("host_tartci_commit")
    if result.get("commits_differ"):
        lines.append(f"  NOTE: published supply is from tartci {published_at[:12]}, but this "
                     f"host's installed generation is {host_at[:12]}; a lane change "
                     "between them shows up here until the host is reinstalled")
    else:
        lines.append(f"  published at: {published_at or 'unknown'}; host generation: "
                     f"{host_at or 'unknown'}")
    if result["reason"]:
        lines.append(f"  reason: {result['reason']}")
    for row in result["lanes"]:
        name = row["lane"] + (f" [{row['class_label']}]" if row["class_label"] else "")
        detail = ""
        if row["verdict"] == MATCH:
            detail = ",".join(row["labels"])
        elif row["verdict"] == INSTALLED_ONLY:
            detail = "installed registers " + ",".join(row["installed"]) + "; git declares nothing"
        elif row["verdict"] == DECLARED_ONLY:
            detail = "git declares " + ",".join(row["declared"]) + "; not installed here"
        else:
            detail = "; ".join(f"{k}: installed={v['installed']} declared={v['declared']}"
                               for k, v in row["differs"].items())
        lines.append(f"  {row['verdict']:<15} {name}: {detail}")
    return "\n".join(lines)


def reachable(registration: dict, repo: str, workflow: str,
              job_labels: Iterable[str]) -> bool:
    """GitHub semantics: a job's labels must be a case-insensitive subset."""
    have = {label.lower() for label in registration["labels"]}
    return (registration["repo"].lower() == repo.lower()
            and workflow in registration["workflows"]
            and all(label.lower() in have for label in job_labels))


# ── Installed-profile drift ─────────────────────────────────────────────────
#
# The installer copies a checked-in profile to
# ~/.config/tartci/macos-fleet-profile.toml. A later edit on either side is
# invisible to every receipt check, because the receipt binds the installed
# copy to itself. This compares the two semantically, by key path.

DEFAULT_INSTALLED_PROFILE = Path.home() / ".config" / "tartci" / "macos-fleet-profile.toml"
DEFAULT_PROFILES_DIR = fleet_source.resolve(TARTCI_ROOT, allow_environment=False).profiles_dir


def _flatten(value: object, prefix: str = "") -> dict[str, object]:
    """Key-path view of a profile. Lanes are keyed by id, not position."""
    out: dict[str, object] = {}
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "lane" and prefix == "" and isinstance(child, list):
                for index, lane in enumerate(child):
                    lane_id = lane.get("id") if isinstance(lane, dict) else None
                    name = f"lane[{lane_id if isinstance(lane_id, str) else '#' + str(index)}]"
                    out.update(_flatten(lane, name))
                continue
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(child, dict) or (
                    isinstance(child, list) and child
                    and all(isinstance(item, dict) for item in child)):
                out.update(_flatten(child, path))
            else:
                out[path] = child
    elif isinstance(value, list):
        for index, item in enumerate(value):
            out.update(_flatten(item, f"{prefix}[{index}]"))
    else:
        out[prefix] = value
    return out


def profile_drift(installed: Path, profiles_dir: Path) -> dict:
    """Semantic key diff between an installed profile and its checked-in source.

    `state` is `in_sync`, `drift`, or `unknown`; unknown carries a reason and
    is never reported as in sync.
    """
    result: dict = {
        "schema": "tartci.profile-drift/v1",
        "installed": str(installed),
        "checked_in": None,
        "name": None,
        "state": "unknown",
        "reason": None,
        "missing_in_installed": {},
        "extra_in_installed": {},
        "changed": {},
    }
    try:
        with installed.open("rb") as handle:
            installed_data = tomllib.load(handle)
    except FileNotFoundError:
        result["reason"] = "installed profile does not exist"
        return result
    except (OSError, tomllib.TOMLDecodeError) as exc:
        result["reason"] = f"installed profile unreadable: {exc}"
        return result
    name = installed_data.get("name")
    if not isinstance(name, str) or not name:
        result["reason"] = "installed profile has no `name`, so no checked-in source can be matched"
        return result
    result["name"] = name
    matches: list[tuple[Path, dict]] = []
    for candidate in sorted(profiles_dir.glob("*.toml")):
        try:
            with candidate.open("rb") as handle:
                parsed = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        if parsed.get("name") == name:
            matches.append((candidate, parsed))
    if len(matches) != 1:
        result["reason"] = (
            f"{len(matches)} checked-in profiles in {profiles_dir} declare name={name!r}; "
            "exactly one is required"
        )
        return result
    source_path, source_data = matches[0]
    result["checked_in"] = str(source_path)
    have = _flatten(installed_data)
    want = _flatten(source_data)
    result["missing_in_installed"] = {k: want[k] for k in sorted(set(want) - set(have))}
    result["extra_in_installed"] = {k: have[k] for k in sorted(set(have) - set(want))}
    result["changed"] = {
        k: {"installed": have[k], "checked_in": want[k]}
        for k in sorted(set(have) & set(want)) if have[k] != want[k]
    }
    drifted = any(result[k] for k in ("missing_in_installed", "extra_in_installed", "changed"))
    result["state"] = "drift" if drifted else "in_sync"
    return result


def render_profile_drift(result: dict) -> str:
    lines = [f"profile drift: {result['state'].upper()}",
             f"  installed:  {result['installed']}",
             f"  checked-in: {result['checked_in'] or '-'} (name={result['name'] or '-'})"]
    if result["reason"]:
        lines.append(f"  reason: {result['reason']}")
    for key, value in result["missing_in_installed"].items():
        lines.append(f"  - {key} = {value!r}   (checked in, missing from installed)")
    for key, value in result["extra_in_installed"].items():
        lines.append(f"  + {key} = {value!r}   (installed only)")
    for key, pair in result["changed"].items():
        lines.append(f"  ~ {key}: installed={pair['installed']!r} checked_in={pair['checked_in']!r}")
    if result["state"] == "drift":
        lines.append("  remedy: reinstall from the checked-in profile "
                     "(tartci fleet-macos install <profile> --apply), or commit the host edit")
    return "\n".join(lines)


def render_advertised(snapshot: dict) -> str:
    lines = [f"{snapshot['schema']} commit={snapshot['generated_from']['commit'] or '-'}"]
    for row in snapshot["registrations"]:
        lines.append(
            f"{row['profile']}/{row['lane']} [{row['assignment_mode']}] {row['repo']}: "
            f"{','.join(row['labels'])}  <- {' | '.join(row['workflows'])}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tartci fleet-macos")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "render"):
        cmd = sub.add_parser(name)
        cmd.add_argument("config", type=Path)
        if name == "render":
            cmd.add_argument("--output", required=True, type=Path)
        if name == "validate":
            cmd.add_argument(
                "--check-reserve", action="store_true",
                help="also fit each gate lane into THIS host's gate reserve (live host "
                     "profile): report every overcommit, refuse only one the config makes "
                     "worse than the installed profile (scripts/gate_reserve_fit.py)")
            cmd.add_argument("--installed", type=Path, default=DEFAULT_INSTALLED_PROFILE,
                             help="the installed profile the ratchet compares against")
            cmd.add_argument("--host-profile-json", type=Path, default=None,
                             help=argparse.SUPPRESS)
    receipt = sub.add_parser("write-receipt")
    receipt.add_argument("config", type=Path)
    receipt.add_argument("--agents-dir", required=True, type=Path)
    receipt.add_argument("--output", required=True, type=Path)
    receipt.add_argument("--support-root", required=True, type=Path)
    receipt.add_argument("--support-manifest", required=True, type=Path)
    receipt.add_argument("--entrypoint", required=True, type=Path)
    receipt.add_argument("--entrypoint-source", required=True, type=Path)
    receipt.add_argument("--launch-entrypoint", required=True, type=Path)
    receipt.add_argument("--source-authority-commit", required=True)
    receipt.add_argument("--launcher-layout", choices=("v1", "v2"), default="v1")
    receipt.add_argument("--retired-labels-path", type=Path, default=None,
                         help=argparse.SUPPRESS)
    verify = sub.add_parser("verify-installed")
    verify.add_argument("receipt", type=Path)
    verify.add_argument("--config", required=True, type=Path)
    verify.add_argument("--agents-dir", required=True, type=Path)
    verify.add_argument("--support-root", required=True, type=Path)
    verify.add_argument("--print-services", action="store_true")
    loaded = sub.add_parser("verify-loaded")
    loaded.add_argument("receipt", type=Path)
    loaded.add_argument("--config", required=True, type=Path)
    loaded.add_argument("--agents-dir", required=True, type=Path)
    loaded.add_argument("--support-root", required=True, type=Path)
    loaded.add_argument("--output", required=True, type=Path)
    probe = sub.add_parser("probe-launch-helper")
    probe.add_argument("receipt", type=Path)
    probe.add_argument("--config", required=True, type=Path)
    probe.add_argument("--agents-dir", required=True, type=Path)
    probe.add_argument("--support-root", required=True, type=Path)
    probe.add_argument("--output", type=Path)
    readiness = sub.add_parser("fleet-readiness")
    readiness.add_argument("receipt", type=Path)
    readiness.add_argument("--config", required=True, type=Path)
    readiness.add_argument("--agents-dir", required=True, type=Path)
    readiness.add_argument("--support-root", required=True, type=Path)
    readiness.add_argument("--participating", choices=("0", "1"), required=True)
    readiness.add_argument("--pool-state", choices=("on", "off", "draining"), required=True)
    readiness.add_argument("--stale-heartbeat-seconds", type=int, default=300)
    readiness.add_argument("--blocked-serving-seconds", type=int, default=5400)
    readiness.add_argument("--blocked-serving-streak", type=int, default=6)
    advertised = sub.add_parser(
        "advertised-labels",
        help="offline: the exact label set each lane registers with GitHub")
    advertised.add_argument("profiles", nargs="*", type=Path)
    advertised.add_argument("--all", action="store_true",
                            help="every profiles/*-macos-fleet.toml under the tartci root")
    advertised.add_argument("--publish", action="store_true",
                            help="the committed form: --all, commit null, JSON")
    advertised.add_argument("--check", type=Path, metavar="FILE",
                            help="exit 1 unless FILE equals the --publish output")
    advertised.add_argument("--json", action="store_true")
    supply = sub.add_parser(
        "verify-supply",
        help="read-only: installed profile's registrations vs the published supply")
    supply.add_argument("--installed", type=Path, default=None)
    supply.add_argument("--published", default=None,
                        help="file (default: the selected fleet source's)")
    supply.add_argument("--receipt", type=Path, default=DEFAULT_INSTALL_RECEIPT,
                        help="installed fleet receipt naming this host's tartci commit")
    supply.add_argument("--json", action="store_true")
    verdicts = sub.add_parser(
        "config-verdicts",
        help="read-only: profile drift + supply verdicts for status surfaces")
    verdicts.add_argument("--config", type=Path, default=DEFAULT_INSTALLED_PROFILE)
    verdicts.add_argument("--support-root", type=Path, default=TARTCI_ROOT)
    verdicts.add_argument("--receipt", type=Path, default=DEFAULT_INSTALL_RECEIPT)
    verdicts.add_argument("--json", action="store_true")
    drift = sub.add_parser(
        "profile-drift",
        help="read-only: installed profile vs its checked-in source (by name)")
    drift.add_argument("--installed", type=Path, default=DEFAULT_INSTALLED_PROFILE)
    drift.add_argument("--profiles-dir", type=Path, default=None)
    drift.add_argument("--strict", action="store_true",
                       help="exit 1 on drift (exit 2 on unknown in every mode)")
    drift.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        active_source = fleet_source.resolve(TARTCI_ROOT)
        if args.command == "verify-supply" and args.published is None:
            args.published = str(active_source.published_supply)
        if args.command == "profile-drift" and args.profiles_dir is None:
            args.profiles_dir = active_source.profiles_dir
        if args.command == "advertised-labels":
            if args.publish or args.check:
                if args.profiles:
                    parser.error("--publish/--check take no profile arguments")
                body = render_published(published_snapshot())
                if args.check:
                    try:
                        current = args.check.read_text()
                    except OSError as exc:
                        print(f"fleet-macos: {args.check}: {exc}", file=sys.stderr)
                        return 1
                    if current != body:
                        print(f"fleet-macos: {args.check} is stale; regenerate with "
                              "tartci fleet-macos advertised-labels --publish > "
                              "fleet/advertised-labels.json`", file=sys.stderr)
                        return 1
                    print(f"up to date: {args.check}")
                    return 0
                sys.stdout.write(body)
                return 0
            paths = fleet_profiles() if args.all else args.profiles
            if args.all and args.profiles:
                parser.error("--all takes no profile arguments")
            if not paths:
                parser.error("name profile files or pass --all")
            source = fleet_source.resolve(TARTCI_ROOT)
            snapshot = advertised_labels_snapshot(
                paths, source.source_commit or git_head(source.root), source.root,
                source.repository or ADVERTISED_LABELS_REPO)
            print(json.dumps(snapshot, indent=2) if args.json else render_advertised(snapshot))
            return 0
        if args.command == "verify-supply":
            installed = args.installed or DEFAULT_INSTALLED_PROFILE
            try:
                published, error = read_published(args.published), ""
            except Exception as exc:  # noqa: BLE001 - any unreadable source is UNKNOWN
                published, error = None, f"{args.published}: {exc}"
            result = verify_supply(installed, published, error,
                                   published_from=published_commit(args.published),
                                   host_commit=host_tartci_commit(args.receipt))
            print(json.dumps(result, indent=2) if args.json else render_supply(result))
            return {"match": 0, "mismatch": 1}.get(result["state"], 2)
        if args.command == "config-verdicts":
            value = config_verdicts(args.config, args.support_root, args.receipt)
            print(json.dumps(value, sort_keys=True) if args.json
                  else render_config_verdicts(value))
            return 0
        if args.command == "profile-drift":
            result = profile_drift(args.installed, args.profiles_dir)
            print(json.dumps(result, indent=2, sort_keys=True, default=str)
                  if args.json else render_profile_drift(result))
            if result["state"] == "unknown":
                return 2
            return 1 if args.strict and result["state"] == "drift" else 0
        if args.command == "probe-launch-helper":
            value = probe_launch_helper(
                args.receipt, args.config, args.agents_dir, args.support_root,
            )
            if args.output is not None:
                atomic_write_json(args.output, value)
            print(json.dumps(value, sort_keys=True))
            return 0
        if args.command == "verify-loaded":
            value = verify_loaded(
                args.receipt, args.config, args.agents_dir, args.support_root
            )
            atomic_write_json(args.output, value)
            print(f"verified loaded macOS fleet generation: {args.output}")
            return 0
        if args.command == "fleet-readiness":
            print(json.dumps(fleet_readiness(
                args.receipt, args.config, args.agents_dir, args.support_root,
                args.participating == "1", args.pool_state,
                args.stale_heartbeat_seconds,
                args.blocked_serving_seconds,
                args.blocked_serving_streak,
            ), sort_keys=True))
            return 0
        if args.command == "verify-installed":
            receipt_value = verify_receipt(
                args.receipt, args.config, args.agents_dir, args.support_root
            )
            if args.print_services:
                for name in sorted(receipt_value["plists"]):
                    print(name.removesuffix(".plist"))
                for name in sorted(receipt_value.get("persistent_plists", {})):
                    print(name.removesuffix(".plist"))
            else:
                print(f"verified installed macOS fleet receipt: {args.receipt}")
            return 0
        data = load(args.config)
        if args.command == "validate":
            print(f"valid: host={data['host']['id']} lanes={len(data['lane'])} activation=unchanged")
            if args.check_reserve:
                return check_reserve(data, args.installed, args.host_profile_json, args.config)
            return 0
        if args.command == "write-receipt":
            write_receipt(
                args.config,
                args.agents_dir,
                args.output,
                args.support_root,
                args.support_manifest,
                args.entrypoint,
                args.entrypoint_source,
                args.launch_entrypoint,
                args.source_authority_commit,
                args.launcher_layout,
                args.retired_labels_path,
            )
            print(args.output)
            return 0
        args.output.mkdir(parents=True, exist_ok=True)
        for name, body in rendered_plists(data).items():
            target = args.output / name
            target.write_bytes(body)
            print(target)
        print("rendered only: no LaunchAgent was installed, loaded, enabled, or activated", file=sys.stderr)
        return 0
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        print(f"fleet-macos: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
