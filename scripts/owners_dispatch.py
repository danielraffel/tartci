#!/usr/bin/env python3
"""tartci owners: serve queued jobs from the private repositories of configured
owners on one host (see docs/owner-pool.md).

    tartci owners run       the dispatcher: scan, start `tartci serve --once` children
    tartci owners dry-run   print what would be served, start nothing, mint nothing
    tartci owners status    repositories, children, rate headroom, commit, service
    tartci owners reload    make the running dispatcher re-read owners.toml (SIGHUP); children keep running
    tartci owners install   export a commit and load the LaunchAgent that runs `run` (scripts/owners_service.py)
    tartci owners uninstall unload and remove it; keep goldens and config

The dispatcher decides *which repository and lane needs a runner next*. Everything
after that is tartci: lease admission, JIT registration, a throwaway VM, one job.
GitHub assigns jobs by label; this never assigns or cancels one.

Discovery is event-driven only (scripts/owners_push.py): supervised `gh webhook forward`
processes deliver `workflow_job` events, each a HINT that makes the dispatcher scan that one
repository; each forwarder that comes up (or is rotated) gets one catch-up scan. Nothing is
polled: an idle pool, and a pool whose VMs run, makes no scan between those triggers.
`Directory.refresh` and `Scanner.scan_repo` are the only readers of what is served, and the
scan decides.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import ctypes
import dataclasses
import datetime as dt
import errno
import fcntl
import glob
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import python_child

# --------------------------------------------------------------------------- lanes

SELF_HOSTED = "self-hosted"


@dataclasses.dataclass(frozen=True)
class Lane:
    label: str
    os: str  # the `tartci serve <os>` argument
    rosetta: bool = False
    default_golden: str = ""


LANES: Dict[str, Lane] = {
    "macos-a64": Lane("macos-a64", "macos", False, "owners-macos"),
    "linux-a64": Lane("linux-a64", "linux", False, "owners-linux"),
    "linux-x64": Lane("linux-x64", "linux", True, "owners-linux"),
}

MACOS_HARD_MAX = 2  # Apple's two-guest limit; tartci enforces it again inside each child
DISCOVERY_SECONDS = 900  # a catch-up re-lists every owner when the last full listing is this old
ROTATE_DEFAULT_SECONDS = 3600  # planned forwarder restart (then a catch-up scan)
DISCOVERY_MIN_GAP_SECONDS = 60.0  # no two event-triggered discoveries closer than this
RETRY_MIN_SECONDS = 10.0  # a failed scan or listing is tried again after this, doubling...
RETRY_MAX_SECONDS = 300.0  # ...up to this
ADMISSION_RECHECK_SECONDS = 10.0  # closed admission with work waiting: a local re-check, no GitHub call
# Keys a config may no longer set, and why (exit 2: a silently ignored key would hide the change).
REMOVED_KEYS = {
    "push": "push was removed: discovery is always push (webhook forwarders) and nothing is polled",
    "reconcile_seconds": "reconcile_seconds was removed: owners are re-listed by the catch-up of each "
                         "forwarder that comes up or is rotated (rotate_seconds), at most every 15 minutes",
    "poll_seconds": "poll_seconds was removed: nothing is polled; scans follow webhook events, catch-ups and "
                    "retries (a failed scan is retried after 10 s, doubling to 5 minutes)",
}
RUN_LOCK_FILE = "run.lock"  # under <root>/state: one `tartci owners run` per pool root
RUN_LOCKED_EXIT = 3  # another `run` holds the lock (launchd's KeepAlive retries every ThrottleInterval)
# `reload` (SIGHUP) re-reads owners.toml in place. These keys are bound at startup (the dispatcher's own
# `gh` client, the forwarder login, the receiver's port): a reload that changes one is rejected whole.
RELOAD_RESTART_KEYS = ("gh_cli", "forwarder_gh_config_dir", "forwarder_port")
RELOAD_SIGNAL = "HUP"  # advertised in the snapshot: `reload` never signals a dispatcher that does not name it
RELOAD_WAIT_SECONDS = 30.0  # how long `tartci owners reload` waits for the dispatcher's answer
RELOAD_UNSUPPORTED_EXIT = 3  # the running dispatcher cannot reload (older commit) or did not answer in time
RELOAD_FAILED_EXIT = 4  # the dispatcher applied part of the config and failed: restart it at an idle point
SHARE_EPSILON = 1e-9  # float slack when weighing children's lease shares against max_jobs
AUTH_DOWN_LOG_SECONDS = 600.0  # GitHub rejecting the dispatcher's own login (401) is logged at most this often
ASSIGN_LAG_SECONDS = 15  # GitHub's job list can trail the runner's own "running job"
# A hinted job (a lane's `queued` event) that a clean scan does not list yet is rescanned on this
# ladder, then every last step, until HINT_WINDOW_SECONDS after its event. GitHub's run listings
# trail the event: live, both runs of two `workflow_dispatch` jobs were missing at +17 s and +32 s,
# the unfiltered listing had them about 2 min later while `?status=queued` still lacked one, and
# list responses carry `Cache-Control: s-maxage=60` (a stale copy can be served for a minute).
# Ten minutes is about five times that observed lag and costs at most six rescans of one
# repository; a job still unlisted then is left to the next catch-up (each forwarder's hourly
# rotation), as before.
HINT_RECHECK_LADDER = (15, 30, 60, 120, 240)
HINT_WINDOW_SECONDS = 600.0
# A security drop also stops children whose assignment was OBSERVED within this long before the
# drop was detected: such a child may have taken the very job that made the repository unsafe.
# Our view of an assignment trails GitHub's: the runner polls its log every 5 s for "Running job:"
# (providers/common/runner-assignment.lib.sh, poll=5 in the linux and macOS runners) before it
# writes `job-running`, the dispatcher reads that on its next 1 s tick, and the scan that detects
# the drop can itself take several seconds. 15 s = three polls, comfortably more than one
# poll + one tick + a scan.
SECURITY_ASSIGN_LAG_SECONDS = 15.0
SUSTAINED_FAILURE_SECONDS = 180
CHILD_TERM_GRACE_SECONDS = 150
MAX_RATE_WAIT_SECONDS = 3600.0  # the longest Retry-After / reset wait honoured
IDLE_EXIT_CODE = 124  # tartci's assignment (idle) timeout: no job was ever taken
DEFERRED_EXIT_CODE = 75  # tartci deferred (pool lock, rate-limit backoff, admission) and retries later
IDLE_BACKOFF_SECONDS = 30.0  # fixed and gentle: an idle-out is not a denial
RETENTION_SECONDS = 7 * 86400  # ended children's state dirs and logs
RETENTION_KEEP = 100  # ...and at most this many of the newest
PRUNE_EVERY_SECONDS = 3600
RATE_FLOOR_FRACTION = 0.02  # stop calling GitHub below this share of the limit
RUN_STATUSES = ("pending", "queued", "in_progress")  # runs whose jobs are scanned for work to serve
# Runs whose head repository is checked: every run that is not finished. A fork's run waiting
# for approval (action_required) or a gate (waiting, requested) is as much evidence that the
# fork-pull-request setting is on as a running one, and approval would queue its jobs.
# `completed` runs are inert (a re-run flips the status back, which the next scan sees).
GUARD_STATUSES = RUN_STATUSES + ("action_required", "waiting", "requested")
RUNS_PER_PAGE = 100
# The child VM sizes owners.toml may set, per OS and size axis: (key, variable). The variables are
# the lanes' documented overrides (providers/common/vm-lease.lib.sh). A key left unset puts nothing
# in the child's environment, so the lane sizes the VM as for any serve: cores from the host
# profile, memory derived from the granted cores, disk charge the lane default.
VM_SIZE_KEYS: Dict[str, Dict[str, Tuple[str, str]]] = {
    "macos": {"cores": ("macos_vm_cores", "TARTCI_MACOS_VM_CORES"),
              "mem_mb": ("macos_vm_mem_mb", "TARTCI_MACOS_VM_MEM_MB"),
              "disk_growth_gb": ("macos_vm_disk_growth_gb", "TARTCI_MACOS_VM_DISK_GROWTH_GB")},
    "linux": {"cores": ("linux_vm_cores", "TARTCI_LINUX_VM_CORES"),
              "mem_mb": ("linux_vm_mem_mb", "TARTCI_LINUX_VM_MEM_MB"),
              "disk_growth_gb": ("linux_vm_disk_growth_gb", "TARTCI_LINUX_VM_DISK_GROWTH_GB")},
}
VM_SIZE_RANGES = {
    "cores": (1, 64),
    "mem_mb": (2048, 524288),  # MB; refuses a size given in GB (10) or a core count by mistake
    "disk_growth_gb": (1, 512),  # GiB the lease store reserves per VM; a reservation, not a cap
}
LANE_DEFAULT_DISK_GROWTH_GB = 24  # vm-lease.lib.sh's TARTCI_VM_DISK_GROWTH_GB default, shown by status
OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")


def lane_for_labels(labels: Iterable[str]) -> Optional[str]:
    """The lane a job's labels select, or None when no pool runner could take it.

    A pool runner carries `self-hosted` plus exactly one lane label, so a job is
    served only when its labels (case-insensitive) are a subset of
    {self-hosted, <lane>} for exactly one lane. A job that also asks for another
    label could never be taken by a pool runner: booting a VM for it would idle
    until the assignment timeout, every time.
    """
    wanted = {str(label).strip().lower() for label in labels if str(label).strip()}
    lanes = wanted & set(LANES)
    if len(lanes) != 1:
        return None
    lane = next(iter(lanes))
    if wanted - {SELF_HOSTED, lane}:
        return None
    return lane


# ------------------------------------------------------------------------- config


class ConfigError(ValueError):
    pass


@dataclasses.dataclass
class Config:
    owners: List[str]
    repos: List[str]
    exclude_repos: List[str]
    max_jobs: int = 4
    max_macos: int = MACOS_HARD_MAX
    golden: Dict[str, str] = dataclasses.field(default_factory=dict)
    gh_cli: str = "gh"
    forwarder_gh_config_dir: str = "~/.config/tartci/gh-webhooks"  # the forwarders' own gh login
    forwarder_port: int = 0  # the 127.0.0.1 receiver's port; 0 picks a free one at each start
    # restart each up forwarder this often (staggered per target), before GitHub drops it (measured
    # after 1-2 h), then catch up once (which re-lists the owners when the last listing is 15 min
    # old); 0 leaves it until it exits on its own, and then only its re-establish catches up
    rotate_seconds: int = ROTATE_DEFAULT_SECONDS
    vm_size: Dict[str, int] = dataclasses.field(default_factory=dict)  # only the keys owners.toml sets

    def golden_for(self, lane: str) -> str:
        return self.golden.get(lane) or LANES[lane].default_golden

    def vm_env(self, os_name: str) -> Dict[str, str]:
        """The size variables a child of `os_name` gets: one per key owners.toml sets."""
        return {variable: str(self.vm_size[key]) for key, variable in VM_SIZE_KEYS[os_name].values()
                if key in self.vm_size}

    def vm_size_view(self) -> Dict[str, Dict[str, Optional[int]]]:
        """Per OS, the configured size axes (None: the lane's default applies)."""
        return {os_name: {axis: self.vm_size.get(key) for axis, (key, _) in axes.items()}
                for os_name, axes in VM_SIZE_KEYS.items()}


def format_vm_size(view: Dict[str, Dict[str, Optional[int]]]) -> str:
    """One line for `status` and `dry-run`: what each OS's children request."""
    parts = []
    for os_name in VM_SIZE_KEYS:
        size = view.get(os_name) or {}
        cores = size.get("cores")
        mem_mb = size.get("mem_mb")
        disk = size.get("disk_growth_gb")  # absent from a snapshot written before it was configurable
        parts.append(f"{os_name} cores={cores if cores else 'host profile'} "
                     f"mem_mb={mem_mb if mem_mb else 'derived from cores'} "
                     f"disk_growth_gb={disk if disk else f'lane default {LANE_DEFAULT_DISK_GROWTH_GB}'}")
    return "child VM size: " + "; ".join(parts)


def _str_list(data: Dict[str, Any], key: str, pattern: "re.Pattern[str]") -> List[str]:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{key} must be a list of strings")
    for item in value:
        if not pattern.match(item):
            raise ConfigError(f"{key}: invalid entry {item!r}")
    return list(dict.fromkeys(value))


def _int(data: Dict[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{key} must be an integer between {low} and {high}")
    return value


def parse_config(data: Dict[str, Any]) -> Config:
    removed = [REMOVED_KEYS[key] for key in sorted(REMOVED_KEYS) if key in data]
    if removed:
        raise ConfigError("; ".join(removed) + ". Delete the line(s) from the config (docs/owner-pool.md)")
    known = {"owners", "repos", "exclude_repos", "max_jobs", "max_macos", "golden", "gh_cli",
             "forwarder_gh_config_dir", "forwarder_port", "rotate_seconds"}
    known.update(key for axes in VM_SIZE_KEYS.values() for key, _ in axes.values())
    unknown = sorted(set(data) - known)
    if unknown:
        raise ConfigError(f"unknown key(s): {', '.join(unknown)}")
    golden_raw = data.get("golden", {})
    if not isinstance(golden_raw, dict):
        raise ConfigError("[golden] must be a table")
    golden: Dict[str, str] = {}
    for lane, name in golden_raw.items():
        if lane not in LANES:
            raise ConfigError(f"[golden]: unknown lane {lane!r} (lanes: {', '.join(LANES)})")
        if not isinstance(name, str) or not name or not re.match(r"^[A-Za-z0-9._:/@-]+$", name):
            raise ConfigError(f"[golden] {lane}: invalid golden name")
        golden[lane] = name
    fwd_dir = data.get("forwarder_gh_config_dir", Config.forwarder_gh_config_dir)
    if not isinstance(fwd_dir, str) or not fwd_dir.strip() or "\n" in fwd_dir:
        raise ConfigError("forwarder_gh_config_dir must be a directory path")
    rotate = data.get("rotate_seconds", ROTATE_DEFAULT_SECONDS)
    if isinstance(rotate, bool) or not isinstance(rotate, int) or not (rotate == 0 or 600 <= rotate <= 86400):
        raise ConfigError("rotate_seconds must be 0 (off) or an integer between 600 and 86400")
    vm_size: Dict[str, int] = {}
    for axes in VM_SIZE_KEYS.values():
        for axis, (key, _) in axes.items():
            low, high = VM_SIZE_RANGES[axis]
            if key in data:
                vm_size[key] = _int(data, key, low, low, high)
    cfg = Config(
        owners=_str_list(data, "owners", OWNER_RE),
        repos=_str_list(data, "repos", REPO_RE),
        exclude_repos=_str_list(data, "exclude_repos", REPO_RE),
        max_jobs=_int(data, "max_jobs", 4, 1, 16),
        max_macos=_int(data, "max_macos", MACOS_HARD_MAX, 0, MACOS_HARD_MAX),
        golden=golden,
        gh_cli=str(data.get("gh_cli", "gh")),
        forwarder_gh_config_dir=fwd_dir,
        forwarder_port=_int(data, "forwarder_port", 0, 0, 65535),
        rotate_seconds=rotate,
        vm_size=vm_size,
    )
    if not cfg.owners and not cfg.repos:
        raise ConfigError("nothing to serve: list at least one owner or repo")
    return cfg


def default_config_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".config", "tartci", "owners.toml")


def load_config(path: str) -> Config:
    try:
        import tomllib  # type: ignore[import-not-found]  # 3.11+; tartci_toml_exec provides it
    except ImportError as error:  # pragma: no cover - only under a bare 3.9
        raise ConfigError("reading owners.toml needs Python 3.11+ (run through `tartci owners`)") from error
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError as error:
        raise ConfigError(f"config not found: {path}") from error
    except (OSError, ValueError) as error:
        raise ConfigError(f"cannot read {path}: {error}") from error
    return parse_config(data)


def config_changes(old: Config, new: Config) -> List[str]:
    """The config keys whose values differ between `old` and `new` (VM sizes by their own key),
    in field order. Lists compare as sets, case-insensitively: reordering is not a change."""
    changed: List[str] = []
    for field in dataclasses.fields(Config):
        before, after = getattr(old, field.name), getattr(new, field.name)
        if field.name == "vm_size":
            changed += [key for axes in VM_SIZE_KEYS.values() for key, _ in axes.values()
                        if before.get(key) != after.get(key)]
            continue
        if isinstance(before, list):
            before, after = {str(i).lower() for i in before}, {str(i).lower() for i in after}
        if before != after:
            changed.append(field.name)
    return changed


def configured(cfg: Config, full: str) -> bool:
    """`full` is in what `cfg` asks to serve: its owner is in `owners` or it is in `repos`, and
    it is not excluded. Whether GitHub lets it be served is the Directory's question."""
    lowered = full.lower()
    if lowered in {name.lower() for name in cfg.exclude_repos}:
        return False
    return (lowered.split("/")[0] in {owner.lower() for owner in cfg.owners}
            or lowered in {name.lower() for name in cfg.repos})


# ------------------------------------------------------------------ GitHub client


class GhError(Exception):
    def __init__(self, message: str, status: Optional[int] = None,
                 rate_limited: bool = False, retry_after: float = 0.0, permanent: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.rate_limited = rate_limited
        self.retry_after = retry_after
        # our own verdict that retrying cannot help (a personal account, an unknown owner type...),
        # though GitHub gave no 4xx for it
        self.permanent = permanent


@dataclasses.dataclass
class Response:
    status: int
    headers: Dict[str, str]
    body: Any
    from_cache: bool = False


@dataclasses.dataclass
class RateState:
    remaining: Optional[int] = None
    limit: Optional[int] = None
    reset: Optional[float] = None

    def headroom(self) -> Optional[float]:
        if self.remaining is None or not self.limit:
            return None
        return self.remaining / float(self.limit)

    def floor(self) -> int:
        return max(25, int((self.limit or 0) * RATE_FLOOR_FRACTION))


_SPLIT = re.compile(r"\r?\n\r?\n")


def parse_gh_i(output: str) -> Tuple[int, Dict[str, str], str]:
    """Split `gh api -i` output into (status, lower-cased headers, body)."""
    pieces = _SPLIT.split(output, maxsplit=1)
    head = pieces[0]
    body = pieces[1] if len(pieces) > 1 else ""
    lines = head.splitlines()
    status = 0
    if lines:
        parts = lines[0].split()
        if len(parts) >= 2 and parts[1].isdigit():
            status = int(parts[1])
    headers: Dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
    return status, headers, body


class GhClient:
    """`gh api` with conditional requests, rate tracking and a floor.

    The token never leaves `gh`; nothing here prints a header or body other than
    GitHub's own `message` on failure."""

    def __init__(self, gh_cli: str = "gh", timeout: float = 60.0,
                 run: Callable[..., Any] = subprocess.run,
                 clock: Callable[[], float] = time.time,
                 env: Optional[Dict[str, str]] = None) -> None:
        self.gh_cli = gh_cli
        self.timeout = timeout
        self.env = env  # None: inherit ours; the dispatcher passes gh_env() (no tokens, as the children)
        self._run = run
        self._clock = clock
        self._lock = threading.Lock()
        self._etags: Dict[str, Tuple[str, Any]] = {}
        self._blocked_until = 0.0  # GitHub told us to wait (Retry-After / reset)
        self.rate = RateState()
        self.requests = 0
        self.not_modified = 0

    # Fakes override only this.
    def get(self, path: str, conditional: bool = False) -> Response:
        floor_wait = 0.0
        with self._lock:
            now = self._clock()
            if (self.rate.remaining is not None and self.rate.limit
                    and self.rate.remaining <= self.rate.floor()
                    and (self.rate.reset or 0) > now):
                floor_wait = max(0.0, (self.rate.reset or now) - now)
            floor_wait = max(floor_wait, self._blocked_until - now)
            known = self._etags.get(path) if conditional else None
        if floor_wait > 0:
            raise GhError("GitHub asked us to wait (or the allowance is nearly spent); not calling it",
                          status=403, rate_limited=True, retry_after=min(floor_wait, MAX_RATE_WAIT_SECONDS))
        argv = [self.gh_cli, "api", "-i", path]
        if known:
            argv += ["-H", f"If-None-Match: {known[0]}"]
        try:
            extra = {} if self.env is None else {"env": self.env}
            proc = self._run(argv, capture_output=True, text=True, timeout=self.timeout, **extra)
        except subprocess.TimeoutExpired as error:
            raise GhError(f"gh api timed out after {self.timeout:.0f}s ({path})") from error
        except OSError as error:
            raise GhError(f"cannot run {self.gh_cli}: {error}") from error
        status, headers, body = parse_gh_i(proc.stdout or "")
        with self._lock:
            self.requests += 1
            self._note_rate(headers)
        if status == 304 and known:
            with self._lock:
                self.not_modified += 1
            return Response(200, headers, known[1], from_cache=True)
        if status == 0:
            detail = (proc.stderr or "").strip().splitlines()[-1:] or ["no response"]
            raise GhError(f"gh api failed ({path}): {detail[0][:200]}")
        try:
            payload = json.loads(body) if body.strip() else None
        except ValueError:
            payload = None
        if status >= 400:
            message = payload.get("message", "") if isinstance(payload, dict) else ""
            lowered = message.lower()
            limited = status in (403, 429) and (
                "rate limit" in lowered or headers.get("x-ratelimit-remaining") == "0"
                or "retry-after" in headers)
            wait = 0.0
            if limited:
                now = self._clock()
                wait = _float(headers.get("retry-after"), 0.0)
                reset = _float(headers.get("x-ratelimit-reset"), 0.0)
                if wait <= 0 and headers.get("x-ratelimit-remaining") == "0" and reset > now:
                    wait = reset - now
                wait = min(wait if wait > 0 else 60.0, MAX_RATE_WAIT_SECONDS)
                with self._lock:
                    self._blocked_until = max(self._blocked_until, now + wait)
            raise GhError(f"HTTP {status} on {path}: {message[:200]}", status=status,
                          rate_limited=limited, retry_after=wait)
        if conditional and "etag" in headers:
            with self._lock:
                if len(self._etags) > 4096:
                    self._etags.clear()
                self._etags[path] = (headers["etag"], payload)
        return Response(status, headers, payload)

    def _note_rate(self, headers: Dict[str, str]) -> None:
        remaining = headers.get("x-ratelimit-remaining")
        limit = headers.get("x-ratelimit-limit")
        reset = headers.get("x-ratelimit-reset")
        resource = headers.get("x-ratelimit-resource", "core")
        if resource != "core":
            return
        if remaining is not None and remaining.isdigit():
            self.rate.remaining = int(remaining)
        if limit is not None and limit.isdigit():
            self.rate.limit = int(limit)
        if reset is not None and reset.isdigit():
            self.rate.reset = float(reset)

    def pages(self, path: str, key: Optional[str] = None, max_pages: int = 30) -> List[Any]:
        """Every item of a paginated listing (unconditional: used at discovery rate)."""
        items: List[Any] = []
        sep = "&" if "?" in path else "?"
        for page in range(1, max_pages + 1):
            body = self.get(f"{path}{sep}per_page=100&page={page}").body
            chunk = body.get(key, []) if key and isinstance(body, dict) else body
            if not isinstance(chunk, list):
                raise GhError(f"unexpected listing shape for {path}")
            items.extend(chunk)
            if len(chunk) < 100:
                return items
        raise GhError(f"listing {path} exceeds {max_pages} pages", permanent=True)


def _float(value: Optional[str], default: float) -> float:
    try:
        return float(value) if value is not None else default
    except ValueError:
        return default


# ------------------------------------------------------------------ repositories


@dataclasses.dataclass(frozen=True)
class Repo:
    full_name: str
    owner: str


@dataclasses.dataclass
class RepoSet:
    served: Dict[str, Repo] = dataclasses.field(default_factory=dict)
    refused: Dict[str, str] = dataclasses.field(default_factory=dict)  # full name -> reason
    refused_security: set = dataclasses.field(default_factory=set)  # keys of `refused` that are security refusals
    errors: Dict[str, str] = dataclasses.field(default_factory=dict)  # owner/repo -> listing error
    rate_limited: set = dataclasses.field(default_factory=set)  # keys of `errors` caused by a rate limit
    # keys of `errors` that may clear by themselves (no answer, a 5xx, a rate limit); the others
    # (a 4xx such as a 403 for SAML SSO, a personal account) are retried far less often
    transient: set = dataclasses.field(default_factory=set)
    unauthorized: set = dataclasses.field(default_factory=set)  # keys of `errors` that were a 401
    retry_after: float = 0.0  # the longest wait GitHub asked for during this listing
    fetched_at: float = 0.0


def refusal(repo: Dict[str, Any], need_admin: bool = True) -> Optional[Tuple[str, bool]]:
    """(why a repository is not served, whether that is a SECURITY refusal), or None.
    `visibility == "private"` is the test, not the `private` flag, which is also true
    for internal repositories. Only "not private" is a security matter: runners still
    waiting for the repository must be stopped at once, because the repository may now
    run untrusted code. Archived, disabled and lost admin rights only mean it should
    not get new runners; the waiting ones expire on their own."""
    visibility = str(repo.get("visibility") or ("private" if repo.get("private") is True else "public"))
    if visibility != "private":
        return f"not private (visibility={visibility})", True
    if repo.get("archived"):
        return "archived", False
    if repo.get("disabled"):
        return "disabled", False
    if need_admin:
        permissions = repo.get("permissions")
        if not isinstance(permissions, dict) or permissions.get("admin") is not True:
            return "no admin rights (cannot mint a JIT runner config)", False
    return None


def refusal_reason(repo: Dict[str, Any], need_admin: bool = True) -> Optional[str]:
    found = refusal(repo, need_admin)
    return found[0] if found else None


def _transient(error: GhError) -> bool:
    """A failure that says nothing about the repository itself: rate limit, outage, timeout."""
    if error.permanent:
        return False
    return error.rate_limited or error.status is None or error.status == 0 or error.status >= 500


class Directory:
    """The served repository set: private, non-archived repositories of the
    configured owners plus explicit extras, minus exclusions."""

    def __init__(self, client: Any, cfg: Config) -> None:
        self.client = client
        self.cfg = cfg
        self.current = RepoSet()

    def _owner_repos(self, owner: str) -> List[Dict[str, Any]]:
        """The private repositories of an organization. A personal account in `owners` is never
        listed (its repositories are registered one by one in `repos`, one forwarder each):
        `check_owner_types` refuses it at startup, this catches a late answer."""
        info = self.client.get(f"users/{owner}").body
        kind = info.get("type") if isinstance(info, dict) else None
        if kind == "Organization":
            return self.client.pages(f"orgs/{owner}/repos?type=private")
        if kind == "User":
            raise GhError(f"{owner} is a personal account: list its private repositories in `repos` "
                          "instead (one forwarder each)", permanent=True)
        raise GhError(f"unknown owner type for {owner}", permanent=True)

    def _fork_setting_ok(self, full: str) -> Optional[str]:
        """None when "Run workflows from fork pull requests" is off, else why not.
        Raises GhError when the setting cannot be read. (This endpoint was verified
        live to answer 200 for a personal private repository, so a 403/404 here means
        a real access problem, not "personal repositories have no such setting".)"""
        body = self.client.get(f"repos/{full}/actions/permissions/fork-pr-workflows-private-repos").body
        if not isinstance(body, dict) or body.get("run_workflows_from_fork_pull_requests") is not False:
            return "\"Run workflows from fork pull requests\" is on (or unreadable)"
        return None

    @staticmethod
    def _note_error(new: RepoSet, key: str, error: GhError) -> None:
        new.errors[key] = str(error)
        if _transient(error):
            new.transient.add(key)
        if error.status == 401:
            new.unauthorized.add(key)
        if error.rate_limited:
            new.rate_limited.add(key)
            new.retry_after = max(new.retry_after, error.retry_after or 60.0)

    def drop(self, full: str, reason: str, security: bool = True) -> None:
        """Stop serving `full` until the next discovery re-checks it. `security` says
        the reason is one that must also stop its waiting runners (the default: an
        unknown reason is treated as one)."""
        self.current.served.pop(full, None)
        self.current.refused[full] = reason
        (self.current.refused_security.add if security else self.current.refused_security.discard)(full)

    def refresh(self, only: Optional[Iterable[str]] = None) -> RepoSet:
        """Re-list everything, or with `only` just those owners and repositories (the keys of a
        failed listing's `errors`, a repository that answered 404): everything else is kept as
        it was. An owner whose listing fails keeps its previous entries (visibility is rechecked
        on every scan anyway) and is named in `errors`; it is never treated as an empty owner."""
        previous = self.current
        new = RepoSet(fetched_at=time.time())
        excluded = {name.lower() for name in self.cfg.exclude_repos}
        candidates: Dict[str, Dict[str, Any]] = {}
        owners, singles = list(self.cfg.owners), list(self.cfg.repos)
        if only is not None:
            scope = {str(key).lower() for key in only}
            owners = [owner for owner in owners if owner.lower() in scope]
            listed = {owner.lower() for owner in owners}
            singles = sorted({str(key) for key in only if "/" in str(key)}
                             | {full for full in singles if full.split("/")[0].lower() in listed})

            def kept(name: str) -> bool:
                return name.lower() not in scope and name.split("/")[0].lower() not in listed

            new.served = {full: repo for full, repo in previous.served.items() if kept(full)}
            new.refused = {full: why for full, why in previous.refused.items() if kept(full)}
            new.refused_security = {full for full in previous.refused_security if kept(full)}
            for key, error in previous.errors.items():
                if kept(key):
                    new.errors[key] = error
                    for mine, theirs in ((new.rate_limited, previous.rate_limited),
                                         (new.transient, previous.transient),
                                         (new.unauthorized, previous.unauthorized)):
                        if key in theirs:
                            mine.add(key)
        for owner in owners:
            try:
                for item in self._owner_repos(owner):
                    candidates[str(item.get("full_name", "")).lower()] = item
            except GhError as error:
                self._note_error(new, owner, error)
                for full, repo in previous.served.items():
                    if repo.owner.lower() == owner.lower():
                        new.served[full] = repo
        for full in singles:
            if full.lower() in candidates:
                continue
            try:
                body = self.client.get(f"repos/{full}").body
            except GhError as error:
                if _transient(error):
                    self._note_error(new, full, error)
                    if full in previous.served:  # a blip never unserves a repository
                        new.served[full] = previous.served[full]
                        continue
                new.refused[full] = f"cannot read repository ({error})"
                continue
            candidates[full.lower()] = body if isinstance(body, dict) else {}
        for key, item in sorted(candidates.items()):
            full = str(item.get("full_name") or key)
            if key in excluded:
                continue
            found = refusal(item)
            reason, security = found if found else (None, False)
            if reason is None:
                try:
                    reason = self._fork_setting_ok(full)
                    security = reason is not None  # on, or unreadable-as-on: fork runs may reach a runner
                except GhError as error:
                    if _transient(error):
                        self._note_error(new, full, error)
                        if full in previous.served:  # keep serving; read the setting again next time
                            new.served[full] = previous.served[full]
                            continue
                    reason = f"cannot read the fork-pull-request setting ({error})"
                    security = False  # a 403/404 reading it is an access problem, not evidence it is on
            if reason is not None:
                new.refused[full] = reason
                if security:
                    new.refused_security.add(full)
                new.served.pop(full, None)
                continue
            new.served[full] = Repo(full, str(full.split("/")[0]))
        self.current = new
        return new


# ----------------------------------------------------------------------- scanning


@dataclasses.dataclass(frozen=True)
class QueuedJob:
    repo: str
    run_id: int
    job_id: int
    name: str
    labels: Tuple[str, ...]
    lane: Optional[str]
    created_at: str
    url: str = ""


@dataclasses.dataclass
class RepoScan:
    repo: str
    jobs: List[QueuedJob] = dataclasses.field(default_factory=list)  # served: one lane each
    skipped: List[QueuedJob] = dataclasses.field(default_factory=list)  # queued, labels not served
    error: Optional[str] = None  # a failed scan is an error, never "0 queued"
    status: Optional[int] = None  # the HTTP status of `error` (None: no HTTP answer, or not a GitHub error)
    rate_limited: bool = False  # `error` is a GitHub rate limit, not unreachability
    retry_after: float = 0.0  # seconds GitHub asked us to wait
    dropped: Optional[str] = None  # repository no longer eligible (turned public, fork-headed run, archived...)
    dropped_security: bool = False  # ...and it is a security matter: stop its waiting runners now
    # A fork-headed run: the runner registrations its jobs were given to (any may be a child
    # of ours that already took a fork job), or `fork_jobs_unreadable` when they could not be read.
    fork_runners: List[str] = dataclasses.field(default_factory=list)
    fork_jobs_unreadable: bool = False
    # A fork-run job that is in_progress but names no runner yet (GitHub fills `runner_name` a
    # moment after it assigns): it may be on ANY child, so every child of the repository stops.
    fork_unknown_runner: bool = False
    # A fork-run job still queued (no runner yet): it may be taken at any moment. Informational;
    # the guard re-reads it every cycle for as long as the repository has children.
    fork_pending: bool = False
    runs_checked: bool = False  # the repository's runs were read for a fork head (the guard has run)


MAX_FORK_RUNS_READ = 10  # fork-headed runs whose jobs are read; beyond that, fail safe


class Scanner:
    """Per-repository scan following scripts/queue_scan.py's rules: runs that are
    pending, queued or in_progress; the queued jobs inside them."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self._small_pages: set = set()
        self._clean_jobs: Dict[Tuple[str, int], Tuple[str, List[Dict[str, Any]]]] = {}
        self._lock = threading.Lock()

    def _runs(self, full: str) -> List[Dict[str, Any]]:
        """Every run of the newest page, whatever its status (the caller serves the
        active ones but checks all of them for a fork head). A full page can bury an
        old active run, so each non-terminal status is also asked for directly."""
        base = f"repos/{full}/actions/runs?per_page={RUNS_PER_PAGE}"
        body = self.client.get(base, conditional=True).body
        runs = body.get("workflow_runs", []) if isinstance(body, dict) else None
        if not isinstance(runs, list):
            raise GhError(f"workflow_runs is not a list for {full}")
        found: Dict[int, Dict[str, Any]] = {}
        loose: List[Dict[str, Any]] = []
        for run in runs:
            if isinstance(run, dict):
                (found.__setitem__(run["id"], run) if isinstance(run.get("id"), int) else loose.append(run))
        if len(runs) < RUNS_PER_PAGE:
            return list(found.values()) + loose
        for status in GUARD_STATUSES:
            page = self.client.get(f"{base}&status={status}", conditional=True).body
            for run in (page.get("workflow_runs", []) if isinstance(page, dict) else []):
                if isinstance(run, dict) and isinstance(run.get("id"), int):
                    found[run["id"]] = run
        return list(found.values()) + loose

    def _list_jobs(self, full: str, run_id: int) -> List[Dict[str, Any]]:
        """Every job of a run's latest attempt, read fresh (never from the cache)."""
        key = (full, run_id)
        with self._lock:
            small = key in self._small_pages
        if not small:
            try:
                return self._job_pages(full, run_id, 100)
            except GhError as error:
                if error.status != 502 or error.rate_limited:
                    raise
        # Large responses can time out at GitHub. Restart at page one so the
        # changed page boundaries cannot skip or duplicate jobs.
        try:
            jobs = self._job_pages(full, run_id, 30)
        except GhError as error:
            if error.status == 404:
                raise GhError(f"job listing disappeared during fallback for run {run_id}: {error}") from error
            raise
        with self._lock:
            self._small_pages.add(key)
        return jobs

    def _job_pages(self, full: str, run_id: int, size: int) -> List[Dict[str, Any]]:
        jobs: List[Dict[str, Any]] = []
        for page in range(1, 300 // size + 1):
            body = self.client.get(
                f"repos/{full}/actions/runs/{run_id}/jobs?filter=latest&per_page={size}&page={page}").body
            chunk = body.get("jobs") if isinstance(body, dict) else None
            if not isinstance(chunk, list):
                raise GhError(f"jobs is not a list for run {run_id}")
            jobs.extend(j for j in chunk if isinstance(j, dict))
            if len(chunk) < size:
                break
        return jobs

    def forget(self, full: str) -> None:
        """Drop the repository's cached job lists, so its next scan reads every run's jobs fresh
        (a hinted job's recheck: a run's job list can trail the event as its runs listing does)."""
        with self._lock:
            for key in [k for k in self._clean_jobs if k[0] == full]:
                del self._clean_jobs[key]

    def _prune(self, full: str, active: set) -> None:
        """Forget cached job lists of runs that are no longer active."""
        with self._lock:
            self._small_pages = {k for k in self._small_pages if k[0] != full or k[1] in active}
            for key in [k for k in self._clean_jobs if k[0] == full and k[1] not in active]:
                del self._clean_jobs[key]
            if len(self._clean_jobs) > 4096:
                self._clean_jobs.clear()

    def _jobs(self, full: str, run: Dict[str, Any]) -> List[Dict[str, Any]]:
        run_id = int(run["id"])
        stamp = f"{run.get('updated_at')}|{run.get('status')}|{run.get('run_attempt')}"
        with self._lock:
            cached = self._clean_jobs.get((full, run_id))
        if cached and cached[0] == stamp:
            return cached[1]
        jobs = self._list_jobs(full, run_id)
        # Only a run with nothing waiting is safe to reuse: a queued job's status
        # must be read fresh every scan. An active run that lists no job at all is
        # GitHub's job list trailing the run, not a run with nothing to serve.
        if jobs and not any(str(j.get("status", "")).lower() in ("queued", "waiting", "pending") for j in jobs):
            with self._lock:
                self._clean_jobs[(full, run_id)] = (stamp, jobs)
        return jobs

    def _read_fork_runners(self, full: str, fork_runs: List[Dict[str, Any]], result: RepoScan) -> None:
        """Which runners were given the jobs of fork-headed runs. Fails safe: when any
        listing fails (or there are too many runs to read), `fork_jobs_unreadable` makes
        the dispatcher stop EVERY child of the repository, assigned or not."""
        if len(fork_runs) > MAX_FORK_RUNS_READ:
            result.fork_jobs_unreadable = True
            return
        for run in fork_runs:
            try:
                jobs = self._list_jobs(full, int(run["id"]))
            except (GhError, KeyError, TypeError, ValueError):
                result.fork_jobs_unreadable = True
                return
            for job in jobs:
                runner = str(job.get("runner_name") or "").strip()
                if runner:
                    if runner not in result.fork_runners:
                        result.fork_runners.append(runner)
                    continue
                status = str(job.get("status", "")).lower()
                if status == "in_progress":
                    result.fork_unknown_runner = True  # running somewhere we cannot name
                elif status in ("queued", "waiting", "pending"):
                    result.fork_pending = True  # not taken yet: read again next cycle

    def _check_runs(self, full: str, result: RepoScan) -> Optional[List[Dict[str, Any]]]:
        """The fork-head guard, shared by `scan_repo` and `guard_repo`: read the repository's
        runs and look for one that is public or comes from a fork. Fills `result` (dropped,
        fork_*) and returns None when there is such a run; otherwise the runs to serve."""
        all_runs = self._runs(full)
        result.runs_checked = True
        runs = [r for r in all_runs if r.get("status") in RUN_STATUSES]
        self._prune(full, {int(r["id"]) for r in runs if isinstance(r.get("id"), int)})
        fork_runs: List[Dict[str, Any]] = []
        public = False
        for run in all_runs:
            if run.get("status") == "completed":
                continue  # inert; a re-run flips the status back and is checked then
            repository = run.get("repository") or {}
            head = run.get("head_repository") or {}
            if repository.get("private") is False:
                public = True  # keep looking: a public repository is exactly where fork runs land
            head_name = str(head.get("full_name", "")).lower()
            if not head_name or head_name != str(repository.get("full_name", full)).lower():
                fork_runs.append(run)
        if public and not fork_runs:
            result.dropped, result.dropped_security = "run reports a public repository", True
            result.jobs, result.skipped = [], []
            return None
        if fork_runs:
            # A fork-headed (or head-less) run is only possible while "Run workflows
            # from fork pull requests" is on, and GitHub gives any matching queued job
            # to any runner of the repository, so a runner started for another job
            # could take it, and one that is already busy may have. Refuse the repository
            # (do not just skip the run), and find which runners hold its jobs.
            result.dropped = (f"run {fork_runs[0].get('id')} comes from a fork or an unknown head repository "
                              "(the fork-pull-request setting is on)")
            result.dropped_security = True
            result.jobs, result.skipped = [], []
            self._read_fork_runners(full, fork_runs, result)
            return None
        return runs

    def guard_repo(self, full: str) -> RepoScan:
        """The fork-head guard alone, for a repository that is NOT served but still has
        children (refused or dropped for any reason, children not yet gone). No jobs are
        listed and nothing is ever started. `dropped_security` means evidence exists NOW
        that the repository is public or has a fork-headed run; `fork_runners` and friends
        say which children hold such a job."""
        result = RepoScan(full)
        try:
            meta = self.client.get(f"repos/{full}", conditional=True).body
            found = refusal(meta if isinstance(meta, dict) else {}, need_admin=False)
            if found is not None and found[1]:
                result.dropped, result.dropped_security = found
            self._check_runs(full, result)  # a fork run's reason replaces the visibility one
        except GhError as error:
            result.error = str(error)
            result.status = error.status
            result.rate_limited = error.rate_limited
            result.retry_after = error.retry_after
        except Exception as error:
            result.error = f"{type(error).__name__}: {error}"
        return result

    def scan_repo(self, full: str) -> RepoScan:
        result = RepoScan(full)
        try:
            # Visibility is rechecked on every scan (a conditional GET is a free 304
            # when nothing changed): a repository that turned public is dropped now.
            meta = self.client.get(f"repos/{full}", conditional=True).body
            found = refusal(meta if isinstance(meta, dict) else {}, need_admin=False)
            if found is not None:
                result.dropped, result.dropped_security = found
                return result
            runs = self._check_runs(full, result)
            if runs is None:
                return result
            for run in runs:
                try:
                    run_jobs = self._jobs(full, run)
                except GhError as error:
                    if error.status == 404:
                        continue  # the run was deleted after the runs were listed: it has nothing queued
                    raise
                for job in run_jobs:
                    if str(job.get("status", "")).lower() != "queued":
                        continue
                    labels = tuple(str(label).lower() for label in (job.get("labels") or []) if str(label))
                    queued = QueuedJob(
                        repo=full, run_id=int(run["id"]), job_id=int(job.get("id") or 0),
                        name=str(job.get("name", "")), labels=labels, lane=lane_for_labels(labels),
                        created_at=str(job.get("created_at") or run.get("created_at") or ""),
                        url=str(job.get("html_url", "")))
                    (result.jobs if queued.lane else result.skipped).append(queued)
        except GhError as error:
            result.error = str(error)
            result.status = error.status
            result.rate_limited = error.rate_limited
            result.retry_after = error.retry_after
            result.jobs, result.skipped = [], []
        except Exception as error:  # a scan that cannot be read is an error, never "0 queued"
            result.error = f"{type(error).__name__}: {error}"
            result.jobs, result.skipped = [], []
        return result


def scan_all(scanner: Scanner, repos: Sequence[str], workers: int = 8,
             scan: Optional[Callable[[str], RepoScan]] = None) -> Dict[str, RepoScan]:
    """`scan` (default `scanner.scan_repo`) over every repository; `scanner.guard_repo`
    for the repositories that are no longer served."""
    scan = scan or scanner.scan_repo
    if workers <= 1 or len(repos) <= 1:
        return {full: scan(full) for full in repos}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(zip(repos, pool.map(scan, repos)))


# -------------------------------------------------------------- host admission gates


def pool_admission_open(tartci_root: str, run: Callable[..., Any] = subprocess.run) -> bool:
    """tartci's own two gates, sourced from providers/common/pool.lib.sh: pool
    participation/state, and the transition lock. Fail closed on any error."""
    script = ('source "$1/providers/common/pool.lib.sh" && '
              "tartci_pool_admission_open && tartci_pool_lock_absent")
    try:
        proc = run(["bash", "-c", script, "owners-admission", tartci_root],
                   capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


# ------------------------------------------------------------------------ children

TERMINAL_STATE_FILE = ".state.json"
CHILD_META = "owners-child.json"  # written at spawn into the child's state dir (identity, slot, token)
CHILD_PREFIX = "tartci-owners-"
LANE_LETTER = {"macos-a64": "m", "linux-a64": "a", "linux-x64": "x"}
LETTER_LANE = {letter: label for label, letter in LANE_LETTER.items()}

# What a child inherits from the operator's environment is an ALLOWLIST. The lanes
# read dozens of TARTCI_*/PULP_* variables that change which jobs they serve, which
# host paths they mount into guests, which credentials they use and how they size
# VMs (a stray TARTCI_JIT_GH_CLI, TARTCI_ACTIVE_VM_LEASE_ID, TARTCI_HOST_CI_CACHE...);
# a denylist would miss the next one. The dispatcher sets every variable a child
# needs itself (child_env). Tokens never pass: children authenticate through the
# `gh` login, found via HOME / GH_CONFIG_DIR / XDG_CONFIG_HOME, as the dispatcher
# does. SSH_AUTH_SOCK and proxy settings are deliberately not forwarded.
#
# LANG, LC_* and TZ are deliberately NOT forwarded either. runner.sh records its own
# `supervisor_pid_started_at` from `ps -o lstart=`, which renders through the caller's locale
# and time zone (en_GB: `Sun 22 Nov 20:10:42 2026`, C: `Sun Nov 22 20:10:42 2026`); the
# dispatcher compares that record against its own `ps` (STABLE_TIME_ENV: C, no TZ), so a child
# must render in C too. A child with no locale variables does, exactly like a launchd-started
# lane. Pinning `LC_ALL=C` in the child would also work for `ps`, but the lanes' ssh uses the
# system ssh_config, whose `SendEnv LANG LC_*` (macOS default) would carry it into the guest
# and run every job in the C locale; leaving the variables unset sends nothing.
ENV_ALLOW_NAMES = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TERM",
    "GH_CONFIG_DIR", "XDG_CONFIG_HOME",
    "TARTCI_MACOS_VM_CAP",  # host-wide cap; the dispatcher also honours it
})
FETCHCONTENT_ENV = "PULP_SHARED_FETCHCONTENT_SOURCE_DIR"  # providers/tart-macos/runner.sh
# What `ps -o lstart` is read under (mirrors scripts/leases.py `_STABLE_TIME_ENV`): the C
# locale and the system time zone (TZ unset), which is what a child started this way renders in.
STABLE_TIME_ENV: Dict[str, Optional[str]] = {"LC_ALL": "C", "LANG": "C", "TZ": None}


def scrub_env(base_env: Dict[str, str]) -> Dict[str, str]:
    """Only the allowlisted variables of `base_env`."""
    return {key: value for key, value in base_env.items() if key in ENV_ALLOW_NAMES}


def stable_time_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """`base_env` (default: ours) with the locale and time zone pinned for `ps -o lstart`."""
    env = dict(os.environ if base_env is None else base_env)
    for key, value in STABLE_TIME_ENV.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def gh_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """The environment of the dispatcher's own `gh` calls: the children's (scrub_env), so a
    GH_TOKEN/GITHUB_TOKEN in the operator's shell cannot make discovery work where the
    children, which have no token, would fail to mint a JIT config forever. `gh` finds the
    keyring login through HOME / GH_CONFIG_DIR / XDG_CONFIG_HOME, as it does for them."""
    return scrub_env(dict(os.environ if base_env is None else base_env))


def check_gh_auth(gh_cli: str, env: Dict[str, str],
                  run: Callable[..., Any] = subprocess.run) -> Optional[str]:
    """None when `gh auth status` succeeds under `env` (the scrubbed one), else a one-line
    reason. The children authenticate the same way, so this failing means every JIT mint
    would fail too."""
    try:
        proc = run([gh_cli, "auth", "status"], capture_output=True, text=True, timeout=60, env=env)
    except (OSError, subprocess.SubprocessError) as error:
        return f"cannot run `{gh_cli} auth status`: {error}"
    if proc.returncode == 0:
        return None
    detail = ((proc.stderr or proc.stdout or "").strip().splitlines() or ["no output"])[0][:200]
    return f"`{gh_cli} auth status` failed without GH_TOKEN/GITHUB_TOKEN (rc={proc.returncode}): {detail}"


def child_env(cfg: Config, root: str, lane: Lane, name: str, slot: int,
              base_env: Dict[str, str], home: str) -> Dict[str, str]:
    """Environment for one `tartci serve --once` child: the allowlisted part of
    `base_env` (scrub_env) plus everything the child needs, set here. Unique identity
    per child (name, slot, lane id, state dir); explicit state/cache/log dirs, and a
    pool-owned fetchcontent dir on macOS, so no lane falls back to a host path
    (`$HOME/Library/Caches/Pulp/...`) that it would mount into a guest; the pool's
    one VM key; the VM size owners.toml sets, if any (otherwise the lane sizes the VM),
    as a ceiling whose lease charges only a 1/max_jobs share of the host budget."""
    state_dir = os.path.join(root, "state", name)
    env = scrub_env(base_env)
    env.update({
        "TART_HOME": os.path.join(home, ".tart"),
        "TARTCI_VM_SSH_KEY": os.path.join(home, ".config", "tartci", "owners-vm-ed25519"),
        "TARTCI_RUNNER_NAME": name,
        "TARTCI_RUNNER_SLOT": str(slot),
        "TARTCI_QUEUE_LANE_ID": name,
        "TARTCI_RUNNER_IDLE_TIMEOUT_SECS": "120",
        "TARTCI_STATE_DIR": state_dir,
        "TARTCI_MACOS_STATE_DIR": state_dir,
        "TARTCI_LINUX_STATE_DIR": state_dir,
        "TARTCI_CI_CACHE": os.path.join(root, "cache"),
        "TARTCI_MACOS_LOGS": os.path.join(root, "logs", "macos"),
        "TARTCI_LINUX_LOGS": os.path.join(root, "logs", "linux"),
        "TARTCI_SHARED_QUEUE_CACHE": os.path.join(root, "state", "queue-discovery.json"),
        "TARTCI_GH_CLI": cfg.gh_cli,
        # A VM's size is a ceiling, not a reservation: each lease charges a 1/max_jobs
        # share of the host's non-gate budget, so max_jobs VMs always fit together and
        # max_jobs alone caps concurrency (providers/common/vm-lease.lib.sh).
        "TARTCI_VM_LEASE_SHARE_SLOTS": str(cfg.max_jobs),
    })
    env.update(cfg.vm_env(lane.os))
    if lane.os == "macos":
        env[FETCHCONTENT_ENV] = os.path.join(root, "fetchcontent-src")
    else:
        env["TARTCI_LINUX_ROSETTA"] = "1" if lane.rosetta else "0"
    return env


def child_argv(tartci: str, cfg: Config, lane: Lane, repo: str) -> List[str]:
    return [tartci, "serve", lane.os, "--once", "--repo", repo,
            "--labels", f"{SELF_HOSTED},{lane.label}", "--golden", cfg.golden_for(lane.label)]


def ensure_private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def write_private_json(path: str, data: Any) -> None:
    """Atomic write of a 0600 file (created with that mode: never world-readable)."""
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, sort_keys=True)
    os.replace(tmp, path)


def read_json(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _state_mtime(state_dir: str) -> Optional[float]:
    """The latest mtime of the lane state files in `state_dir`, or None."""
    times = []
    for path in glob.glob(os.path.join(state_dir, "*" + TERMINAL_STATE_FILE)):
        try:
            times.append(os.path.getmtime(path))
        except OSError:
            continue
    return max(times) if times else None


def read_state_dir(state_dir: str) -> Dict[str, Any]:
    """The newest runner state file under a child's own state dir ({} when none)."""
    newest: Tuple[float, Dict[str, Any]] = (-1.0, {})
    for path in glob.glob(os.path.join(state_dir, "*" + TERMINAL_STATE_FILE)):
        try:
            mtime = os.path.getmtime(path)
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and mtime > newest[0]:
            newest = (mtime, data)
    return newest[1]


def process_started_at(pid: Any) -> Optional[str]:
    """When `pid` started, in the form runner.sh records as `supervisor_pid_started_at`
    (`ps -o lstart=`, whitespace-normalised). None when the process is gone or ps
    cannot say: a caller that needs identity must then treat it as unverified."""
    try:
        number = int(pid)
        if number <= 1:
            return None
        out = subprocess.run(["ps", "-p", str(number), "-o", "lstart="], capture_output=True, text=True,
                             timeout=10, env=stable_time_env()).stdout
    except (TypeError, ValueError, OSError, subprocess.SubprocessError):
        return None
    return " ".join(out.split()) or None


_TIME_OF_DAY = re.compile(r"^\d{1,2}:\d{2}:\d{2}$")


def start_key(started_at: str) -> Optional[Tuple[str, str, str]]:
    """(time of day, day of month, year) of an `lstart` string in ANY rendering (`Sun Nov 22
    20:10:42 2026`, `Sun 22 Nov 20:10:42 2026`, ...), or None when it has no such parts. The
    weekday and month names are left out, as they are what the locale changes; two different
    starts of one pid agreeing on all three would have to be a month apart to the second."""
    words = started_at.split()
    clock = [w for w in words if _TIME_OF_DAY.match(w)]
    years = [w for w in words if len(w) == 4 and w.isdigit()]
    days = [w for w in words if 1 <= len(w) <= 2 and w.isdigit()]
    if len(clock) != 1 or len(years) != 1 or len(days) != 1:
        return None
    return clock[0], days[0], years[0]


def same_start(recorded: str, actual: str) -> bool:
    """Whether two `lstart` strings name the same start: equal after whitespace
    normalisation, or equal in `start_key` (a record written under another locale)."""
    recorded, actual = " ".join(recorded.split()), " ".join(actual.split())
    if recorded == actual:
        return True
    key = start_key(recorded)
    return key is not None and key == start_key(actual)


def pid_alive(pid: Any, started_at: str = "", strict: bool = False) -> bool:
    """Whether `pid` is a live process (and, given `started_at`, the one that
    started then). EPERM means it is not ours: dead for our purposes.

    Lenient by default (the reaper): with no start time, or when ps cannot answer,
    a live pid counts as alive, which only ever makes the reaper keep more. `strict`
    (adoption, anything that signals) fails closed: no recorded start time, or no
    ps answer, is "not verified", so False."""
    try:
        number = int(pid)
        if number <= 1:  # 0 and negatives address process groups, 1 is launchd
            return False
        os.kill(number, 0)
    except (TypeError, ValueError, OSError):
        return False
    if not started_at:
        return not strict
    actual = process_started_at(number)
    if actual is None:
        return not strict
    return same_start(started_at, actual)


def _pid_exists(pid: Any) -> bool:
    """Whether `os.kill(pid, 0)` finds a process (EPERM too: it exists, it is merely not
    ours). The conservative reading, for deciding what NOT to delete."""
    try:
        number = int(pid)
        if number <= 1:
            return False
        os.kill(number, 0)
    except PermissionError:
        return True
    except (TypeError, ValueError, OSError):
        return False
    return True


def same_process(pid: Any, started_at: str) -> bool:
    """`pid` is alive AND started at `started_at`: the identity check that must pass
    before the dispatcher adopts, counts or signals a process it did not spawn."""
    return pid_alive(pid, started_at, strict=True)


class AdoptedProc:
    """A child of a previous dispatcher process, found alive at startup. It is not
    our child any more (launchd inherited it), so only its liveness is observable,
    and a pid alone proves nothing: the pid may have been recycled for an unrelated
    process. Every poll and every signal therefore re-verifies pid AND start time;
    a mismatch (or a missing start time) reads as "exited" and is never signalled."""

    def __init__(self, pid: int, pgid: int, started_at: str = "",
                 alive: Callable[[Any, str], bool] = same_process) -> None:
        self.pid = pid
        self.pgid = pgid
        self.started_at = started_at
        self._alive = alive

    def verified(self) -> bool:
        return bool(self.started_at) and self._alive(self.pid, self.started_at)

    def poll(self) -> Optional[int]:
        return None if self.verified() else 0  # exit status unknown: not a refusal


@dataclasses.dataclass
class Child:
    name: str
    lane: Lane
    repo: str
    slot: int
    proc: Any
    state_dir: str
    log_path: str
    started_at: float
    assigned_at: Optional[float] = None
    vm_seen: bool = False
    phase: str = ""
    adopted: bool = False
    terminating: bool = False  # we sent it SIGTERM (repository dropped): its exit is not a denial
    vm: str = ""  # the VM (= GitHub runner registration) name, once the child's state names it
    # the max_jobs it was started with (its TARTCI_VM_LEASE_SHARE_SLOTS: it holds 1/share_slots of
    # the lease budget); 0 when unknown (adopted from an older record): today's max_jobs
    share_slots: int = 0

    @property
    def pair(self) -> Tuple[str, str]:
        return (self.repo, self.lane.label)

    def owns_runner(self, runner_name: str) -> bool:
        """Whether a job's `runner_name` is this child's registration. A runner is
        registered under its VM's name: `linux-ephr-<supervisor pid>-<n>` on Linux,
        `<child name>-<supervisor pid>-<n>` on macOS."""
        runner = str(runner_name or "").strip()
        if not runner:
            return False
        if self.vm and runner == self.vm:
            return True
        return runner.startswith(self.name + "-") or \
            re.fullmatch(rf"linux-ephr-{self.proc.pid}-\d+", runner) is not None

    def covers(self, scan_started: float) -> bool:
        """Whether this child still accounts for one queued job in a scan that began
        at `scan_started`: until it is assigned a job, and for a short lag after (the
        job list can trail the runner's own state)."""
        if self.terminating:
            return False
        return self.assigned_at is None or self.assigned_at >= scan_started - ASSIGN_LAG_SECONDS


def denial_delay(count: int) -> float:
    return float(min(300, 15 * (2 ** max(0, count - 1))))


class Scheduler:
    def __init__(self, cfg: Config, root: str, tartci_root: str, *,
                 spawn: Callable[[List[str], Dict[str, str], str], Any],
                 admission: Callable[[], bool],
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 home: str = os.path.expanduser("~"),
                 base_env: Optional[Dict[str, str]] = None,
                 identify: Callable[[Any], Optional[str]] = process_started_at) -> None:
        self.cfg = cfg
        self.root = root
        self.tartci = os.path.join(tartci_root, "tartci")
        self.spawn = spawn
        self.identify = identify  # pid -> start time: the identity recorded at spawn
        self.admission = admission
        self.clock = clock
        self.sleep = sleep
        self.home = home
        self.base_env = dict(os.environ if base_env is None else base_env)
        self.children: Dict[str, Child] = {}
        self.stopping = False
        self.terminated = False  # terminate_all() has signalled every child
        self.refusals: Dict[Tuple[str, str], int] = collections.defaultdict(int)
        self.backoff_until: Dict[Tuple[str, str], float] = {}
        self.admission_closed = False  # the last plan found tartci's admission closed
        self._counter = 0
        self.macos_cap = self._macos_cap(cfg)

    def _macos_cap(self, cfg: Config) -> int:
        """`max_macos`, lowered (never raised) by TARTCI_MACOS_VM_CAP, within the hard maximum."""
        macos_cap = cfg.max_macos
        try:
            macos_cap = min(macos_cap, int(self.base_env.get("TARTCI_MACOS_VM_CAP", macos_cap)))
        except ValueError:
            pass
        return max(0, min(macos_cap, MACOS_HARD_MAX))

    def load(self) -> float:
        """The children, in today's slots. Each child holds 1/share_slots of the lease budget, so one
        started when max_jobs was N fills max_jobs/N of today's slots: after a reload raises
        max_jobs, a new child (charged at the new, smaller share) starts only as the older ones
        free their larger shares, and the lease budget is never over-committed."""
        return sum(self.cfg.max_jobs / float(child.share_slots or self.cfg.max_jobs)
                   for child in self.children.values())

    def has_room(self) -> bool:
        return self.load() + 1 <= self.cfg.max_jobs + SHARE_EPSILON

    def reconfigure(self, cfg: Config) -> None:
        """A reloaded config: caps, goldens and VM sizes apply to the children started from now
        on. Running children keep what they were started with; lowered caps only stop new starts."""
        self.cfg = cfg
        self.macos_cap = self._macos_cap(cfg)

    # -- identity
    def _free_slot(self) -> int:
        used = {child.slot for child in self.children.values()}
        return next(n for n in range(1, 100) if n not in used)

    def _new_name(self, lane: Lane) -> str:
        while True:
            self._counter += 1
            name = f"{CHILD_PREFIX}{LANE_LETTER[lane.label]}{int(self.clock()) % 100000:05d}{self._counter}"
            if name not in self.children and not os.path.exists(os.path.join(self.root, "state", name)):
                return name

    # -- planning
    def plan(self, jobs: Sequence[QueuedJob], scan_started: float) -> List[Tuple[str, str]]:
        """(repo, lane) for each child to start now, oldest queued job first.

        D3: a child is started for a (repo, lane) only while queued jobs outnumber
        that pair's children that are not yet assigned a job. Caps and denial
        backoff apply here; tartci's admission, lease store and macOS cap stay
        authoritative inside each child."""
        if self.stopping or not jobs:
            return []
        if not self.admission():
            self.admission_closed = True
            return []
        self.admission_closed = False
        by_pair: Dict[Tuple[str, str], List[QueuedJob]] = collections.defaultdict(list)
        for job in jobs:
            if job.lane:
                by_pair[(job.repo, job.lane)].append(job)
        covering: Dict[Tuple[str, str], int] = collections.Counter()
        for child in self.children.values():
            if child.covers(scan_started):
                covering[child.pair] += 1
        needs: List[Tuple[str, int, Tuple[str, str]]] = []
        for pair, group in by_pair.items():
            group.sort(key=lambda j: (j.created_at, j.job_id))
            for job in group[covering[pair]:]:
                needs.append((job.created_at, job.job_id, pair))
        needs.sort()
        total = self.load()
        macos = sum(1 for c in self.children.values() if c.lane.os == "macos")
        now = self.clock()
        starts: List[Tuple[str, str]] = []
        for _, _, (repo, lane_label) in needs:
            if total + 1 > self.cfg.max_jobs + SHARE_EPSILON:
                break
            lane = LANES[lane_label]
            if lane.os == "macos" and macos >= self.macos_cap:
                continue
            if self.backoff_until.get((repo, lane_label), 0.0) > now:
                continue
            starts.append((repo, lane_label))
            total += 1
            macos += 1 if lane.os == "macos" else 0
        return starts

    # -- lifecycle
    def start(self, repo: str, lane_label: str) -> Child:
        lane = LANES[lane_label]
        name = self._new_name(lane)
        slot = self._free_slot()
        env = child_env(self.cfg, self.root, lane, name, slot, self.base_env, self.home)
        state_dir = env["TARTCI_STATE_DIR"]
        log_dir = os.path.join(self.root, "logs", "children")
        log_path = os.path.join(log_dir, f"{name}.log")
        now = self.clock()
        try:
            os.makedirs(state_dir, mode=0o700, exist_ok=True)
            os.makedirs(log_dir, mode=0o700, exist_ok=True)
            if FETCHCONTENT_ENV in env:  # a dir the pool owns, so the lane never mounts a host one
                ensure_private_dir(env[FETCHCONTENT_ENV])
            # Identity first, so a child that outlives this process can be adopted:
            # lane, repo, slot and a pool-unique token that the leftover reaper checks.
            meta: Dict[str, Any] = {"name": name, "lane": lane_label, "repo": repo, "slot": slot,
                                    "token": secrets.token_hex(12), "spawned_at": now,
                                    "dispatcher_pid": os.getpid(), "log": log_path,
                                    "share_slots": self.cfg.max_jobs}
            write_private_json(os.path.join(state_dir, CHILD_META), meta)
            try:
                proc = self.spawn(child_argv(self.tartci, self.cfg, lane, repo), env, log_path)
            except OSError as exc:
                record_spawn("child", exc)
                raise
            record_spawn("child")
            meta["pid"] = getattr(proc, "pid", 0)
            # Record the pid at once, so a crash before the start time is known leaves a
            # live child the reaper keeps (it never deletes a dir whose pid is alive).
            write_private_json(os.path.join(state_dir, CHILD_META), meta)
            # A pid alone is not an identity (pids are recycled, and runner.sh deletes its
            # state file on exit): record when the process started, and adopt only a
            # process that still matches. No start time recorded means never adopted.
            started = self.identify(meta["pid"])
            if started:
                meta["pid_started"] = started
            write_private_json(os.path.join(state_dir, CHILD_META), meta)
        except BaseException:
            shutil.rmtree(state_dir, ignore_errors=True)
            raise
        child = Child(name, lane, repo, slot, proc, state_dir, log_path, now, share_slots=self.cfg.max_jobs)
        self.children[name] = child
        return child

    def note_start_failure(self, repo: str, lane_label: str) -> None:
        """A child could not even be spawned (EMFILE, no such file...): back the pair off."""
        pair = (repo, lane_label)
        self.refusals[pair] += 1
        self.backoff_until[pair] = self.clock() + denial_delay(self.refusals[pair])

    def refresh(self, child: Child) -> None:
        """Learn the child's phase, VM and assignment from its own state dir."""
        state = read_state_dir(child.state_dir)
        if state:
            child.phase = str(state.get("phase", ""))
            if state.get("vm"):
                child.vm_seen = True
                child.vm = str(state["vm"])
            if child.phase == "job-running" and child.assigned_at is None:
                child.assigned_at = self.clock()

    def observe(self) -> List[Tuple[Child, int]]:
        """Poll children: learn assignment and VM state, collect exits."""
        finished: List[Tuple[Child, int]] = []
        for name in list(self.children):
            child = self.children[name]
            self.refresh(child)
            code = child.proc.poll()
            if code is not None:
                finished.append((child, int(code)))
                del self.children[name]
                self._mark_ended(child, int(code))
                self._account_exit(child, int(code))
        return finished

    def _mark_ended(self, child: Child, code: int) -> None:
        """Retire the child's identity record: the dir stays (retention removes it), but
        with no pid it can never be adopted, nor its pid mistaken for a live child."""
        path = os.path.join(child.state_dir, CHILD_META)
        meta = read_json(path)
        if not isinstance(meta, dict):
            return
        meta.pop("pid", None)
        meta.pop("pid_started", None)
        # `clean`: this exit cannot have left a registration, so a restart need not reap for it.
        # An adopted child's exit status cannot be read (AdoptedProc.poll reports 0): rc unknown.
        meta.update({"ended": True, "ended_at": self.clock(), "rc": None if child.adopted else code,
                     "clean": leaves_no_registration(child, code)})
        try:
            write_private_json(path, meta)
        except OSError:
            pass

    def _account_exit(self, child: Child, code: int) -> None:
        pair = child.pair
        now = self.clock()
        if code == 0 or child.assigned_at is not None:
            self.refusals.pop(pair, None)
            self.backoff_until.pop(pair, None)
            return
        if child.terminating:
            return  # we stopped it: neither a denial nor a served job
        if child.vm_seen and code == IDLE_EXIT_CODE:
            # It got past admission, the lease and the JIT mint, booted, and waited
            # out its assignment timeout (job cancelled, or taken elsewhere). Not a
            # denial: a short fixed pause, no escalation.
            self.refusals.pop(pair, None)
            self.backoff_until[pair] = now + IDLE_BACKOFF_SECONDS
            return
        # Never assigned and exited non-zero without idling out: tartci's admission or
        # lease refused it before any VM state (a denial), or boot/admission failed
        # after. Back off with growth instead of retrying every tick.
        self.refusals[pair] += 1
        self.backoff_until[pair] = now + denial_delay(self.refusals[pair])

    def stop_unassigned(self, repo: str, recent_since: Optional[float] = None) -> List[str]:
        """SIGTERM every child of `repo` that has not been assigned a job, and (given
        `recent_since`) those assigned at or after it (see `stop_children`). Used only
        for SECURITY drops (and repositories whose owner listing failed, or that a reload
        removed from the config): the repository no longer qualifies (or cannot be vetted,
        or is no longer wanted), and a waiting runner is
        still registered with GitHub, which may hand it a job from the repository at any
        moment. runner.sh traps TERM and deletes its VM and registration. The state file
        lags GitHub's assignment, so a runner that took a job in the last moments may be
        stopped too; that is intended."""
        return self.stop_children(repo, recent_since=recent_since)

    def stop_children(self, repo: str, runners: Iterable[str] = (), everything: bool = False,
                      recent_since: Optional[float] = None) -> List[str]:
        """SIGTERM children of `repo`: those not yet assigned a job, those whose assignment
        was observed at or after `recent_since` (they may hold the job that made the
        repository unsafe: our view of an assignment lags GitHub's), plus (security drops
        that found a fork-headed run) any child, assigned or not, whose runner registration
        is in `runners`, or every child when `everything` (fail-safe when the run's jobs
        could not be read, or one is running on a runner we cannot name). Other assigned
        children already hold a job they were given while the repository qualified, so they
        finish."""
        names = [str(runner) for runner in runners if runner]
        stopped: List[str] = []
        for child in self.children.values():
            if child.repo != repo or child.terminating:
                continue
            self.refresh(child)
            recent = (recent_since is not None and child.assigned_at is not None
                      and child.assigned_at >= recent_since)
            if not (everything or child.assigned_at is None or recent
                    or any(child.owns_runner(r) for r in names)):
                continue
            child.terminating = True
            _signal(child.proc, signal.SIGTERM)
            stopped.append(child.name)
        return stopped

    def adopt(self, alive: Optional[Callable[..., bool]] = None,
              log: Callable[[str], None] = lambda message: None) -> List[Child]:
        """Take over children of a previous dispatcher process that are still alive.

        They live in their own session and survive our exit, so a restarted
        dispatcher must count them against `max_jobs`, the macOS cap and D3, or it
        would exceed the caps on top of them. They stay in `children` until they exit.

        A child is adopted only when its pid AND its start time match what was recorded
        (the runner's own state file, else the `pid_started` the dispatcher recorded at
        spawn). A bare pid proves nothing (pids are recycled, and runner.sh deletes its
        state file on exit), and an adopted process is later signalled, so no recorded
        start time means not adopted. Ended children are never adopted."""
        alive = alive or same_process
        adopted: List[Child] = []
        for path in sorted(glob.glob(os.path.join(self.root, "state", CHILD_PREFIX + "*"))):
            name = os.path.basename(path)
            if name in self.children or not os.path.isdir(path) or os.path.islink(path):
                continue
            meta = read_json(os.path.join(path, CHILD_META))
            meta = meta if isinstance(meta, dict) and meta.get("name") == name else {}
            if meta.get("ended"):
                continue
            state = read_state_dir(path)
            candidates = [(state.get("supervisor_pid"), str(state.get("supervisor_pid_started_at") or "")),
                          (meta.get("pid"), str(meta.get("pid_started") or ""))]
            verified = next(((pid, started) for pid, started in candidates
                             if pid and started and alive(pid, started)), None)
            if verified is None:
                continue
            pid, started = verified
            number = int(pid)
            lane_label = str(meta.get("lane") or LETTER_LANE.get(name[len(CHILD_PREFIX):][:1], ""))
            repo = str(meta.get("repo") or state.get("repo") or "")
            if lane_label not in LANES or not repo:
                log(f"cannot adopt {name}: unknown lane or repository")
                continue
            used = {c.slot for c in self.children.values()}
            slot = meta.get("slot") if isinstance(meta.get("slot"), int) and meta.get("slot") not in used else None
            if slot is None:
                slot = next(n for n in range(99, 0, -1) if n not in used)
            try:
                pgid = os.getpgid(number)
            except OSError:
                pgid = number
            child = Child(name, LANES[lane_label], repo, int(slot), AdoptedProc(number, pgid, started, alive), path,
                          str(meta.get("log") or ""), float(meta.get("spawned_at") or self.clock()), adopted=True,
                          share_slots=meta["share_slots"] if isinstance(meta.get("share_slots"), int)
                          and meta["share_slots"] > 0 else 0)
            self.refresh(child)
            if child.assigned_at is not None:
                # Assigned before the restart: when is not known, but the state file was
                # last written no earlier than that. Its mtime keeps an hours-old job from
                # looking "just assigned" to a security drop right after the restart.
                child.assigned_at = min(child.assigned_at, _state_mtime(path) or child.assigned_at)
            self.children[name] = child
            adopted.append(child)
            log(f"adopted {name} lane={lane_label} repo={repo} pid={number} phase={child.phase or '-'} "
                f"assigned={child.assigned_at is not None}")
        return adopted

    def terminate_all(self) -> None:
        """SIGTERM every child once, without waiting: each starts deleting its VM and
        registration at once. A second TERM could interrupt that cleanup, so never resend."""
        if self.terminated:
            return
        self.stopping = self.terminated = True
        for child in self.children.values():
            _signal(child.proc, signal.SIGTERM)

    def shutdown(self, grace: float = CHILD_TERM_GRACE_SECONDS) -> None:
        """SIGTERM every child, give them `grace` seconds to delete their VMs, then
        SIGKILL what is left, by process group so `tart run` and `ssh` go too."""
        self.terminate_all()
        deadline = self.clock() + grace
        while self.children and self.clock() < deadline:
            self.observe()
            if self.children:
                self.sleep(0.5)
        for child in list(self.children.values()):
            _kill_group(child.proc, signal.SIGKILL)
        for _ in range(20):  # let the kernel finish the kills before we report
            self.observe()
            if not self.children:
                break
            self.sleep(0.1)


def _signal(proc: Any, sig: int) -> None:
    """Signal one child. A process we did not spawn (an adopted child) is signalled
    only after its pid AND start time are verified again right now: a recycled pid
    belongs to someone else's process, which is never ours to stop."""
    if isinstance(proc, AdoptedProc) and not proc.verified():
        return
    try:
        os.kill(proc.pid, sig)
    except (OSError, ProcessLookupError):
        pass


def _kill_group(proc: Any, sig: int) -> None:
    """Signal a child's whole process group (it leads its own session). Falls back
    to the pid, and never signals our own group or an unverified adopted child's."""
    if isinstance(proc, AdoptedProc) and not proc.verified():
        return
    pgid = getattr(proc, "pgid", None) or proc.pid
    try:
        if pgid > 1 and pgid != os.getpgrp():
            os.killpg(pgid, sig)
            return
    except (OSError, ProcessLookupError):
        pass
    _signal(proc, sig)


class SpawnedProcess:
    """The part of `subprocess.Popen` the scheduler uses (pid, pgid, poll, wait, returncode) for a
    child made by posix_spawn."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.pgid = pid  # POSIX_SPAWN_SETSID: it leads its own session and group
        self.returncode: Optional[int] = None

    def poll(self) -> Optional[int]:
        if self.returncode is None:
            try:
                done, status = os.waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                self.returncode = 0  # someone else reaped it (Popen reports 0 as well)
            else:
                if done:
                    self.returncode = os.waitstatus_to_exitcode(status)
        return self.returncode

    def wait(self, timeout: Optional[float] = None) -> int:
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.poll() is None:
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(str(self.pid), timeout)  # type: ignore[arg-type]
            time.sleep(0.05)
        return int(self.returncode or 0)


# Apple's <spawn.h> flags (the numeric values are part of the macOS ABI).
_SPAWN_SETSIGDEF, _SPAWN_SETSIGMASK, _SPAWN_SETSID, _SPAWN_CLOEXEC_DEFAULT = 0x04, 0x08, 0x0400, 0x4000


_SPAWN_LIBC: List[Optional[Any]] = []  # loaded once: the dispatcher asks on every spawn and snapshot

# The last spawn that raised, per kind ("child", "reap"): {"at": epoch seconds, "error": text},
# cleared only by the next success of the SAME kind, so a reap pass that spawns fine every 90 s
# never hides children that cannot start. `spawn_mode()` says which path is in use; this says
# whether it is working.
LAST_SPAWN_ERROR: Dict[str, Dict[str, Any]] = {}


def record_spawn(kind: str, error: Optional[BaseException] = None) -> None:
    """Note how the latest spawn of `kind` went (None: it worked)."""
    if error is None:
        LAST_SPAWN_ERROR.pop(kind, None)
    else:
        LAST_SPAWN_ERROR[kind] = {"at": time.time(), "error": str(error)}


def _spawn_libc() -> Optional[Any]:
    """libSystem with the symbols `spawn_disclaimed` needs, or None (not macOS, or one is missing)."""
    if not _SPAWN_LIBC:
        _SPAWN_LIBC.append(_load_spawn_libc())
    return _SPAWN_LIBC[0]


def _load_spawn_libc() -> Optional[Any]:
    if sys.platform != "darwin":
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        for name in ("responsibility_spawnattrs_setdisclaim", "posix_spawn", "posix_spawnattr_init",
                     "posix_spawn_file_actions_init", "posix_spawn_file_actions_adddup2",
                     "posix_spawn_file_actions_addopen", "posix_spawnattr_setsigdefault",
                     "posix_spawnattr_setsigmask", "sigemptyset", "sigaddset"):
            getattr(libc, name)
    except (OSError, AttributeError):
        return None
    return libc


def _spawn_check(code: int, what: str) -> None:
    """Raise OSError unless a libc call succeeded. `posix_spawn*` return the error number itself;
    `sigemptyset` and `sigaddset` return -1 and set errno."""
    if code == 0:
        return
    number = code if code > 0 else (ctypes.get_errno() or errno.EINVAL)
    raise OSError(number, f"{what} failed: {os.strerror(number)}")


def spawn_mode() -> str:
    """Which spawn path this process uses: said once at startup and shown by `tartci owners status`,
    so a fallback to plain Popen (children NOT disclaimed, ssh to a VM can fail with "No route to
    host" under launchd) is never silent."""
    if _spawn_libc() is not None:
        return "disclaimed posix_spawn"
    return "Popen fallback (responsibility NOT disclaimed)"


def spawn_disclaimed(libc: Any, argv: List[str], env: Dict[str, str], fd: int,
                     err_fd: Optional[int] = None) -> SpawnedProcess:
    """posix_spawn `argv` in its own session with stdin /dev/null, stdout on `fd` and stderr on
    `err_fd` (default: `fd`, so both share one log), and with the macOS "responsible process"
    DISCLAIMED. Every libc call is checked: a failed disclaim raises OSError rather than silently
    starting a child that is not disclaimed.

    Why: macOS attributes a process's network access to its responsible process. Under launchd that
    is the job's main process, and when that is a bundled app executable (Homebrew's Python re-execs
    into Python.app) Local Network privacy applies to it and to everything it spawns: `ssh` to a
    Tart VM then fails with "No route to host" and no prompt can ever be answered. A disclaimed child
    is its own responsible process (bash, ssh, tart are platform tools and are allowed), which is
    what an interactive run gets from the terminal. Measured live on macOS 27: the same `ssh` from a
    launchd job, spawned plainly by Python.app: rc 255 "No route to host"; spawned with this: rc 0."""
    program = argv[0]
    if os.sep not in program:
        found = shutil.which(program, path=env.get("PATH") or os.defpath)
        if not found:
            raise FileNotFoundError(2, os.strerror(2), program)
        program = found
    attr, actions, sigdef, sigmask = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_uint32(), ctypes.c_uint32()
    pid = ctypes.c_int()
    _spawn_check(libc.posix_spawnattr_init(ctypes.byref(attr)), "posix_spawnattr_init")
    try:
        _spawn_check(libc.posix_spawn_file_actions_init(ctypes.byref(actions)), "posix_spawn_file_actions_init")
        try:
            _spawn_check(libc.responsibility_spawnattrs_setdisclaim(ctypes.byref(attr), 1),
                         "responsibility_spawnattrs_setdisclaim")
            _spawn_check(libc.sigemptyset(ctypes.byref(sigdef)), "sigemptyset")
            # What Popen(restore_signals=True) restores: Python ignores these, a child must not inherit that.
            for name in ("SIGPIPE", "SIGXFSZ"):
                if hasattr(signal, name):
                    _spawn_check(libc.sigaddset(ctypes.byref(sigdef), getattr(signal, name)), f"sigaddset({name})")
            _spawn_check(libc.sigemptyset(ctypes.byref(sigmask)), "sigemptyset")
            _spawn_check(libc.posix_spawnattr_setsigdefault(ctypes.byref(attr), ctypes.byref(sigdef)),
                         "posix_spawnattr_setsigdefault")
            _spawn_check(libc.posix_spawnattr_setsigmask(ctypes.byref(attr), ctypes.byref(sigmask)),
                         "posix_spawnattr_setsigmask")
            _spawn_check(libc.posix_spawnattr_setflags(ctypes.byref(attr), ctypes.c_short(
                _SPAWN_SETSIGDEF | _SPAWN_SETSIGMASK | _SPAWN_SETSID | _SPAWN_CLOEXEC_DEFAULT)),
                "posix_spawnattr_setflags")
            _spawn_check(libc.posix_spawn_file_actions_addopen(
                ctypes.byref(actions), 0, os.fsencode(os.devnull), os.O_RDONLY, 0), "file_actions_addopen(stdin)")
            _spawn_check(libc.posix_spawn_file_actions_adddup2(ctypes.byref(actions), fd, 1),
                         "file_actions_adddup2(stdout)")
            _spawn_check(libc.posix_spawn_file_actions_adddup2(ctypes.byref(actions), fd if err_fd is None else err_fd, 2),
                         "file_actions_adddup2(stderr)")
            c_argv = (ctypes.c_char_p * (len(argv) + 1))(*[os.fsencode(a) for a in argv], None)
            entries = [os.fsencode(f"{key}={value}") for key, value in env.items()]
            c_env = (ctypes.c_char_p * (len(entries) + 1))(*entries, None)
            code = libc.posix_spawn(ctypes.byref(pid), os.fsencode(program), ctypes.byref(actions),
                                    ctypes.byref(attr), c_argv, c_env)
        finally:
            libc.posix_spawn_file_actions_destroy(ctypes.byref(actions))
    finally:
        libc.posix_spawnattr_destroy(ctypes.byref(attr))
    if code != 0:
        raise OSError(code, os.strerror(code), program)
    return SpawnedProcess(pid.value)


def spawn_process(argv: List[str], env: Dict[str, str], log_path: str, err_path: Optional[str] = None) -> Any:
    """Start `argv` detached (own session, stdin /dev/null). stdout and stderr go to `log_path`
    (0600, appended), or stderr to `err_path` when given."""
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)  # born 0600
    err_fd: Optional[int] = None
    try:
        if err_path:
            err_fd = os.open(err_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        libc = _spawn_libc()
        if libc is not None:
            return spawn_disclaimed(libc, argv, env, fd, err_fd)
        return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=fd,
                                stderr=subprocess.STDOUT if err_fd is None else err_fd, start_new_session=True)
    finally:
        os.close(fd)
        if err_fd is not None:
            os.close(err_fd)


# ----------------------------------------------------------- leftover reaping at start


def vm_birth_time(home: str) -> Callable[[str], Optional[float]]:
    """When a local Tart VM was created (its directory's birth time; None if unknown)."""
    def born(vm: str) -> Optional[float]:
        try:
            info = os.stat(os.path.join(home, ".tart", "vms", vm))
        except OSError:
            return None
        value = getattr(info, "st_birthtime", None)
        return float(value) if value else None
    return born


VM_BORN_SLACK_SECONDS = 900.0  # a VM is cloned while its child is alive and writing state


def _remove_if_done(path: str, dead_files: List[str]) -> None:
    """Remove the handled state files, and the child's dir once none is left."""
    for file in dead_files:
        try:
            os.unlink(file)
        except OSError:
            pass
    if os.path.islink(path) or glob.glob(os.path.join(path, "*" + TERMINAL_STATE_FILE)):
        return
    shutil.rmtree(path, ignore_errors=True)


def reap_leftovers(root: str, tart: Callable[[List[str]], Any], alive: Callable[..., bool] = pid_alive,
                   log: Callable[[str], None] = lambda message: None,
                   born: Optional[Callable[[str], Optional[float]]] = None,
                   protect: Iterable[str] = ()) -> List[str]:
    """Remove VMs a crashed dispatcher left, and the state files that named them.

    A VM is touched only when it is provably this pool's: its state file sits in a
    `tartci-owners-*` dir that carries the spawn-time identity record (name + token),
    the VM name embeds the dead supervisor's pid, and the VM was created inside the
    child's lifetime (not after the state file's last write). That last check is what
    keeps a recycled pid from pointing us at a native lane's `linux-ephr-<pid>-1`.
    macOS clones named for our children (`tartci-owners-<lane><n>-<pid>-<k>`) are
    ours by name. Leftover runner registrations are not touched (tartci's reaper owns
    them)."""
    born = born or vm_birth_time(os.path.expanduser("~"))
    removed: List[str] = []
    protected = set(protect)
    state_root = os.path.join(root, "state")
    existing: set = set()
    try:
        listing = json.loads(tart(["list", "--source", "local", "--format", "json"]) or "[]")
        existing = {str(item.get("Name")) for item in listing if isinstance(item, dict)}
    except (ValueError, OSError, AttributeError):
        listing = []
    for path in sorted(glob.glob(os.path.join(state_root, CHILD_PREFIX + "*"))):
        name = os.path.basename(path)
        if name in protected or os.path.islink(path) or not os.path.isdir(path):
            continue
        meta = read_json(os.path.join(path, CHILD_META))
        identified = (isinstance(meta, dict) and meta.get("name") == name
                      and isinstance(meta.get("token"), str) and bool(meta.get("token")))
        if (isinstance(meta, dict) and not meta.get("ended") and meta.get("pid") and meta.get("pid_started")
                and alive(meta["pid"], str(meta["pid_started"]))):
            continue  # its recorded child is alive (identity verified), adopted or not: not a leftover
        if (isinstance(meta, dict) and not meta.get("ended") and meta.get("pid") and not meta.get("pid_started")
                and _pid_exists(meta["pid"])):
            # Spawned, but its start time was never recorded (identify failed, or a crash
            # between the two meta writes): nothing proves the pid is not still the child,
            # and nothing proves it is. Never delete its dir, never signal it; a leaked dir
            # costs nothing (retention removes it later).
            log(f"keeping {name}: pid {meta['pid']} is alive but its start time was never recorded")
            continue
        handled: List[str] = []
        for file in sorted(glob.glob(os.path.join(path, "*" + TERMINAL_STATE_FILE))):
            data = read_json(file)
            if not isinstance(data, dict):
                continue
            supervisor = data.get("supervisor_pid")
            if alive(supervisor, str(data.get("supervisor_pid_started_at", ""))):
                handled = []  # a live child: leave the whole dir alone
                break
            vm = str(data.get("vm") or "")
            if vm and vm in existing:
                try:
                    state_mtime = os.path.getmtime(file)
                except OSError:
                    state_mtime = 0.0
                created = born(vm)
                spawned = float(meta.get("spawned_at") or 0.0) if isinstance(meta, dict) else 0.0
                ours = (identified and f"-{supervisor}-" in vm and created is not None
                        and spawned - 5.0 <= created <= state_mtime + VM_BORN_SLACK_SECONDS)
                if not ours:
                    log(f"not reaping VM {vm}: it does not match the identity of {name}")
                    handled = []
                    break
                tart(["stop", vm])
                tart(["delete", vm])
                removed.append(vm)
                existing.discard(vm)
                log(f"reaped leftover VM {vm} (supervisor {supervisor} gone)")
            handled.append(file)
        else:
            _remove_if_done(path, handled)
    for vm in sorted(existing):
        match = re.match(r"^tartci-owners-[mxa]\d+-(\d+)-\d+(?:-\d+)?$", vm)
        if match and not alive(match.group(1)):
            tart(["stop", vm])
            tart(["delete", vm])
            removed.append(vm)
            log(f"reaped leftover VM {vm}")
    return removed


def prune_children(root: str, live: Iterable[str], now: float, max_age: float = RETENTION_SECONDS,
                   keep: int = RETENTION_KEEP) -> int:
    """Retention for what ended children leave behind: per-child state dirs and
    logs/children/*.log older than `max_age`, and any beyond the newest `keep`.
    Live children are never touched. Also expires tartci's per-VM log dirs."""
    live_names = set(live)
    removed = 0

    def entries(pattern: str) -> List[Tuple[float, str]]:
        found: List[Tuple[float, str]] = []
        for path in glob.glob(pattern):
            try:
                found.append((os.lstat(path).st_mtime, path))
            except OSError:
                pass
        return sorted(found, reverse=True)

    def drop(path: str) -> bool:
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.unlink(path)
            return True
        except OSError:
            return False

    for pattern in (os.path.join(root, "state", CHILD_PREFIX + "*"),
                    os.path.join(root, "logs", "children", CHILD_PREFIX + "*.log")):
        for index, (mtime, path) in enumerate(entries(pattern)):
            base = os.path.basename(path)
            if base.endswith(".log"):
                base = base[:-4]
            if base in live_names:
                continue
            if index >= keep or now - mtime > max_age:
                removed += drop(path)
    for sub in ("macos", "linux"):
        for mtime, path in entries(os.path.join(root, "logs", sub, "*")):
            if now - mtime > max_age:
                removed += drop(path)
    return removed


def recent_child_repos(root: str, now: float, window: float) -> Dict[str, float]:
    """Repositories of the pool's children whose state dirs changed within `window`: the reap
    candidates after a restart, since a previous process's children may have crashed. A child
    recorded as ended cleanly (`clean`, see `leaves_no_registration`) is skipped."""
    found: Dict[str, float] = {}
    for path in glob.glob(os.path.join(root, "state", CHILD_PREFIX + "*", CHILD_META)):
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        meta = read_json(path)
        if isinstance(meta, dict) and meta.get("ended") and meta.get("clean") is True:
            continue
        repo = str(meta.get("repo") or "") if isinstance(meta, dict) else ""
        if repo and REPO_RE.match(repo) and now - mtime < window:
            found[repo] = max(found.get(repo, 0.0), mtime)
    return found


def tart_runner(argv: List[str]) -> str:
    env = scrub_env(dict(os.environ))  # PATH, HOME...: what the children have, no tokens
    env["TART_HOME"] = os.path.join(os.path.expanduser("~"), ".tart")  # not an inherited TART_HOME, as child_env
    proc = subprocess.run(["tart"] + argv, capture_output=True, text=True, timeout=300, env=env)
    return proc.stdout


# ------------------------------------------------- periodic runner-registration reap

# The runner names the pool's own children register under: a macOS child's VM and runner are
# `tartci-owners-<lane><n>-<pid>-<k>`, a Linux child's are `linux-ephr-<pid>-<k>`.
REAP_PREFIXES = "tartci-owners-,linux-ephr-"
REAP_EVERY_SECONDS = 90.0  # one candidate repository per pass (REAP_CANDIDATE_SECONDS)
REAP_FIRST_DELAY_SECONDS = 30.0  # after startup, so adoption and the first scans come first
REAP_TIMEOUT_SECONDS = 180.0  # a pass that runs longer is killed (vm_reap bounds itself to ~60 s)
REAP_SCOPES = "repository"  # the only scope the pool registers runners at (never organization)
REAP_MIN_OFFLINE_SECONDS = 900  # vm_reap's own defaults, passed explicitly so no environment moves them
REAP_MIN_OFFLINE_PASSES = 3
REAP_MIN_HEADROOM = 0.25  # no pass while the shared API allowance is below this share
REAP_CANDIDATE_SECONDS = 3 * 3600.0  # how long a repository is visited after a child of it ended badly


class ReapPass:
    """The slow, round-robin cleaner of runner registrations the pool left on GitHub.

    A crashed child leaves its JIT registration behind, offline. tartci's own reaper
    (scripts/vm_reap.py) knows how to delete those safely, but only per repository, and only
    after a registration was seen offline on 3 passes spanning 900 s. This runs it for ONE
    served repository at a time as a child process, every REAP_EVERY_SECONDS, in the
    registrations-only mode (`--runners-only`): it lists and deletes no VM and reads no state
    file, because `reap_leftovers` owns the pool's VM cleanup. It reads and deletes
    repository-scope registrations only (`--scopes repository`): the pool registers through
    `repos/<R>/actions/runners/generate-jitconfig` and never at organization scope, so an
    organization's runners are never listed (and `users/<owner>` is never probed). Safety rests on vm_reap:
    a registration is deleted only when it is `offline` and not `busy`, its name has the
    per-boot shape `<name>-<pid>-<n>` and starts with REAP_PREFIXES, it carries no other
    host's `pulp-host-*` label, and it was seen offline on 3 passes over 900 s. Each
    repository has its own offline clock under `<root>/reap/<owner>__<repo>/`, because
    vm_reap rewrites that file on every pass and a shared one would reset another
    repository's count. A repository with a live child of ours is skipped (its registration
    is momentarily offline between minting and connecting)."""

    def __init__(self, cfg: Config, root: str, tartci_root: str, *,
                 spawn: Callable[..., Any] = spawn_process,
                 clock: Callable[[], float] = time.time,
                 interval: float = REAP_EVERY_SECONDS, first_delay: float = REAP_FIRST_DELAY_SECONDS,
                 timeout: float = REAP_TIMEOUT_SECONDS,
                 base_env: Optional[Dict[str, str]] = None, home: str = os.path.expanduser("~"),
                 python: Optional[str] = None) -> None:
        self.cfg, self.root, self.tartci_root = cfg, root, tartci_root
        self.spawn, self.clock = spawn, clock
        self.interval, self.timeout = interval, timeout
        self.base_env = dict(os.environ if base_env is None else base_env)
        self.home = home
        self.python = python or python_child.child_python()
        self.next_at = clock() + first_delay
        self.cursor = ""  # the repository reaped last; the next pass takes the one after it
        self.proc: Any = None
        self.repo = ""
        self.started_at = 0.0
        self.out_path = ""
        self.err_path = ""
        self.passes = 0
        self.fixed_total = 0
        self.last_repo = ""
        self.last_at = 0.0
        self.last_rc: Optional[int] = None

    @property
    def running(self) -> bool:
        return self.proc is not None

    # -- what one pass runs
    def state_root(self, repo: str) -> str:
        return os.path.join(self.root, "reap", repo.replace("/", "__"))

    def argv(self, repo: str) -> List[str]:
        return [self.python, os.path.join(self.tartci_root, "scripts", "vm_reap.py"),
                "--runners-only", "--scopes", REAP_SCOPES, "--fix", "--json", "--repo", repo,
                "--state-root", self.state_root(repo),
                "--prefixes", REAP_PREFIXES, "--own-name-prefixes", REAP_PREFIXES,
                "--min-offline-secs", str(REAP_MIN_OFFLINE_SECONDS),
                "--min-offline-passes", str(REAP_MIN_OFFLINE_PASSES)]

    def env(self) -> Dict[str, str]:
        env = gh_env(self.base_env)  # the children's environment: keyring login, no tokens
        env.update({"TARTCI_GH_CLI": self.cfg.gh_cli,
                    "TARTCI_REAP_OWN_NAME_PREFIXES": REAP_PREFIXES,
                    "TART_HOME": os.path.join(self.home, ".tart")})
        return env

    # -- scheduling
    def pick(self, served: Iterable[str], busy: Iterable[str]) -> Optional[str]:
        """The next repository in sorted round-robin order after the last one reaped,
        skipping those with a live child. None when there is none to reap."""
        busy_set = {name.lower() for name in busy}
        ring = sorted(name for name in set(served) if REPO_RE.match(name))
        if not ring:
            return None
        start = next((i for i, name in enumerate(ring) if name.lower() > self.cursor.lower()), 0)
        for offset in range(len(ring)):
            name = ring[(start + offset) % len(ring)]
            if name.lower() not in busy_set:
                return name
        return None

    def due(self) -> bool:
        return self.proc is None and self.clock() >= self.next_at

    def start(self, served: Iterable[str], busy: Iterable[str]) -> Optional[str]:
        """Start one pass if one is due and a repository is eligible; returns it."""
        if not self.due():
            return None
        repo = self.pick(served, busy)
        now = self.clock()
        # Move the schedule on BEFORE any filesystem work or the spawn: anything that raises
        # (EACCES, ENOSPC, EMFILE, a missing python) then waits a full interval and the next
        # repository, instead of failing and logging every second on the same one.
        self.next_at = now + self.interval
        if repo is None:
            return None
        self.cursor = repo
        out_dir = os.path.join(self.root, "logs", "reap")
        ensure_private_dir(out_dir)
        ensure_private_dir(self.state_root(repo))
        # stdout is the JSON digest and must stay parseable, so stderr goes to its own file.
        self.out_path = os.path.join(out_dir, "last.json")
        self.err_path = os.path.join(out_dir, "last.err")
        for stale in (self.out_path, self.err_path):
            try:
                os.unlink(stale)
            except OSError:
                pass
        try:
            self.proc = self.spawn(self.argv(repo), self.env(), self.out_path, self.err_path)
        except OSError as exc:
            record_spawn("reap", exc)
            raise
        record_spawn("reap")
        self.repo, self.started_at = repo, now
        return repo

    def poll(self, log: Optional[Callable[[str], None]] = None) -> None:
        """Collect a finished pass (log what it deleted), or kill one that overran."""
        if self.proc is None:
            return
        log = log or log_line
        now = self.clock()
        code = self.proc.poll()
        if code is None:
            if now - self.started_at > self.timeout:
                log(f"reap {self.repo}: still running after {self.timeout:.0f}s; killing it")
                _kill_group(self.proc, signal.SIGKILL)
            return
        self.proc = None
        self.passes += 1
        self.last_repo, self.last_at, self.last_rc = self.repo, now, code
        self.next_at = now + self.interval
        digest = read_json(self.out_path)
        fixed = [str(item) for item in digest.get("fixed", [])] if isinstance(digest, dict) else []
        problems = [str(item) for item in digest.get("problems", [])] if isinstance(digest, dict) else []
        self.fixed_total += len(fixed)
        for item in fixed:
            log(f"reap {self.repo}: {item}")
        if code not in (0, 1) or not isinstance(digest, dict):
            tail = self._stderr_tail()
            log(f"reap {self.repo}: rc={code}" + (f" problems={problems[:3]}" if problems else " (no digest)")
                + (f" stderr: {tail}" if tail else ""))
        elif problems:
            log(f"reap {self.repo}: rc={code} problems={problems[:3]}")

    def _stderr_tail(self) -> str:
        """The last stderr line of the pass (for the log line of a failed one)."""
        try:
            with open(self.err_path, encoding="utf-8", errors="replace") as handle:
                lines = [line.strip() for line in handle.read(8192).splitlines() if line.strip()]
        except OSError:
            return ""
        return lines[-1][:200] if lines else ""

    def stop(self) -> None:
        """Dispatcher shutdown: a pass in flight is not worth waiting for."""
        if self.proc is not None:
            _kill_group(self.proc, signal.SIGTERM)
            self.proc = None

    def summary(self) -> Dict[str, Any]:
        return {"passes": self.passes, "fixed": self.fixed_total, "last_repo": self.last_repo,
                "last_at": self.last_at, "last_rc": self.last_rc, "running": self.repo if self.proc else ""}


# ---------------------------------------------------------------------- dispatcher


COMMIT_FILE = "COMMIT"  # written by `tartci owners install` at the root of a pinned export (no .git there)
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


def recorded_commit(tartci_root: str) -> Optional[str]:
    """The full commit a pinned export records in its COMMIT file, or None."""
    try:
        with open(os.path.join(tartci_root, COMMIT_FILE), encoding="utf-8") as handle:
            text = handle.read().strip()
    except OSError:
        return None
    return text if _FULL_SHA.match(text) else None


def git_commit(tartci_root: str) -> str:
    recorded = recorded_commit(tartci_root)
    if recorded:
        return recorded[:12]
    try:
        out = subprocess.run(["git", "-C", tartci_root, "rev-parse", "--short=12", "HEAD"],
                             capture_output=True, text=True, timeout=10)
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


@dataclasses.dataclass
class Hint:
    """A lane's `queued` event for a served repository, kept until a clean scan lists its job,
    a direct read finds it no longer queued (or answers 404 at a second recheck), or
    HINT_WINDOW_SECONDS pass."""
    seen_at: float  # when the event arrived
    misses: int = 0  # clean scans, at or after `due`, that did not list the job
    due: float = 0.0  # the next recheck (0.0: the event's own scan has not run yet)
    not_found_due: float = 0.0  # the recheck whose direct read first answered 404 (0.0: none yet)


def log_line(message: str) -> None:
    stamp = dt.datetime.now().strftime("%H:%M:%S")
    print(f"[owners {stamp}] {message}", flush=True)


def deferred_untouched(child: "Child", code: int) -> bool:
    """A child that deferred (exit 75) before it wrote any state: both providers write their
    first heartbeat (with the VM) before minting a JIT config, so it registered nothing and
    no reap pass is needed for it (ACC01: a sibling's pool-lock hold cost 3 h of passes)."""
    return code == DEFERRED_EXIT_CODE and not child.phase and not child.vm_seen \
        and child.assigned_at is None


def leaves_no_registration(child: "Child", code: int) -> bool:
    """An exit that cannot have left a runner registration behind: a served job or an idle-out
    (the runner removed itself), or a deferral before any state. Any other exit, and every exit
    of an adopted child, whose real status is unknown, makes its repository a reap candidate."""
    if child.adopted:
        return False
    return code in (0, IDLE_EXIT_CODE) or deferred_untouched(child, code)


class Dispatcher:
    def __init__(self, cfg: Config, root: str, tartci_root: str, client: Any,
                 scheduler: Scheduler, scanner: Scanner, directory: Directory,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 tart: Callable[[List[str]], Any] = tart_runner,
                 alive: Optional[Callable[..., bool]] = None,
                 born: Optional[Callable[[str], Optional[float]]] = None,
                 reaper: Optional["ReapPass"] = None, *,
                 push: Any, config_path: str = "",
                 load: Callable[[str], Config] = load_config,
                 check_owners: Optional[Callable[[Sequence[str]], Dict[str, str]]] = None) -> None:
        self.reaper = reaper
        # `reload` (SIGHUP): re-read `config_path` with `load`; `check_owners` reads the account
        # type of owners the new config adds (owners_push.check_owner_types: a personal account
        # raises ConfigError; an unreadable one is returned, and its forwarder waits for the type).
        self.config_path, self.load, self.check_owners = config_path, load, check_owners
        self.config_loaded_at = clock()
        self.reload_generation = 0  # reload requests answered (applied, unchanged or rejected)
        self._applied_cfg = cfg  # the last config applied whole: a reload that failed part way is redone
        self.last_reload: Optional[Dict[str, Any]] = None
        self._reload_requested = False
        self._relist_all = False  # a reload changed what is served: the next push tick lists everything
        self.pid_started = ""  # this process's start time (`ps -o lstart`): `reload` verifies it before signalling
        # The push supervisor (owners_push.Supervisor): the only source of scans besides local
        # triggers (a freed slot, a backoff's end, a retry). Nothing is polled.
        self.push = push
        self.cfg, self.root, self.tartci_root = cfg, root, tartci_root
        self.client, self.sched, self.scanner, self.directory = client, scheduler, scanner, directory
        self.clock, self.sleep, self.tart, self.born = clock, sleep, tart, born
        # The reaper keeps what it cannot disprove (lenient); adoption, which ends in
        # signals, needs a verified identity (strict). An injected `alive` serves both.
        self.alive = alive or pid_alive
        self.adopt_alive = alive or same_process
        self.commit = git_commit(tartci_root)
        self.started_at = clock()
        self.rate_block_until = 0.0  # GitHub's Retry-After: no scan before this, whatever asked for it
        self.last_discovery = 0.0
        self.last_prune = 0.0
        self.error_since: Optional[float] = None
        self.last_scans: Dict[str, RepoScan] = {}
        self.last_guards: Dict[str, RepoScan] = {}  # fork-head guard readings of unserved repositories with children
        # repository -> when a SECURITY refusal/drop of it was first detected; kept while it has children
        self._holds: Dict[str, float] = {}
        self.exit_code: Optional[int] = None
        self.tick_errors = 0
        self._requested: set = set()  # repositories a queued lane event asked to scan (hints)
        # The fork-head guard is event-driven: a `workflow_job` event of any action and labels for a
        # repository with live children asks for its scan (served: the full scan, which checks the run
        # heads first; not served: the guard alone). A catch-up covers it too. There is no timer.
        self._guard: set = set()
        self._guard_failures = 0  # guard readings of unserved repositories that failed in a row...
        self._guard_retry_at: Optional[float] = None  # ...and when they are read again (the retry ladder)
        self._stop_signal: Optional[int] = None
        self._catchup: Dict[str, Any] = {}  # target key -> Target whose forwarder just came up
        self._unknown: set = set()  # event repositories of an org target not (yet) in the directory
        self._last_unknown_refresh = 0.0
        # repository -> not-before time of a rescan for queued jobs left unserved by the last plan:
        # 0.0 waits for a freed slot or reopened admission, a time is a (repo, lane) backoff's end
        self._backlog: Dict[str, float] = {}
        self._capacity_freed = False
        self._admission_recheck_at = 0.0
        # repository -> not-before time of a rescan after its scan failed (a hint, catch-up or backlog
        # scan that errored is never dropped), and how many scans of it failed in a row
        self._retry: Dict[str, float] = {}
        self._retry_count: Dict[str, int] = collections.Counter()
        self._failed_repos: set = set()  # repositories whose scans failed since GitHub last answered
        self._push_failures = 0  # cycles in a row that raised
        self._push_retry_at = 0.0
        # catch-ups whose target's listing failed (its repositories are not all known): they run
        # again once that listing succeeds
        self._catchup_waiting: Dict[str, Any] = {}
        self._listing_failures = 0
        self._listing_retry_at = 0.0  # the next retry of listings that failed transiently (no answer, 5xx, rate limit)
        # repository -> when to list it again after a scan of it answered 404 (once soon, so a passing
        # 404 costs about a minute); `_notfound_relisted` remembers that it was done, until the next
        # full listing (a repository that keeps answering 404 waits for that)
        self._relist_at: Dict[str, float] = {}
        self._notfound_relisted: set = set()
        self._auth_down_logged_at: Optional[float] = None
        # repository -> hinted job id -> its Hint; a clean scan that does not list the job rescans
        # the repository on HINT_RECHECK_LADDER (the run listings can trail the event), and
        # `_recheck` holds each repository's earliest due recheck
        self._hinted: Dict[str, Dict[int, Hint]] = {}
        self._recheck: Dict[str, float] = {}
        self.hint_outcomes: Dict[str, int] = collections.Counter()  # listed, taken, gone, expired, dropped
        self.scan_times: Dict[str, float] = {}  # when each `last_scans` reading was taken
        self._reap_candidates: Dict[str, float] = {}  # repository -> when a child of it ended badly
        self.scan_counts: Dict[str, int] = collections.Counter()  # why scans ran
        self.events_seen: Dict[str, int] = collections.Counter()
        self.last_scan_at = 0.0

    def request_reload(self) -> None:
        """Signal handler (SIGHUP): only note the request; the next tick re-reads the config."""
        self._reload_requested = True

    def reload(self) -> Dict[str, Any]:
        """Re-read owners.toml and apply it in place. Nothing running is restarted: children keep
        their jobs (a removed repository's waiting children are stopped, its assigned ones finish),
        unchanged forwarders keep running, and caps, goldens and VM sizes apply to the next child.
        An invalid config, a change of a RELOAD_RESTART_KEYS key or a personal account among the new
        owners rejects the whole reload and keeps the running config. Never raises."""
        self._reload_requested = False
        self.reload_generation += 1
        result: Dict[str, Any] = {"generation": self.reload_generation, "at": self.clock(), "changed": []}
        try:
            if not self.config_path:
                raise ConfigError("this dispatcher was started without a config path")
            new = self.load(self.config_path)
            # Against the last config applied whole, so a reload that failed part way is applied again,
            # and against the running one, so reverting the file after such a failure applies it too.
            changed = config_changes(self._applied_cfg, new) or config_changes(self.cfg, new)
            fixed = [key for key in changed if key in RELOAD_RESTART_KEYS]
            if fixed:
                raise ConfigError(f"{', '.join(fixed)} cannot change while the dispatcher runs; restart it "
                                  "at an idle point (docs/owner-pool.md, \"Changing the config\")")
            known = {owner.lower() for owner in self._applied_cfg.owners}
            added = [owner for owner in new.owners if owner.lower() not in known]
            unverified: Dict[str, str] = {}
            if added:
                unverified = (self.check_owners(added) if self.check_owners is not None
                              else {owner: "not checked" for owner in added})
        except ConfigError as error:
            result.update(outcome="rejected", error=str(error))
            log_line(f"reload rejected: {error}; the running config is kept")
        except Exception as error:  # an unreadable file, a failed account-type read...: keep what runs
            result.update(outcome="rejected", error=f"{type(error).__name__}: {error}")
            log_line(f"reload rejected: {result['error']}; the running config is kept")
        else:
            if not changed:
                result.update(outcome="unchanged")
                log_line(f"reload: {self.config_path} has no change")
            else:
                try:
                    self._apply_config(new, unverified)
                except Exception as error:  # half applied: say so loudly; the next reload applies it again
                    result.update(outcome="failed", changed=changed, error=f"{type(error).__name__}: {error}")
                    log_line(f"ERR reload failed part way ({result['error']}): reload again to apply it whole, "
                             "or restart the dispatcher at an idle point")
                else:
                    self._applied_cfg = new
                    result.update(outcome="applied", changed=changed)
                    log_line(f"reload applied: {', '.join(changed)} changed; running children keep their jobs")
            if result["outcome"] != "failed":
                self.config_loaded_at = self.clock()
        self.last_reload = result
        self.write_snapshot()
        return result

    def _apply_config(self, new: Config, unverified: Dict[str, str]) -> None:
        """Swap `new` in everywhere the config is read, then stop serving what it no longer names.
        Idempotent: a reload that raised part way applies the same config again from the start."""
        removed = self.push.reconfigure(new, unverified, keep=self._unconfigured_child_repos(new))
        for key in removed:
            self._catchup.pop(key, None)
            self._catchup_waiting.pop(key, None)
        self.cfg = new
        # List everything again on the next tick (new owners and repositories become served, and are
        # scanned once listed), and rescan the backlog in case a cap was raised.
        self._relist_all = True
        self._capacity_freed = True
        self.sched.reconfigure(new)
        self.directory.cfg = new
        if self.reaper is not None:
            self.reaper.cfg = new
        current = self.directory.current
        for full in [full for full in current.served if not configured(new, full)]:
            self.directory.drop(full, "no longer in the config (reload)", security=False)
        self._unknown = {full for full in self._unknown if configured(new, full)}
        self._relist_at = {full: at for full, at in self._relist_at.items() if configured(new, full)}
        self._prune_unserved()
        self._stop_unconfigured()

    def _unconfigured_child_repos(self, cfg: Config) -> set:
        """Repositories with children that `cfg` no longer names: a forwarder that left the config
        runs on for these only (the fork-head guard needs their events); a repository still named is
        covered by a forwarder the config keeps."""
        return {c.repo for c in self.sched.children.values() if not configured(cfg, c.repo)}

    def _stop_unconfigured(self) -> None:
        """Children of a repository the config no longer names: the waiting ones are stopped (they
        could still take a job of it), the assigned ones finish their job, under the fork-head guard."""
        for repo in sorted({c.repo for c in self.sched.children.values() if not configured(self.cfg, c.repo)}):
            for name in self.sched.stop_unassigned(repo):
                log_line(f"stopping {name}: waiting child of {repo}, which is no longer in the config")

    def request_stop(self, signum: int) -> None:
        """Signal handler: stop admitting at once (a scan already in flight must not
        start children), and let `run` shut the children down."""
        self.sched.stopping = True
        self._stop_signal = signum

    # -- failure accounting
    def _check_sustained(self) -> None:
        if self.error_since is None or self.sched.stopping:
            return
        if self.clock() - self.error_since >= SUSTAINED_FAILURE_SECONDS:
            log_line("GitHub unreachable for ~3 min: admitting no children; will exit 75 once none remain")
            self.sched.stopping = True
            self.exit_code = 75

    def _tick_error(self, where: str, error: BaseException) -> None:
        self.tick_errors += 1
        log_line(f"ERR {where} failed: {type(error).__name__}: {error}")

    def _drop(self, full: str, scan: RepoScan) -> None:
        """A repository stopped qualifying: serve it no more (no new children). A SECURITY
        drop also stops the children still waiting for a job at once; any other drop
        lets them idle out on their own (they time out unassigned at ~120 s), because
        "unassigned" lags GitHub's real assignment by a few seconds and stopping a child
        discards its VM, job included."""
        reason, security = str(scan.dropped), scan.dropped_security
        log_line(f"dropping {full}: {reason}" + ("" if security else " (not a security matter)"))
        self.directory.drop(full, reason, security)
        if not security:
            waiting = sum(1 for c in self.sched.children.values() if c.repo == full)
            if waiting:
                log_line(f"leaving {waiting} child(ren) of {full} to expire on their own "
                         "(the fork-head guard keeps watching them)")
            return
        self._security_stop(full, scan)

    def _stop_waiting(self, repo: str) -> None:
        """A SECURITY drop or refusal: stop the children still waiting for a job, and those
        whose assignment was observed within SECURITY_ASSIGN_LAG_SECONDS before the drop was
        first detected (they may hold the job that made `repo` unsafe). The detection time is
        remembered per repository (`_holds`), so a later cycle applies the same cut-off."""
        since = self._holds.setdefault(repo, self.clock())
        for name in self.sched.stop_unassigned(repo, recent_since=since - SECURITY_ASSIGN_LAG_SECONDS):
            log_line(f"stopping {name}: waiting or just-assigned child of {repo}, which is no longer safe to serve")

    def _security_stop(self, full: str, scan: RepoScan) -> None:
        """Everything a security drop stops: waiting and just-assigned children, then the
        children that hold a job of a fork-headed run (by runner registration), or ALL
        children when that cannot be told (jobs unreadable, or a fork job is running on a
        runner GitHub has not named yet)."""
        self._stop_waiting(full)
        if scan.fork_jobs_unreadable or scan.fork_unknown_runner:
            what = "cannot read the jobs of" if scan.fork_jobs_unreadable else "a job is running, on no named runner, in"
            log_line(f"{what} the fork-headed run(s) of {full}: stopping ALL its children, assigned too")
            for name in self.sched.stop_children(full, everything=True):
                log_line(f"stopping {name}: child of {full}, a fork job may have reached it")
        elif scan.fork_runners:
            for name in self.sched.stop_children(full, runners=scan.fork_runners):
                log_line(f"stopping {name}: it holds a job of a fork-headed run of {full}")
        if scan.fork_pending:
            # Every waiting child of `full` was just stopped, and a busy one cannot take a second
            # job, so none of ours can take it; its next event (it gets a runner) is read again.
            log_line(f"a fork-headed job of {full} is still queued: guarding it again on its next event")

    def _owner_listing_failed(self, repo: str) -> bool:
        """The listing of `repo`'s owner (or of `repo` itself) failed in the latest discovery."""
        errors = {key.lower() for key in self.directory.current.errors}
        return repo.lower() in errors or repo.split("/")[0].lower() in errors

    def _stop_unserved(self) -> None:
        """After a discovery: children of a repository that is no longer served. Stopped
        at once unless the repository is refused for a non-security reason (archived,
        admin rights lost, a setting unreadable...): then they expire on their own. A
        repository that merely vanished from the listing may have turned public, so it
        counts as security, unless its owner's listing failed this time (after a restart
        nothing is remembered as served): then it is unknown, not refused: its waiting
        children are stopped, its assigned ones are left to the fork-head guard."""
        current = self.directory.current
        self._stop_unconfigured()  # removed by a reload: waiting children stop, assigned ones finish
        for repo in sorted({c.repo for c in self.sched.children.values() if c.repo not in current.served}):
            if not configured(self.cfg, repo):
                continue
            if repo in current.refused and repo not in current.refused_security:
                log_line(f"{repo} is no longer served ({current.refused[repo]}): its children expire on their own")
                continue
            if repo not in current.refused and self._owner_listing_failed(repo):
                # Unknown, not refused: assigned children keep their jobs, but a waiting
                # child is cheap to stop and could otherwise take a job we cannot vet.
                for name in self.sched.stop_unassigned(repo):
                    log_line(f"stopping {name}: waiting child of {repo}, whose owner listing failed")
                continue
            self._stop_waiting(repo)

    def _guard_unserved(self, full: str, scan: RepoScan) -> None:
        """Apply the fork-head guard's reading of a repository that is not served but still has
        children. Fresh evidence (a fork-headed run, or the repository turned public) is a
        security matter whatever made the repository unserved, so it stops the same children a
        security drop does; a standing security hold keeps applying that."""
        if scan.error:
            log_line(f"ERR guarding {full}: {scan.error}")
            return
        if scan.dropped_security:
            if full not in self._holds:
                log_line(f"{full} is not served but has children, and now has: {scan.dropped}")
            refused = self.directory.current.refused
            if full in refused:
                self.directory.current.refused_security.add(full)
            self._security_stop(full, scan)
        elif full in self._holds:
            self._security_stop(full, scan)

    # -- one scan cycle
    def scan_cycle(self, select: Optional[Callable[[], Iterable[str]]] = None,
                   discover: Optional[bool] = None, only: Optional[Iterable[str]] = None) -> Dict[str, RepoScan]:
        """Discover when asked (by default: when the last full listing is DISCOVERY_SECONDS old),
        scan, guard, start children. `select` (called after any discovery, so a catch-up sees new
        repositories) names the few repositories to scan (default: every served one); `only` makes
        the discovery re-list just those owners and repositories (it then does not count as the
        full listing). Every unserved repository with children is guarded in every cycle."""
        started = self.clock()
        self.last_scan_at = started
        rate_wait = 0.0
        listing_hard = False
        if discover is None:
            discover = started - self.last_discovery >= DISCOVERY_SECONDS or not self.directory.current.fetched_at
        if discover:
            if only is None:
                current = self.directory.refresh()
                self.last_discovery = started
                # A full listing settles every earlier 404 (the scans of this cycle run after it, so
                # each pending re-list is older): a repository that answers 404 again, in this very
                # cycle too, may be re-listed soon once more.
                self._notfound_relisted = set()
            else:
                current = self.directory.refresh(only=only)
            for owner, error in current.errors.items():
                log_line(f"ERR listing {owner}: {error}")
            rate_wait = max(rate_wait, current.retry_after)
            listing_hard = bool(set(current.errors) - current.rate_limited)
            self._stop_unserved()
        served = self.directory.current.served
        if select is None:
            repos = sorted(served)
        else:
            lookup = {name.lower(): name for name in served}
            repos = sorted({lookup[name.lower()] for name in select() if name.lower() in lookup})
        scans = scan_all(self.scanner, repos)
        # keep the newest reading of each served repository for `status`, and when it was taken
        self.last_scans = {full: scan for full, scan in self.last_scans.items() if full in served}
        self.last_scans.update(scans)
        self.scan_times = {full: at for full, at in self.scan_times.items() if full in self.last_scans}
        self.scan_times.update({full: started for full in scans})
        jobs: List[QueuedJob] = []
        for full, scan in scans.items():
            if scan.dropped:
                self._drop(full, scan)
            elif scan.error and scan.status == 404:
                # The repository or its runs answered 404 (deleted, renamed, no longer readable, or a
                # passing glitch). GitHub answered, so it is no outage. It is not served (its children
                # expire, the guard watches them) until it is listed again: once soon, then (it keeps
                # answering 404) at the next full listing.
                self.directory.drop(full, f"not found when scanned ({scan.error})", security=False)
                if self._relist_soon(full, started):
                    log_line(f"ERR scanning {full}: {scan.error}; not served until it is listed again "
                             f"in {DISCOVERY_MIN_GAP_SECONDS:.0f}s")
                else:
                    log_line(f"ERR scanning {full}: {scan.error} (again); not served until the next listing")
            elif scan.error:
                if scan.rate_limited:
                    rate_wait = max(rate_wait, scan.retry_after or 60.0)
                log_line(f"ERR scanning {full}: {scan.error}")
            else:
                jobs.extend(scan.jobs)
        self._note_login(scans, discover)
        # The fork-head guard: a repository that is not served (refused or dropped, for any
        # reason, or simply unknown after a failed listing) but still has children is checked for
        # a fork-headed run in every cycle, until its children are gone. A security refusal that
        # came first, or a drop for another reason, must not end the guard.
        guarded = sorted({c.repo for c in self.sched.children.values() if not c.terminating}
                         - set(self.directory.current.served)
                         - {full for full, scan in scans.items() if scan.runs_checked})
        self.last_guards = scan_all(self.scanner, guarded, scan=self.scanner.guard_repo) if guarded else {}
        for full, guard in self.last_guards.items():
            if guard.error and guard.rate_limited:
                rate_wait = max(rate_wait, guard.retry_after or 60.0)
            self._guard_unserved(full, guard)
        self._note_guard_retry()
        with_children = {c.repo for c in self.sched.children.values()}
        for full in [repo for repo in self._holds if repo in self.directory.current.served or repo not in with_children]:
            del self._holds[full]
        self._reachability(scans, discover and not listing_hard, listing_hard)
        self._note_retries(scans)
        self._check_sustained()
        if self._stop_signal is None:
            for repo, lane in self.sched.plan(jobs, started):
                try:
                    child = self.sched.start(repo, lane)
                except Exception as error:  # EMFILE, ENOENT...: back the pair off, keep the cycle
                    self._tick_error(f"starting a {lane} child for {repo}", error)
                    self.sched.note_start_failure(repo, lane)
                    continue
                log_line(f"start {child.name} lane={lane} repo={repo} "
                         f"({len(self.sched.children)}/{self.cfg.max_jobs} children)")
        self._note_backlog(scans, jobs, started)
        if rate_wait > 0:
            rate_wait = min(rate_wait, MAX_RATE_WAIT_SECONDS)
            self.rate_block_until = self.clock() + rate_wait
            log_line(f"GitHub asked us to wait {rate_wait:.0f}s; every scan waits until then (nothing is dropped)")
        return scans

    def _note_guard_retry(self) -> None:
        """A guard reading of an unserved repository with children that failed is read again on
        the retry ladder (10 s doubling to 5 min) while the children live, since no event may
        come; one clean round of guard readings ends it."""
        if any(guard.error for guard in self.last_guards.values()):
            self._guard_failures += 1
            self._guard_retry_at = self.clock() + self._retry_delay(self._guard_failures)
        elif self.last_guards or not self._unserved_with_children():
            self._guard_failures, self._guard_retry_at = 0, None

    def _unserved_with_children(self) -> set:
        served = {name.lower() for name in self.directory.current.served}
        return {c.repo for c in self.sched.children.values() if not c.terminating and c.repo.lower() not in served}

    def _relist_soon(self, full: str, now: float) -> bool:
        """Arrange for `full`, unserved after a 404, to be listed again after
        DISCOVERY_MIN_GAP_SECONDS, unless that was already done since the last full listing."""
        if full in self._notfound_relisted:
            return False
        self._notfound_relisted.add(full)
        self._relist_at[full] = now + DISCOVERY_MIN_GAP_SECONDS
        return True

    def _note_login(self, scans: Dict[str, RepoScan], discover: bool) -> None:
        """GitHub rejecting the dispatcher's own login (HTTP 401 on every scan of the cycle, or on a
        listing) is logged loudly, at most every AUTH_DOWN_LOG_SECONDS; a clean scan ends it."""
        rejected = bool(scans) and all(scan.status == 401 for scan in scans.values())
        if rejected or (discover and self.directory.current.unauthorized):
            self._log_login_rejected()
        elif any(not scan.error for scan in scans.values()):
            self._auth_down_logged_at = None  # the login works: a later rejection is logged at once

    def _log_login_rejected(self) -> None:
        """A revoked, expired or logged-out main login. A restart cannot fix it, so it never
        counts toward exit 75 (the forwarders stay up and serving resumes with the next
        scan once `gh auth login` is redone); it is logged as DOWN instead."""
        now = self.clock()
        if self._auth_down_logged_at is not None and now - self._auth_down_logged_at < AUTH_DOWN_LOG_SECONDS:
            return
        self._auth_down_logged_at = now
        log_line("ERR GitHub rejects the dispatcher's login (HTTP 401): the pool is DOWN, NOTHING is served "
                 "and no child can mint a runner until `gh auth login` is redone for this user "
                 "(check with `gh auth status`)")

    @staticmethod
    def _outage_like(scan: RepoScan) -> bool:
        """A failure that may mean GitHub (or the network) is down: no HTTP answer, or a 5xx.
        A 4xx or a rate limit is GitHub answering."""
        return bool(scan.error) and not scan.rate_limited and not scan.dropped \
            and (not scan.status or scan.status >= 500)

    def _github_down(self) -> bool:
        """Confirm an outage before it counts toward exit 75, with `GET rate_limit` (it
        costs nothing against the limit). Any answer below 500, a rate limit included, means
        GitHub is up and the failures are the repositories' own."""
        try:
            self.client.get("rate_limit")
        except GhError as error:
            if error.status == 401:
                self._log_login_rejected()
            return not error.rate_limited and (not error.status or error.status >= 500)
        except Exception:
            return True
        return False

    def _reachability(self, scans: Dict[str, RepoScan], listed: bool, listing_hard: bool) -> None:
        """The exit-75 evidence. A cycle scans a few repositories at a time, so one repository
        whose endpoint keeps failing must not read as "GitHub unreachable". Any answer from GitHub
        (a clean scan, a 4xx, a listing, a rate limit) clears it. Only failures with no HTTP
        answer or a 5xx count, and only once scans of two distinct repositories failed in a row
        (across cycles), or every served repository's did, or a listing failed too (or failed
        with nothing served); even then `GET rate_limit` must fail too before it counts."""
        failed = {full.lower() for full, scan in scans.items() if self._outage_like(scan)}
        answered = any(not self._outage_like(scan) for scan in scans.values())
        if answered or listed:
            self.error_since = None
            self._failed_repos.clear()
            return
        if not failed and not listing_hard:
            return  # nothing was read: no evidence either way
        self._failed_repos |= failed
        served = {name.lower() for name in self.directory.current.served}
        if len(self._failed_repos) >= 2 or (served and served <= self._failed_repos) \
                or (listing_hard and (failed or not served)):
            if self._github_down():
                self.error_since = self.error_since or self.clock()
            else:  # GitHub answers: those repositories fail on their own (retried on the ladder)
                self.error_since = None
                self._failed_repos.clear()

    def _retry_delay(self, failures: int) -> float:
        return float(min(RETRY_MAX_SECONDS, RETRY_MIN_SECONDS * (2 ** max(0, failures - 1))))

    def _note_retries(self, scans: Dict[str, RepoScan]) -> None:
        """A repository whose scan failed (5xx, a timeout, a rate limit) is scanned again
        after a growing delay, so the hint, catch-up or backlog entry that asked for it is never
        lost, and a failing repository is never rescanned every tick."""
        now = self.clock()
        for full, scan in scans.items():
            if scan.error and not scan.dropped:
                self._retry_count[full] += 1
                self._retry[full] = now + self._retry_delay(self._retry_count[full])
            else:
                self._retry.pop(full, None)
                self._retry_count.pop(full, None)

    def _note_backlog(self, scans: Dict[str, RepoScan], jobs: List[QueuedJob], started: float) -> None:
        """Remember the scanned repositories whose queued jobs the plan could not cover (caps full,
        admission closed, a pair backing off), so they are rescanned when that changes rather
        than on a timer. A repository read cleanly with nothing left over leaves the backlog."""
        wanted: Dict[Tuple[str, str], int] = collections.Counter((job.repo, str(job.lane)) for job in jobs if job.lane)
        covering: Dict[Tuple[str, str], int] = collections.Counter(
            child.pair for child in self.sched.children.values() if child.covers(started))
        for full, scan in scans.items():
            if scan.error:
                if full in self._backlog and full in self._retry:
                    self._backlog[full] = self._retry[full]  # kept, and not due again before the retry
                continue
            short = [pair for pair, count in wanted.items() if pair[0] == full and count > covering[pair]]
            if not short or scan.dropped:
                self._backlog.pop(full, None)
                continue
            ends = [self.sched.backoff_until.get(pair, 0.0) for pair in short]
            backed_off = all(end > started for end in ends)
            self._backlog[full] = min(ends) if backed_off else 0.0

    def _backlog_due(self, now: float) -> set:
        """Backlog repositories worth a rescan now: after a child exited (a slot may be free) or
        admission reopened, all of them that are not waiting out a backoff or a failed scan's
        retry; and those whose backoff or retry just ended."""
        if not self._backlog:
            self._capacity_freed = False
            return set()
        due = {full for full, until in self._backlog.items() if 0.0 < until <= now}
        freed = self._capacity_freed and self.sched.has_room()
        if not freed and self.sched.admission_closed and now >= self._admission_recheck_at:
            self._admission_recheck_at = now + ADMISSION_RECHECK_SECONDS  # a local check, no GitHub call
            freed = bool(self.sched.admission())
        if freed:
            due |= {full for full, until in self._backlog.items() if until <= now}
        self._capacity_freed = False
        return due

    def _prune_unserved(self) -> None:
        """Forget what would rescan a repository that is no longer served (a scan selects only
        served ones, so such an entry could only trigger empty cycles). Its children, if any, stay
        under the fork-head guard, which follows the children, not these."""
        served = {name.lower() for name in self.directory.current.served}
        for table in (self._backlog, self._retry, self._retry_count, self._hinted, self._recheck):
            for full in [full for full in table if full.lower() not in served]:
                if table is self._hinted:
                    self.hint_outcomes["dropped"] += len(self._hinted[full])
                del table[full]

    def _listing_failed_for(self, target: Any) -> bool:
        """The latest listing of `target`'s repositories (its organization, or the repository) failed."""
        return str(target.name).lower() in {key.lower() for key in self.directory.current.errors}

    def _sync_recheck(self, full: str) -> None:
        """Set the repository's next recheck to its earliest due hint (none left: no recheck)."""
        dues = [hint.due for hint in self._hinted.get(full, {}).values() if hint.due > 0]
        if dues:
            self._recheck[full] = min(dues)
        else:
            self._recheck.pop(full, None)
        if not self._hinted.get(full):
            self._hinted.pop(full, None)

    def _note_hints(self, scans: Dict[str, RepoScan]) -> None:
        """A clean scan that lists a hinted job settles it (a repository that stops being served
        drops its hints in _prune_unserved). One that does not list it may have come before
        GitHub's run listings caught up with the event: the job is rechecked on
        HINT_RECHECK_LADDER until HINT_WINDOW_SECONDS after its event, then dropped. A scan before
        a hint's recheck is due (another hint's, a catch-up) does not move it along the ladder. A
        failed scan keeps every hint (the retry rescans)."""
        now = self.clock()
        for full, scan in scans.items():
            hints = self._hinted.get(full)
            if not hints or scan.error:
                continue
            seen = {job.job_id for job in scan.jobs + scan.skipped}
            for job_id, hint in list(hints.items()):
                if job_id in seen:
                    self.hint_outcomes["listed"] += 1
                    del hints[job_id]
                elif hint.due > now:
                    continue
                elif now - hint.seen_at >= HINT_WINDOW_SECONDS:
                    self.hint_outcomes["expired"] += 1
                    del hints[job_id]
                    log_line(f"hint {full} job {job_id}: still not listed {int(now - hint.seen_at)}s after "
                             "its event; left to the next catch-up")
                else:
                    step = HINT_RECHECK_LADDER[min(hint.misses, len(HINT_RECHECK_LADDER) - 1)]
                    hint.misses += 1
                    hint.due = min(now + step, hint.seen_at + HINT_WINDOW_SECONDS)
            self._sync_recheck(full)

    def _read_hinted(self, repos: set, now: float) -> set:
        """Before a recheck rescans a repository, read each of its due hinted jobs directly
        (`GET repos/{repo}/actions/jobs/{id}`, conditional): one that is in progress or completed
        (taken by another runner, cancelled) is settled with no scan, and so is one that answers
        404 at a second due recheck (a single 404 may be GitHub's lag too, and a wrong "gone"
        would leave the job to the hourly catch-up). Any other answer or failure leaves the scan
        to decide. Returns the repositories still to rescan.
        This read never serves a job: a JIT runner of the repository takes ANY queued job that
        fits its labels, so only the scan, which reads every active run's head repository (the
        very listing that lags), may start a child."""
        still = set()
        for full in repos:
            hints = self._hinted.get(full, {})
            for job_id, hint in list(hints.items()):
                if not 0 < hint.due <= now:
                    continue
                try:
                    body = self.client.get(f"repos/{full}/actions/jobs/{job_id}", conditional=True).body
                except GhError as error:
                    if error.status == 404:
                        # Only a 404 at a later recheck counts: a cycle that raised retries the
                        # same recheck seconds later, which is no evidence the job is gone.
                        if hint.not_found_due and hint.not_found_due != hint.due:
                            self.hint_outcomes["gone"] += 1
                            del hints[job_id]
                        else:
                            hint.not_found_due = hint.due
                    continue
                except Exception:  # an unreadable answer: the scan decides
                    continue
                status = str(body.get("status", "")).lower() if isinstance(body, dict) else ""
                if status in ("in_progress", "completed"):
                    self.hint_outcomes["taken"] += 1
                    del hints[job_id]
            self._sync_recheck(full)
            if 0 < self._recheck.get(full, 0.0) <= now:
                self.scanner.forget(full)
                still.add(full)
        return still

    def _served_name(self, full: str) -> Optional[str]:
        lowered = full.lower()
        return next((name for name in self.directory.current.served if name.lower() == lowered), None)

    def _on_event(self, event: Any) -> None:
        """One routed `workflow_job` event: a hint, never a decision.
          - Any event (any action, any labels) of a repository with live children asks for the
            fork-head guard: a served repository is scanned (the scan reads the run heads before
            it serves anything), an unserved one is guarded. This is the guard's only trigger
            besides catch-ups: a fork run's own events (queued, in_progress) reach us this way.
          - `queued` with labels of a lane scans that repository (a hint); a `queued` job of an
            organization repository the directory does not know yet triggers one discovery first.
          - Anything else (a `completed` of a repository without children: the freed slot is seen
            locally when the child exits) costs nothing.
        Only a lane job ever starts a child, whatever triggered the scan."""
        action = str(getattr(event, "action", ""))
        self.events_seen[action or "other"] += 1
        repo = str(getattr(event, "repo", ""))
        if not REPO_RE.match(repo):
            return
        served = self._served_name(repo)
        if any(c.repo.lower() == repo.lower() for c in self.sched.children.values()):
            self._guard.add(served or repo)
        if action != "queued":
            return
        lane = lane_for_labels(getattr(event, "labels", ()))
        if not lane:
            return
        if served:
            self._requested.add(served)
            job_id = int(getattr(event, "job_id", 0) or 0)
            if job_id > 0:
                self._hinted.setdefault(served, {}).setdefault(job_id, Hint(seen_at=self.clock()))
            return
        current = self.directory.current
        known = {name.lower() for name in current.refused} | {name.lower() for name in self.cfg.exclude_repos}
        target = self.push.covering(repo)
        if repo.lower() not in known and configured(self.cfg, repo) and target is not None and target.kind == "org" \
                and not any(c.repo.lower() == repo.lower() for c in self.sched.children.values()):
            self._unknown.add(repo)

    def push_tick(self) -> None:
        """The dispatcher's only way to GitHub, and nothing in it is a timer. A scan runs only when
        something happened: a hint (a queued lane event), a guard request (any event of a repository
        with live children), a forwarder (re)established or rotated (catch-up), a backlog that
        capacity may now fit, a failed scan's or guard reading's retry, a hinted job the last scan
        did not list yet (`_recheck`), an unknown repository, a failed listing's retry, or a
        repository that answered 404. With none of these, an idle pool and one whose VMs run alike
        make no call at all. Nothing asked for is lost to a failure: a repository whose scan failed
        is retried (`_retry`), a catch-up whose listing failed waits until that listing succeeds,
        and when the whole cycle raises, its hints, guard requests and catch-ups are kept.
        Only a catch-up re-lists every owner (when the last full listing is DISCOVERY_SECONDS old),
        and a catch-up also retries listings GitHub refused (a 4xx: SAML SSO, gone); a transient
        failure, an unknown repository or a 404 re-lists just the owners and repositories concerned."""
        now = self.clock()
        signals = self.push.poll()
        for target in signals.established:
            self._catchup[target.key] = target
            self._catchup_waiting.pop(target.key, None)
        for event in signals.events:
            self._on_event(event)
        if self._stop_signal is not None or (self.sched.stopping and self.exit_code is None):
            return
        if now < self.rate_block_until or now < self._push_retry_at:
            return  # everything waits; nothing is forgotten
        current = self.directory.current
        if current.fetched_at:
            self._prune_unserved()
        since = now - self.last_discovery
        full = not current.fetched_at or bool(self._catchup and since >= DISCOVERY_SECONDS) or self._relist_all
        only: set = set()
        unknown = set(self._unknown)
        # an unknown repository whose owner listing failed waits for that listing's own retry
        asking = {repo for repo in unknown if not self._owner_listing_failed(repo)}
        if asking and now - self._last_unknown_refresh >= DISCOVERY_MIN_GAP_SECONDS \
                and since >= DISCOVERY_MIN_GAP_SECONDS:
            only |= {repo.split("/")[0] for repo in asking}
            self._last_unknown_refresh = now
        # A failed listing is retried: on the backoff ladder when it may clear by itself (no answer,
        # a 5xx, a rate limit); with the next catch-up when GitHub refused it (a 4xx: SAML SSO, gone).
        transient = {key for key in current.errors if key in current.transient}
        persistent = set(current.errors) - transient
        if transient and now >= self._listing_retry_at:
            only |= transient
        if persistent and self._catchup:
            only |= persistent
        only |= {repo for repo, at in self._relist_at.items() if at <= now}  # unserved after a 404
        relist = bool(current.fetched_at and current.errors) and bool(only & set(current.errors))
        discover = full or bool(only)
        tried = None if full else {key.lower() for key in only}
        guard_due = self._guard_retry_at is not None and now >= self._guard_retry_at
        backlog = self._backlog_due(now)
        retry = {full_name for full_name, at in self._retry.items() if at <= now}
        recheck = {full_name for full_name, at in self._recheck.items() if at <= now}
        if recheck:
            recheck = self._read_hinted(recheck, now)  # a job read as taken or gone needs no rescan
        waiting = dict(self._catchup_waiting) if discover else {}
        if not (discover or self._requested or self._guard or self._catchup or guard_due
                or backlog or retry or recheck):
            return
        catchup = dict(self._catchup)
        requested = set(self._requested)
        guard = set(self._guard)
        # A discovery can make a repository served (its fork setting turned off, admin granted, a
        # listing that failed succeeding): it is scanned at once, as no event of its own may come.
        # Not on the first discovery: the catch-up of each forwarder coming up covers those.
        before = {name.lower() for name in current.served} if current.fetched_at else None

        def select() -> set:
            # an unserved name in `guard` is guarded by the cycle itself (it has children)
            chosen = requested | guard | backlog | retry | recheck
            # a catch-up that waited for its listing runs once that listing succeeded
            resumed = {key: target for key, target in waiting.items() if not self._listing_failed_for(target)}
            for target in list(catchup.values()) + list(resumed.values()):
                chosen |= {name for name in self.directory.current.served if target.covers(name)}
            chosen |= {name for name in unknown if self._served_name(name)}
            if discover and before is not None:
                fresh = {name for name in self.directory.current.served if name.lower() not in before}
                if fresh:
                    self.scan_counts["newly-served"] += 1
                chosen |= fresh
            return chosen

        for name, flag in (("hint", requested), ("guard", guard or guard_due), ("catchup", catchup),
                           ("backlog", backlog), ("retry", retry), ("recheck", recheck),
                           ("discovery", discover), ("relist", relist)):
            if flag:
                self.scan_counts[name] += 1
        self._requested.clear()
        self._guard.clear()
        self._catchup.clear()
        for full_name in recheck:
            self._recheck.pop(full_name, None)
        try:
            scans = self.scan_cycle(select, discover=discover, only=None if full else only)
        except Exception:
            # Keep what was asked for, and wait a growing delay before trying again.
            self._requested |= requested
            self._guard |= guard
            for key, target in catchup.items():
                self._catchup.setdefault(key, target)
            for full_name in recheck:
                self._recheck.setdefault(full_name, now)
            if backlog:
                self._capacity_freed = True  # the freed slot's rescan is not lost either
            self._push_failures += 1
            self._push_retry_at = self.clock() + self._retry_delay(self._push_failures)
            raise
        self._push_failures = 0
        if full:
            self._relist_all = False  # a failed cycle keeps it: the reload's listing is retried
        if discover:
            self._after_listing(tried, unknown, now)
        self._prune_unserved()  # no longer served: the guard watches any children it has
        self._note_hints(scans)
        for key, target in list(catchup.items()) + list(waiting.items()):
            if self._listing_failed_for(target):
                self._catchup_waiting[key] = target  # not every repository of it is known yet
            else:
                self._catchup_waiting.pop(key, None)
                self.push.note_catchup(target, now)

    def _after_listing(self, tried: Optional[set], unknown: set, started: float) -> None:
        """After a full (`tried` None) or partial listing that started at `started`: settle the
        unknown repositories it answered for, and set when a transient listing failure is tried
        again (a refused one waits for the next catch-up)."""
        current = self.directory.current
        # An unknown repository is forgotten once a discovery settled it, but never while its
        # owner's listing failed: it is asked about again once that listing is retried.
        self._unknown = {name for name in self._unknown
                         if name not in unknown or self._owner_listing_failed(name)
                         or (tried is not None and name.split("/")[0].lower() not in tried)}
        # A re-list asked for by a 404 of this very cycle (its scans run after the listing) is
        # kept; an earlier one is settled by this listing when it covered that repository.
        fresh_from = started + DISCOVERY_MIN_GAP_SECONDS
        self._relist_at = {name: at for name, at in self._relist_at.items()
                           if at >= fresh_from or (tried is not None and name.lower() not in tried)}
        # The ladder steps only when a transient failure was itself tried again (a partial listing
        # of something else must not push its retry back), and resets once none is left.
        transient_now = {key for key in current.errors if key in current.transient}
        if transient_now and (tried is None or {key.lower() for key in transient_now} & tried):
            self._listing_failures += 1
            self._listing_retry_at = self.clock() + self._retry_delay(self._listing_failures)
        elif not transient_now:
            self._listing_failures, self._listing_retry_at = 0, 0.0

    def tick(self) -> None:
        """One pass. It never raises: a failure here is logged, and a failed scan
        cycle counts toward the sustained-failure rule; the children keep running."""
        if self._reload_requested and self._stop_signal is None:
            self.reload()  # never raises
        try:
            for child, code in self.sched.observe():
                assigned = "assigned" if child.assigned_at is not None else "never assigned"
                rc = "unknown (adopted)" if child.adopted else code  # an adopted exit status cannot be read
                log_line(f"exit {child.name} lane={child.lane.label} rc={rc} ({assigned}; log {child.log_path})")
                self._capacity_freed = True
                served = self._served_name(child.repo)
                if served and child.assigned_at is None and not child.terminating:
                    # It never took its job (clone, JIT or ssh failure, an idle timeout): that job
                    # may still be queued, and no event will say so. Rescan once its pair may start
                    # (only a served repository: nothing else would be scanned for it).
                    self._backlog.setdefault(served, self.sched.backoff_until.get(child.pair, 0.0))
                if not leaves_no_registration(child, code):
                    self._reap_candidates[child.repo] = self.clock()  # it may have left a registration
        except Exception as error:
            self._tick_error("observing children", error)
        try:
            for key in self.push.retire(self._unconfigured_child_repos(self.cfg)):
                self._catchup.pop(key, None)
                self._catchup_waiting.pop(key, None)
        except Exception as error:
            self._tick_error("retiring forwarders", error)
        try:
            self.push_tick()
        except Exception as error:
            self._tick_error("push tick", error)
            if self.error_since is None:
                self.error_since = self.clock()
            self._check_sustained()
        try:
            self.reap_tick()
        except Exception as error:
            self._tick_error("reap pass", error)
        try:
            self.write_snapshot()
            if self.clock() - self.last_prune >= PRUNE_EVERY_SECONDS:
                self.last_prune = self.clock()
                prune_children(self.root, self.sched.children, self.clock())
        except Exception as error:
            self._tick_error("housekeeping", error)

    def reap_blocker(self) -> str:
        """Why no registration-reap pass may start now ('' when one may). A pass spends the
        same `gh` allowance as scanning, so it yields to everything that protects it."""
        if self.sched.stopping or self._stop_signal is not None:
            return "stopping"
        if self.clock() < self.rate_block_until:
            return "rate limited"
        if self.error_since is not None:
            return "GitHub unreachable"
        headroom = self.client.rate.headroom()
        if headroom is not None and headroom < REAP_MIN_HEADROOM:
            return "low rate headroom"
        return ""

    def reap_tick(self) -> None:
        """Collect a finished reap pass, and start the next one when it is due."""
        if self.reaper is None:
            return
        self.reaper.poll()
        if self.reaper.running or self.reap_blocker():
            return
        # A pass that finds nothing stays silent (poll() logs what it deleted and any failure); one every
        # ~90 s per host would otherwise be ~1000 log lines a day.
        # Only a child that ended badly can leave a registration behind, so the pass visits only the
        # repositories where one did, for long enough to give vm_reap its 3 passes over 900 s, and an
        # idle pool makes no reap calls at all.
        now = self.clock()
        self._reap_candidates = {repo: at for repo, at in self._reap_candidates.items()
                                 if now - at < REAP_CANDIDATE_SECONDS}
        served = [full for full in self.directory.current.served if full in self._reap_candidates]
        if not served:
            return
        self.reaper.start(served, {c.repo for c in self.sched.children.values()})

    def startup(self) -> None:
        """Before serving: adopt live children of a previous process, then remove what
        crashed ones left behind. Neither may stop the dispatcher from starting."""
        try:
            self.sched.adopt(alive=self.adopt_alive, log=log_line)
        except Exception as error:
            self._tick_error("adopting children", error)
        self._reap_candidates.update(recent_child_repos(self.root, self.clock(), REAP_CANDIDATE_SECONDS))
        try:
            reap_leftovers(self.root, self.tart, alive=self.alive, log=log_line, born=self.born,
                           protect=list(self.sched.children))
            prune_children(self.root, self.sched.children, self.clock())
            self.last_prune = self.clock()
        except Exception as error:
            self._tick_error("reaping leftovers", error)

    def stop_push(self) -> None:
        """Stop every forwarder (and the receiver): their hooks go with them. Never raises."""
        try:
            self.push.shutdown()
        except Exception as error:
            self._tick_error("stopping forwarders", error)

    def run(self) -> int:
        self.startup()
        log_line(f"dispatcher up commit={self.commit} max_jobs={self.cfg.max_jobs} "
                 f"discovery=push (no polling) root={self.root} children_adopted={len(self.sched.children)} "
                 f"spawn={spawn_mode()}")
        if _spawn_libc() is None:
            log_line("WARNING: children are started with plain Popen, not with the macOS responsibility "
                     "disclaimed: under launchd their ssh to a VM can fail with 'No route to host'")
        while True:
            if self._stop_signal is not None:
                log_line(f"signal {self._stop_signal}: stopping children and forwarders")
                # Children first: launchd's exit timeout must not run out on slow forwarders
                # before every child has been told to delete its VM and registration.
                try:
                    self.sched.terminate_all()
                except Exception as error:
                    self._tick_error("shutdown", error)
                self.stop_push()
                if self.reaper is not None:
                    self.reaper.stop()
                try:
                    self.sched.shutdown()
                except Exception as error:
                    self._tick_error("shutdown", error)
                self.write_snapshot(final=True)
                return 128 + self._stop_signal
            self.tick()
            # Never exit while children run: a sustained-failure exit waits for them.
            if self.exit_code is not None and not self.sched.children:
                self.stop_push()
                if self.reaper is not None:
                    self.reaper.stop()
                self.write_snapshot(final=True)
                return self.exit_code
            self.sleep(1.0)

    # -- status snapshot
    def snapshot(self, final: bool = False) -> Dict[str, Any]:
        current = self.directory.current
        return {
            "pid": os.getpid(), "pid_started": self.pid_started, "running": not final, "commit": self.commit,
            "started_at": self.started_at, "updated_at": self.clock(),
            # `reload_signal` tells `tartci owners reload` this process handles it (an older one dies of it)
            "config": {"path": self.config_path, "loaded_at": self.config_loaded_at,
                       "reload_signal": RELOAD_SIGNAL, "generation": self.reload_generation,
                       "last_reload": self.last_reload},
            "max_jobs": self.cfg.max_jobs, "macos_cap": self.sched.macos_cap,
            "vm_size": self.cfg.vm_size_view(),
            "admitting": not self.sched.stopping, "tick_errors": self.tick_errors,
            "children": [{"name": c.name, "lane": c.lane.label, "repo": c.repo, "pid": c.proc.pid,
                          "phase": c.phase, "assigned": c.assigned_at is not None, "adopted": c.adopted,
                          "age_s": int(self.clock() - c.started_at)} for c in self.sched.children.values()],
            "repositories": {"served": sorted(current.served), "refused": current.refused,
                             "listing_errors": current.errors},
            "queued": {full: len(s.jobs) for full, s in self.last_scans.items() if s.jobs},
            # a reading is only as fresh as its last scan, which may be long ago
            "queued_age_s": {full: int(self.clock() - self.scan_times[full]) for full, s in self.last_scans.items()
                             if s.jobs and full in self.scan_times},
            "guarded": sorted(self.last_guards),  # unserved repositories still watched for fork-headed runs
            "scan_errors": {full: s.error for full, s in self.last_scans.items() if s.error},
            "backoff": {f"{repo}|{lane}": int(until - self.clock())
                        for (repo, lane), until in self.sched.backoff_until.items() if until > self.clock()},
            "rate": {"remaining": self.client.rate.remaining, "limit": self.client.rate.limit,
                     "headroom": self.client.rate.headroom(), "requests": getattr(self.client, "requests", 0),
                     "not_modified": getattr(self.client, "not_modified", 0),
                     "note": (f"GitHub asked us to wait; no scan for {int(self.rate_block_until - self.clock())}s"
                              if self.rate_block_until > self.clock() else "")},
            "reap": self.reaper.summary() if self.reaper is not None else None,
            "spawn": spawn_mode(),
            "spawn_error": {kind: dict(rec) for kind, rec in LAST_SPAWN_ERROR.items()} or None,
            "discovery": self.discovery_summary(),
        }

    def discovery_summary(self) -> Dict[str, Any]:
        summary: Dict[str, Any] = {"mode": "push",
                                   "last_discovery_at": self.last_discovery or None,
                                   "last_scan_at": self.last_scan_at or None,
                                   "scans": dict(self.scan_counts), "events": dict(self.events_seen),
                                   "backlog": sorted(self._backlog), "retry": sorted(self._retry),
                                   "hints": {full: len(hints) for full, hints in sorted(self._hinted.items())},
                                   "hint_outcomes": dict(self.hint_outcomes),
                                   "reap_candidates": sorted(self._reap_candidates)}
        try:
            summary["push"] = self.push.summary()
        except Exception as error:  # status must never break the loop
            summary["push"] = {"error": f"{type(error).__name__}: {error}"}
        return summary

    def write_snapshot(self, final: bool = False) -> None:
        path = os.path.join(self.root, "state", "dispatcher.json")
        try:
            ensure_private_dir(os.path.dirname(path))
            write_private_json(path, self.snapshot(final))
        except OSError:
            pass


# ------------------------------------------------------------------------- CLI


def default_root() -> str:
    return os.environ.get("TARTCI_OWNERS_ROOT") or os.path.join(os.path.expanduser("~"), ".tartci", "owners")


def tartci_root_dir() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def format_dry_run(cfg: Config, repo_set: RepoSet, scans: Dict[str, RepoScan]) -> Tuple[List[str], int]:
    """Lines for `dry-run`, and the count of failed scans/listings."""
    lines: List[str] = []
    errors = len(repo_set.errors)
    owners = list(cfg.owners)
    extras = [r for r in cfg.repos if r.split("/")[0].lower() not in {o.lower() for o in owners}]
    groups: List[Tuple[str, List[str]]] = [(owner, [f for f in sorted(repo_set.served)
                                                   if f.split("/")[0].lower() == owner.lower()]) for owner in owners]
    if extras:
        groups.append(("(extra repos)", [f for f in sorted(repo_set.served)
                                          if f.split("/")[0].lower() not in {o.lower() for o in owners}]))
    for owner, names in groups:
        refused = [f for f in repo_set.refused if f.split("/")[0].lower() == owner.lower()] if owner in owners else []
        lines.append(f"owner {owner}: {len(names)} private repositories served, {len(refused)} refused")
        if owner in repo_set.errors:
            lines.append(f"  ERR listing {owner}: {repo_set.errors[owner]}")
        for full in refused:
            lines.append(f"  refused {full}: {repo_set.refused[full]}")
        for full in names:
            scan = scans.get(full)
            if scan is None:
                continue
            if scan.error:
                errors += 1
                lines.append(f"  {full}: ERR {scan.error}")
                continue
            if scan.dropped:
                lines.append(f"  {full}: dropped ({scan.dropped})")
                continue
            if not scan.jobs and not scan.skipped:
                continue
            lines.append(f"  {full}: {len(scan.jobs)} queued job(s) to serve")
            for job in sorted(scan.jobs, key=lambda j: (j.created_at, j.job_id)):
                lines.append(f"    would serve job {job.job_id} (run {job.run_id}, {job.name!r}) "
                             f"labels={list(job.labels)} -> lane {job.lane}")
            for job in scan.skipped:
                lines.append(f"    not served job {job.job_id} ({job.name!r}) labels={list(job.labels)}: "
                             "not a subset of {self-hosted, one lane}")
    return lines, errors


def cmd_dry_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    env = gh_env()
    problem = check_gh_auth(cfg.gh_cli, env)
    if problem:
        print(f"ERR {problem}", file=sys.stderr)
    client = GhClient(cfg.gh_cli, env=env)
    directory = Directory(client, cfg)
    scanner = Scanner(client)
    import owners_push  # noqa: PLC0415

    push_lines: List[str] = []
    for owner, error in owners_push.check_owner_types(client, cfg.owners).items():
        push_lines.append(f"push: ERR cannot tell the account type of {owner}: {error}")
    try:
        owners_push.read_forwarder_token(cfg.forwarder_gh_config_dir)
        login = f"forwarder login: {cfg.forwarder_gh_config_dir} (token found; not shown)"
    except owners_push.PushError as error:
        login = f"forwarder login: ERR {error}"
    binary = owners_push.forwarder_binary(os.path.expanduser("~"))
    push_lines.append(f"push: {login}; runs {binary or cfg.gh_cli + ' webhook forward'}")
    for target in owners_push.targets_for(cfg):
        push_lines.append(f"push: would run a forwarder for {target.label}")
    try:
        repo_set = directory.refresh()
    except GhError as error:
        print(f"ERR discovery failed: {error}", file=sys.stderr)
        return 3
    scans: Dict[str, RepoScan] = {}
    for _ in range(max(1, args.scans)):
        scans = scan_all(scanner, sorted(repo_set.served))
    lines, errors = format_dry_run(cfg, repo_set, scans)
    lines = push_lines + lines
    served_jobs = sum(len(s.jobs) for s in scans.values())
    skipped_jobs = sum(len(s.skipped) for s in scans.values())
    lines.append(f"dry-run: {len(repo_set.served)} repositories served, {len(repo_set.refused)} refused, "
                 f"{served_jobs} queued job(s) would be served, {skipped_jobs} queued job(s) not served, "
                 f"{errors} error(s); nothing started, nothing minted")
    lines.append(format_vm_size(cfg.vm_size_view()))
    lines.append(f"requests={client.requests} not_modified={client.not_modified} "
                 f"rate_remaining={client.rate.remaining}/{client.rate.limit}")
    if args.json:
        print(json.dumps({"served": sorted(repo_set.served), "refused": repo_set.refused,
                          "errors": repo_set.errors, "vm_size": cfg.vm_size_view(),
                          "jobs": [dataclasses.asdict(j) for s in scans.values() for j in s.jobs]}, indent=2))
    else:
        print("\n".join(lines))
    return 3 if errors else 0


def take_run_lock(root: str) -> Optional[int]:
    """The single-instance lock of `run`: an exclusive, non-blocking flock on <root>/state/run.lock,
    held (the returned descriptor kept open, close-on-exec so no child or forwarder inherits it)
    for the life of the process. None when another process holds it."""
    ensure_private_dir(root)
    ensure_private_dir(os.path.join(root, "state"))
    path = os.path.join(root, "state", RUN_LOCK_FILE)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        os.close(fd)
        if error.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            return None
        raise
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode())
    return fd


def cmd_run(args: argparse.Namespace) -> int:
    root = args.root
    import owners_push  # noqa: PLC0415

    # SIGHUP's default action kills: until the dispatcher can reload, a `reload` sent now is ignored.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    # One dispatcher per pool root: a second `run` (a mistaken manual one while the service runs)
    # must not reach `stop_recorded`, which would stop the running service's forwarders.
    lock = take_run_lock(root)
    if lock is None:
        holder = ""
        try:
            with open(os.path.join(root, "state", RUN_LOCK_FILE), encoding="utf-8") as handle:
                holder = handle.read().strip()
        except OSError:
            pass
        print(f"tartci owners run: another dispatcher{f' (pid {holder})' if holder.isdigit() else ''} "
              f"already runs for {root}; nothing was changed. Stop it first "
              "(`tartci owners uninstall` for the service), or use `tartci owners status`", file=sys.stderr)
        return RUN_LOCKED_EXIT
    # A previous run's forwarders go first, whatever happens next: a config error (they would
    # otherwise keep their hooks with nothing to receive them).
    owners_push.stop_recorded(root, log=log_line)
    cfg = load_config(args.config)
    tartci_root = tartci_root_dir()
    ensure_private_dir(root)  # holds the state of jobs and their logs: owner only
    for sub in ("state", "logs", "logs/children", "logs/macos", "logs/linux", "fetchcontent-src"):
        ensure_private_dir(os.path.join(root, sub))
    os.makedirs(os.path.join(root, "cache"), exist_ok=True)  # shared with guests; the 0700 root guards it
    # The dispatcher's `gh` runs as its children's does: keyring login, no GH_TOKEN/GITHUB_TOKEN.
    env = gh_env()
    problem = check_gh_auth(cfg.gh_cli, env)
    if problem:
        log_line(f"ERR {problem}; the children authenticate the same way, so no JIT config can be minted "
                 "until `gh auth login` is done for this user (tokens in the environment are not used)")
    client = GhClient(cfg.gh_cli, env=env)
    try:
        owners_push.read_forwarder_token(cfg.forwarder_gh_config_dir)
    except owners_push.PushError as error:
        # Without it no forwarder can start, and nothing is polled: running on would serve
        # nothing while looking healthy. Exit 2, as for any other configuration error.
        raise ConfigError(f"the pool needs the forwarder login ({error}). Log it in as step 3 of "
                          "docs/owner-pool.md (\"The forwarder login\") shows") from None
    unverified = owners_push.check_owner_types(client, cfg.owners)  # a personal account: ConfigError
    for owner, error in sorted(unverified.items()):
        log_line(f"ERR cannot tell the account type of {owner} ({error}): its forwarder is not started "
                 "until the type is read (retried with backoff)")
    push = owners_push.build(cfg, root, client=client, unverified=unverified)
    log_line(f"push: receiver on 127.0.0.1:{push.receiver.port}, {len(push.forwarders)} forwarder(s) via "
             f"{'the gh-webhook binary' if push.binary else '`gh webhook forward`'}: "
             + ", ".join(f.target.label for f in push.forwarders.values()))
    sched = Scheduler(cfg, root, tartci_root, spawn=spawn_process,
                      admission=lambda: pool_admission_open(tartci_root))
    dispatcher = Dispatcher(cfg, root, tartci_root, client, sched, Scanner(client), Directory(client, cfg),
                            reaper=ReapPass(cfg, root, tartci_root), push=push,
                            config_path=os.path.abspath(args.config),
                            check_owners=lambda owners: owners_push.check_owner_types(client, owners))
    dispatcher.pid_started = process_started_at(os.getpid()) or ""
    signal.signal(signal.SIGTERM, lambda signum, _frame: dispatcher.request_stop(signum))
    signal.signal(signal.SIGINT, lambda signum, _frame: dispatcher.request_stop(signum))
    signal.signal(signal.SIGHUP, lambda _signum, _frame: dispatcher.request_reload())
    try:
        return dispatcher.run()
    finally:
        push.shutdown()  # whatever ends run(), no forwarder outlives the dispatcher


def service_lines(args: argparse.Namespace) -> List[str]:
    """The pinned commit and LaunchAgent state (`install`'s), or nothing where launchd is absent."""
    try:
        import owners_service as svc  # noqa: PLC0415

        return svc.status_lines(svc.Layout(home=os.path.expanduser("~"), root=os.path.abspath(args.root)))
    except (ImportError, OSError, subprocess.SubprocessError):
        return []


def _ago(at: Any, now: float) -> str:
    if not at:
        return "never"
    return f"{_span(now - float(at))} ago"


def _span(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def lines_for_discovery(disc: Any, now: float, emit: Callable[[str], None]) -> None:
    """`status` lines for discovery and each forwarder. Every value shown is masked. There is no
    "next scan": scans follow events, catch-ups and retries only."""
    if not isinstance(disc, dict):
        return
    mask = _mask_tokens
    push = disc.get("push") if isinstance(disc.get("push"), dict) else {}
    scans = disc.get("scans") or {}
    events = disc.get("events") or {}
    emit(f"  discovery: push via {mask(push.get('mode', '?'))}, receiver {mask(push.get('receiver', '?'))}; "
         f"last scan {_ago(disc.get('last_scan_at'), now)}, last discovery {_ago(disc.get('last_discovery_at'), now)}")
    emit("    scans by reason: " + (", ".join(f"{k}={v}" for k, v in sorted(scans.items())) or "none")
         + "; events: " + (", ".join(f"{k}={v}" for k, v in sorted(events.items())) or "none")
         + f"; hook API calls {push.get('hook_api_requests', 0)}")
    hints = disc.get("hints") or {}
    outcomes = disc.get("hint_outcomes") or {}
    if hints or outcomes:
        emit("    hinted jobs: pending " + (", ".join(f"{mask(k)}={v}" for k, v in sorted(hints.items())) or "none")
             + "; settled " + (", ".join(f"{k}={v}" for k, v in sorted(outcomes.items())) or "none"))
    stats = push.get("receiver_stats") or {}
    rejected = {k: v for k, v in stats.items() if k != "accepted" and v}
    if rejected:
        emit("    receiver rejected: " + ", ".join(f"{k}={v}" for k, v in sorted(rejected.items())))
    for row in push.get("forwarders") or []:
        if not isinstance(row, dict):
            continue
        state = str(row.get("state"))
        parts = [f"forwarder {mask(row.get('target'))}: {state}"]
        if state == "up" and row.get("uptime_s") is not None:
            parts.append(f"for {_span(float(row['uptime_s']))}")
        if state == "up" and row.get("rotate_in_s") is not None:
            parts.append(f"rotates in {_span(float(row['rotate_in_s']))}")
        if row.get("retiring"):
            parts.append("retiring (left the config; stops when its children finish)")
        if row.get("retry_in_s") is not None and state != "up":
            parts.append(f"retry in {row['retry_in_s']}s")
        parts.append(f"restarts={row.get('restarts', 0)}")
        if row.get("rotations"):
            parts.append(f"rotations={row['rotations']}")
        if row.get("pid"):
            parts.append(f"pid={row['pid']}")
        if row.get("hook_id"):
            parts.append(f"hook={row['hook_id']}")
        parts.append(f"last event {_ago(row.get('last_event_at'), now)}")
        parts.append(f"last catch-up {_ago(row.get('last_catchup_at'), now)}")
        emit("    " + ", ".join(parts))
        if row.get("last_error"):
            emit(f"      last error: {mask(row['last_error'])}")
    if disc.get("backlog"):
        emit("    backlog (queued, waiting for capacity): " + ", ".join(disc["backlog"]))
    if disc.get("retry"):
        emit("    rescan pending after a failed scan: " + ", ".join(disc["retry"]))


def _mask_tokens(text: Any) -> str:
    return re.sub(r"gh[opsu]_[A-Za-z0-9_]+", "gh*_***", str(text))


def cmd_status(args: argparse.Namespace) -> int:
    def emit(line: Any = "") -> None:  # every line, --json too: errors are quoted verbatim
        print(_mask_tokens(line))

    path = os.path.join(args.root, "state", "dispatcher.json")
    snap: Optional[Dict[str, Any]] = None
    try:
        with open(path, encoding="utf-8") as handle:
            snap = json.load(handle)
    except (OSError, ValueError):
        snap = None
    alive = bool(snap) and snap.get("running") and pid_alive(snap.get("pid"))  # type: ignore[union-attr]
    if args.json:
        emit(json.dumps({"running": alive, "snapshot": snap, "service": service_lines(args)}, indent=2))
        return 0 if alive else 1
    if not snap:
        emit(f"owners dispatcher: no status recorded under {args.root} (not started yet)")
        for line in service_lines(args):
            emit(line)
        return 1
    for line in service_lines(args):
        emit(line)
    emit(f"owners dispatcher: {'running' if alive else 'NOT running'} pid={snap.get('pid')} commit={snap.get('commit')}")
    emit(f"  admitting={snap.get('admitting')} max_jobs={snap.get('max_jobs')} macos_cap={snap.get('macos_cap')}")
    config = snap.get("config")
    if isinstance(config, dict):  # absent from a snapshot written before `reload` existed
        emit(f"  config: {config.get('path') or '-'}, read {_span(time.time() - float(config.get('loaded_at') or 0))} ago")
        last = config.get("last_reload")
        if isinstance(last, dict):
            emit(f"  {format_reload(last)} ({_span(time.time() - float(last.get('at') or 0))} ago)")
    if "vm_size" in snap:  # absent from a snapshot written before sizes were configurable
        emit(f"  {format_vm_size(snap['vm_size'])}")
    if snap.get("spawn"):
        emit(f"  child spawn: {snap['spawn']}")
    spawn_errors = snap.get("spawn_error")
    for kind, rec in sorted(spawn_errors.items()) if isinstance(spawn_errors, dict) else []:
        if isinstance(rec, dict) and rec.get("error"):
            age = int(time.time() - float(rec.get("at") or 0))
            emit(f"  LAST {kind.upper()} SPAWN FAILED {age}s ago: {rec['error']}")
    rate = snap.get("rate", {})
    headroom = rate.get("headroom")
    emit(f"  rate remaining={rate.get('remaining')}/{rate.get('limit')} "
          f"headroom={'n/a' if headroom is None else format(headroom, '.0%')} "
          f"requests={rate.get('requests')} 304s={rate.get('not_modified')} {rate.get('note') or ''}".rstrip())
    repos = snap.get("repositories", {})
    emit(f"  repositories: {len(repos.get('served', []))} served, {len(repos.get('refused', {}))} refused")
    for full, reason in sorted(repos.get("refused", {}).items()):
        emit(f"    refused {full}: {reason}")
    for owner, error in sorted(repos.get("listing_errors", {}).items()):
        emit(f"    ERR listing {owner}: {error}")
    for full, error in sorted(snap.get("scan_errors", {}).items()):
        emit(f"    ERR scan {full}: {error}")
    for full in snap.get("guarded", []):
        emit(f"    guarding {full}: not served, children still running")
    ages = snap.get("queued_age_s") or {}
    for full, count in sorted(snap.get("queued", {}).items()):
        age = ages.get(full)
        emit(f"    queued {full}: {count}" + ("" if age is None else f" (as of a scan {_span(float(age))} ago)"))
    lines_for_discovery(snap.get("discovery"), time.time(), emit)
    reap = snap.get("reap")
    if reap:
        emit(f"  registration reap: {reap.get('passes')} pass(es), {reap.get('fixed')} deleted, "
              f"last {reap.get('last_repo') or '-'} rc={reap.get('last_rc')}"
              + (f", running {reap['running']}" if reap.get("running") else ""))
    children = snap.get("children", [])
    emit(f"  children: {len(children)}")
    for child in children:
        emit(f"    {child['name']} lane={child['lane']} repo={child['repo']} pid={child['pid']} "
              f"phase={child['phase'] or '-'} assigned={child['assigned']} age={child['age_s']}s")
    for key, seconds in sorted(snap.get("backoff", {}).items()):
        emit(f"    backoff {key}: {seconds}s")
    return 0 if alive else 1


def format_reload(result: Dict[str, Any]) -> str:
    """One line for a reload's outcome, as `status` and `reload` print it."""
    outcome = str(result.get("outcome") or "unknown")
    if outcome == "applied":
        return f"last reload: applied ({', '.join(result.get('changed') or [])} changed)"
    if outcome == "unchanged":
        return "last reload: no change"
    return f"last reload: {outcome.upper()}: {result.get('error') or '-'}"


def read_snapshot(root: str) -> Optional[Dict[str, Any]]:
    try:
        with open(os.path.join(root, "state", "dispatcher.json"), encoding="utf-8") as handle:
            snap = json.load(handle)
    except (OSError, ValueError):
        return None
    return snap if isinstance(snap, dict) else None


def cmd_reload(args: argparse.Namespace, sleep: Callable[[float], None] = time.sleep,
               clock: Callable[[], float] = time.time, kill: Callable[[int, int], None] = os.kill) -> int:
    """Validate the config the running dispatcher reads, send it SIGHUP, and wait for its answer.
    Exit 0 applied (or no change), 1 no dispatcher running (or not verifiably the one that wrote
    the status), 2 the config is invalid or the dispatcher rejected it (it keeps running the old
    one), 3 the dispatcher cannot reload (an older commit, never signalled) or did not answer
    within --timeout, 4 it applied part of the config and failed (reload again, or restart it at
    an idle point)."""
    def say(message: str) -> None:
        print(_mask_tokens(f"owners reload: {message}"))

    snap = read_snapshot(args.root)
    pid, started = (snap or {}).get("pid"), str((snap or {}).get("pid_started") or "")
    if not snap or not snap.get("running") or not pid_alive(pid):
        say(f"no dispatcher is running for {args.root}; the config is read when it starts")
        return 1
    try:
        with open(os.path.join(args.root, "state", RUN_LOCK_FILE), encoding="utf-8") as handle:
            holder = handle.read().strip()
    except OSError:
        holder = ""
    config = snap.get("config") if isinstance(snap.get("config"), dict) else {}
    if config.get("reload_signal") == RELOAD_SIGNAL and not started:
        say(f"the dispatcher (pid {pid}) could not record its start time, so it cannot be verified "
            "before signalling; nothing was signalled. See `tartci owners status`")
        return 1
    if config.get("reload_signal") != RELOAD_SIGNAL:
        say(f"the running dispatcher (pid {pid}, commit {snap.get('commit') or '?'}) predates `owners reload`, "
            "and the signal would stop it; nothing was signalled. Restart it once at an idle point "
            "(docs/owner-pool.md, \"Changing the config\"); later changes can be reloaded")
        return RELOAD_UNSUPPORTED_EXIT
    path = str(config.get("path") or args.config)
    if os.path.abspath(args.config) != os.path.abspath(path):
        say(f"the dispatcher reads {path}, not {args.config}: validating and reloading {path}")
    try:
        load_config(path)
    except ConfigError as error:
        say(f"{error}; nothing was signalled, the dispatcher keeps its running config")
        return 2
    # The pid must be the dispatcher itself (the run lock's holder, started when recorded), never a
    # recycled pid: SIGHUP kills a process that does not handle it.
    if holder != str(pid) or not same_process(pid, started):
        say(f"pid {pid} is not the dispatcher that wrote the status (it holds no run lock, or started at "
            "another time); nothing was signalled. Try again in a few seconds")
        return 1
    # Read the generation just before the signal: a reload that finished since the first read is
    # not this one's answer.
    latest = read_snapshot(args.root) or {}
    if latest.get("pid") != pid:
        say(f"the dispatcher changed (pid {pid} -> {latest.get('pid')}) while the config was checked; "
            "nothing was signalled. Try again")
        return 1
    latest_config = latest.get("config") if isinstance(latest.get("config"), dict) else {}
    before = int(latest_config.get("generation") or 0)
    # Only a reload that started after this signal read the file after it: one already in flight
    # (another `reload`, or a signal sent a moment earlier) answers with an older start time.
    sent_at = clock()
    kill(int(pid), signal.SIGHUP)
    deadline = sent_at + args.timeout
    while clock() < deadline:
        sleep(0.5)
        latest = read_snapshot(args.root) or {}
        now_config = latest.get("config") if isinstance(latest.get("config"), dict) else {}
        result = now_config.get("last_reload") if isinstance(now_config.get("last_reload"), dict) else {}
        if latest.get("pid") == pid and int(now_config.get("generation") or 0) > before \
                and float(result.get("at") or 0) >= sent_at:
            say(f"{format_reload(result)} ({path})")
            outcome = result.get("outcome")
            if outcome in ("applied", "unchanged"):
                return 0
            return 2 if outcome == "rejected" else RELOAD_FAILED_EXIT
    say(f"no answer from pid {pid} within {args.timeout:.0f}s; see ~/Library/Logs/tartci/owners.out.log "
        "and `tartci owners status`")
    return RELOAD_UNSUPPORTED_EXIT


def cmd_service(args: argparse.Namespace) -> int:
    """install / uninstall (scripts/owners_service.py, imported here so `run` never loads it)."""
    import owners_service as svc  # noqa: PLC0415

    layout = svc.Layout(home=os.path.expanduser("~"), root=os.path.abspath(args.root))
    try:
        if args.command == "install":
            return svc.install(layout, tartci_root_dir(), args.config, args.rev, args.dry_run)
        return svc.uninstall(layout, args.purge)
    except svc.ServiceError as error:
        print(f"owners {args.command}: {error}", file=sys.stderr)
        return error.code


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="tartci owners", description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", default=default_config_path(), help="owners.toml (default ~/.config/tartci/owners.toml)")
    parser.add_argument("--root", default=default_root(), help="state/cache/log root (default ~/.tartci/owners)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="run the dispatcher in the foreground")
    dry = sub.add_parser("dry-run", help="print what would be served; start and mint nothing")
    dry.add_argument("--json", action="store_true")
    dry.add_argument("--scans", type=int, default=1, help="repeat the scan (measures 304 reuse)")
    status = sub.add_parser("status", help="repositories, children, headroom, pinned commit, service")
    status.add_argument("--json", action="store_true")
    reload = sub.add_parser("reload", help="make the running dispatcher re-read the config; running jobs are kept")
    reload.add_argument("--timeout", type=float, default=RELOAD_WAIT_SECONDS,
                        help=f"seconds to wait for its answer (default {RELOAD_WAIT_SECONDS:.0f})")
    install = sub.add_parser("install", help="export a commit and load the per-user LaunchAgent that runs the dispatcher")
    install.add_argument("--config", default=argparse.SUPPRESS, help="owners.toml the agent serves (default: the global --config)")
    install.add_argument("--rev", default="HEAD",
                         help="commit to pin and run (default HEAD of this checkout: under jj, the parent of the working copy)")
    install.add_argument("--dry-run", action="store_true", help="print the plist and the actions; change nothing")
    uninstall = sub.add_parser("uninstall", help="unload the agent, remove its plist, check that no pool VM is left")
    uninstall.add_argument("--purge", action="store_true",
                           help="also remove the pool's exports, state, logs and cache (never goldens, the config or the VM key)")
    args = parser.parse_args(argv)
    try:
        if args.command in ("install", "uninstall"):
            return cmd_service(args)
        return {"run": cmd_run, "dry-run": cmd_dry_run, "status": cmd_status,
                "reload": cmd_reload}[args.command](args)
    except ConfigError as error:
        print(f"owners: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
