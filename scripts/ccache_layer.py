#!/usr/bin/env python3
"""Per-job ccache write layers, promoted into the shared cache only on green.

The problem this solves: every macOS guest mounted the host ccache read-write,
so a job torn down mid-build (a Tart hang, a timeout, a cancel) could leave
half-written direct-mode manifests that every later job then trusted. With
write isolation on, a guest reads the shared cache but writes only to its own
job layer, and this module is the host side that decides what happens to that
layer after the job:

  settle   decide the verdict (green or red) from the supervisor's own job
           evidence and move the layer to ``green/`` or ``discard/``;
  process  for a green layer, wait until the VM is provably gone, then promote
           each entry into ``shared/``; for a discarded layer, delete it;
  sweep    reclaim what an interrupted supervisor left behind: an active layer
           whose owner is dead is discarded (never promoted), a green layer
           whose promoter died is promoted again (promotion is idempotent);
  trim     keep ``shared/`` under a size cap, oldest entries first;
  seed     warm an empty host store from the keys a trusted peer promoted,
           through the same receive validation, never replacing a local key.

The guest has NO writable ccache mount on the host. It mounts the shared store
read-only and writes its new entries to a guest-local directory; when the job
ends green, the host pulls those entries over ssh as a tar stream (``receive``)
and validates every member before it lands in a job layer. A guest therefore
holds no path, link or inode on the host cache filesystem it could write.

Layout under the layers root ($CACHE_ROOT/ccache-layers-v1, a sibling of the
legacy ccache directory, so no legacy read-write mount reaches it):

  shared/<k0k1>/<rest>      ccache ``file:`` remote-storage layout; guests mount
                            it read-only
  jobs/<vm>/remote/         entries received from a green guest (host-only)
  jobs/<vm>/stats.json      the guest's own hit/miss counters, as data
  green/<vm>/  discard/<vm>/

Host-only state (never mounted into a guest) lives in a separate state
directory: owner pids, per-layer locks, and ``audit.jsonl``.

Promotion rules (the tests in test_ccache_layer.py pin each one):
  * only a green verdict promotes; red, cancelled, timed-out, orphaned or
    unproved-teardown layers are deleted without touching ``shared/``;
  * a result entry is published with a hard link, which fails if the key
    already exists, so an existing entry is never overwritten;
  * a manifest may replace an existing manifest only when it is strictly newer,
    under a lock, through a temp file and an atomic rename;
  * anything that is not a regular file with a ccache entry header in a
    well-formed key path is rejected, and nothing is ever followed through a
    symlink.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

ENTRY_MAGIC = b"\xcc\xac"
ENTRY_HEADER_MIN = 15
ENTRY_TYPE_RESULT = 0
ENTRY_TYPE_MANIFEST = 1
KEY_DIR = re.compile(r"^[0-9a-z]{2}$")
KEY_NAME = re.compile(r"^[0-9a-z]{8,128}$")
VM_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
GREEN_RESULTS = ("Succeeded", "SucceededWithIssues")
TMP_PREFIX = ".tartci-tmp-"
TRIM_STAMP = ".tartci-last-trim"
DEFAULT_VM_GONE_TIMEOUT = 1800.0
DEFAULT_TRIM_INTERVAL = 3600.0
STALE_TMP_SECONDS = 3600.0


# ── Verdict ────────────────────────────────────────────────────────────────


def runner_log_result(path: Path | None) -> str | None:
    """The Actions runner's own ``Job … completed with result: X`` value."""
    if path is None:
        return None
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return None
    result = None
    for line in text.splitlines():
        marker = "completed with result: "
        if ": Job " in line and marker in line:
            result = line.rsplit(marker, 1)[1].strip()
    return result


TRUSTED_BRANCHES = ("main",)
# The lifecycle quarantine runner.sh records for a job that completed while its
# run was still in progress (current_job_scan's `terminal_pending_run`).
PENDING_RUN_QUARANTINE = "listener_exited_workflow_active"


def trusted_ref(receipt: dict) -> str | None:
    """Why this run's ref may feed the shared store, or None.

    Only a push to a protected branch or a merge-group run is trusted: those
    run reviewed code. A pull-request job runs code its author controls, so its
    results never reach the store later trusted builds read.
    """
    event, branch = receipt.get("event"), receipt.get("head_branch")
    if event == "merge_group":
        return "merge_group"
    if event == "push" and branch in TRUSTED_BRANCHES:
        return f"push:{branch}"
    return None


def verdict(runner_rc: int, capture_status: str, receipt: str, quarantine: str,
            local_result: str | None, run_id: str = "", job_id: str = "") -> tuple[str, str]:
    """(``green``|``red``, reason). Anything short of positive proof is red.

    The proof is the host's own GitHub observation: a terminal receipt with
    conclusion=success, bound to this run and job, for a trusted ref. The
    guest-written runner log is attacker-controlled output, so it can only
    downgrade a verdict, never establish one.

    A job that completes while later jobs of its run are still going (a GPU
    proof followed by its consumer job, a gate followed by a report) is
    observed as ``terminal_pending_run``. The lifecycle records that as the
    ``listener_exited_workflow_active`` quarantine, which keeps VM reclamation
    conservative. For the cache it is the same proof as ``terminal``: GitHub
    reported this job completed. Only that exact pairing is accepted, and only
    with the receipt saying so and bound to both the run and the job.
    """
    if runner_rc != 0:
        return "red", f"runner_rc={runner_rc}"
    # runner.sh always records this quarantine for terminal_pending_run, so a
    # pending-run capture without it is not the observation described above.
    pending_run = (capture_status == "terminal_pending_run"
                   and quarantine == PENDING_RUN_QUARANTINE)
    if quarantine not in ("", "none") and not pending_run:
        return "red", f"quarantine={quarantine}"
    if local_result is not None and local_result not in GREEN_RESULTS:
        return "red", f"result={local_result}"
    if capture_status != "terminal" and not pending_run:
        return "red", f"no_host_receipt={capture_status or 'none'}"
    try:
        data = json.loads(receipt or "{}")
        conclusion = data.get("conclusion")
    except (json.JSONDecodeError, AttributeError):
        return "red", "receipt_unreadable"
    if conclusion != "success":
        return "red", f"conclusion={conclusion}"
    if pending_run:
        if data.get("kind") != "terminal_pending_run" or data.get("job_status") != "completed":
            return "red", "receipt_not_job_terminal"
        if not run_id or not job_id:
            return "red", "receipt_unbound"
    if (run_id and str(data.get("run_id")) != str(run_id)) or \
            (job_id and str(data.get("job_id")) != str(job_id)):
        return "red", "receipt_unbound"
    trust = trusted_ref(data)
    if trust is None:
        return "red", f"untrusted_ref={data.get('event')}:{data.get('head_branch')}"
    return "green", f"receipt={trust}"


# ── Paths, locks, audit ────────────────────────────────────────────────────


class Layout:
    def __init__(self, root: Path, state: Path) -> None:
        self.root = root
        self.state = state
        self.shared = root / "shared"
        self.jobs = root / "jobs"
        self.green = root / "green"
        self.discard = root / "discard"
        self.owners = state / "owners"
        self.locks = state / "locks"
        self.promotions = state / "promotions"
        self.audit = state / "audit.jsonl"

    def ensure(self) -> None:
        # Tart mounts shared/ and jobs/<vm> by path, and every move below is a
        # rename by path: a symlink anywhere on the way would mount, promote
        # into or delete whatever it points at. mkdir(exist_ok) accepts a link
        # to a directory, so check before and after creating.
        self.refuse_links()
        for path in (self.shared, self.jobs, self.green, self.discard,
                     self.owners, self.locks, self.promotions):
            path.mkdir(parents=True, exist_ok=True)
        self.refuse_links()

    def refuse_links(self) -> None:
        for path in (self.root, self.shared, self.jobs, self.green, self.discard,
                     self.state):
            if path.is_symlink():
                raise ValueError(f"{path} is a symlink; refusing to use it")
            if path.exists() and not path.is_dir():
                raise ValueError(f"{path} is not a directory")


def check_vm(vm: str) -> str:
    if not VM_NAME.fullmatch(vm):
        raise ValueError(f"invalid VM name: {vm!r}")
    return vm


def audit(layout: Layout, event: str, **fields: object) -> None:
    record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "event": event, **fields}
    line = (json.dumps(record, sort_keys=True) + "\n").encode()
    layout.state.mkdir(parents=True, exist_ok=True)
    fd = os.open(layout.audit, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


@contextlib.contextmanager
def flock(path: Path, blocking: bool = True) -> Iterator[bool]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def remove_tree(path: Path) -> bool:
    if not path.exists() and not path.is_symlink():
        return True
    shutil.rmtree(path, ignore_errors=True)
    return not path.exists()


# ── Attach / settle ────────────────────────────────────────────────────────


def attach(layout: Layout, vm: str, owner_pid: int) -> Path:
    """Create an empty job layer and record which supervisor owns it."""
    check_vm(vm)
    layout.ensure()
    layer = layout.jobs / vm
    if layer.exists() or layer.is_symlink():
        # A reused name can only be residue from a supervisor that died before
        # settling it; nothing in it has a verdict, so it is never promoted.
        discard_path = unique_target(layout.discard, vm)
        os.rename(layer, discard_path)
        audit(layout, "discard", vm=vm, reason="stale_layer_on_attach")
        remove_tree(discard_path)
    # Owner first: a concurrent sweep that can see the layer can see its owner.
    (layout.owners / vm).write_text(f"{owner_pid}\n")
    (layer / "local").mkdir(parents=True)
    (layer / "remote").mkdir()
    audit(layout, "attach", vm=vm, owner_pid=owner_pid)
    return layer


def unique_target(parent: Path, vm: str) -> Path:
    target = parent / vm
    if not target.exists():
        return target
    return parent / f"{vm}.{uuid.uuid4().hex[:8]}"


def settle(layout: Layout, vm: str, runner_rc: int, capture_status: str,
           receipt: str, quarantine: str, runner_log: Path | None,
           run_id: str = "", job_id: str = "") -> tuple[str, str, Path | None]:
    """Record the verdict and move the job layer out of ``jobs/``."""
    check_vm(vm)
    layout.ensure()
    local_result = runner_log_result(runner_log)
    decision, reason = verdict(runner_rc, capture_status, receipt, quarantine,
                               local_result, run_id, job_id)
    layer = layout.jobs / vm
    if not layer.is_dir() or layer.is_symlink():
        audit(layout, "settle", vm=vm, verdict=decision, reason=reason,
              layer="missing", run_id=run_id, job_id=job_id)
        return decision, reason, None
    target = unique_target(layout.green if decision == "green" else layout.discard, vm)
    os.rename(layer, target)
    with contextlib.suppress(OSError):
        (layout.owners / vm).unlink()
    if decision == "green":
        (layout.state / "green-meta").mkdir(parents=True, exist_ok=True)
        (layout.state / "green-meta" / f"{target.name}.json").write_text(
            json.dumps({"vm": vm, "run_id": run_id, "job_id": job_id,
                        "reason": reason}))
    audit(layout, "settle", vm=vm, verdict=decision, reason=reason,
          layer=target.name, run_id=run_id, job_id=job_id)
    return decision, reason, target


# ── Promotion ──────────────────────────────────────────────────────────────


def entry_type(path: Path) -> int | None:
    """The ccache entry type byte, or None when the file is not an entry."""
    try:
        with path.open("rb") as handle:
            header = handle.read(ENTRY_HEADER_MIN)
    except OSError:
        return None
    if len(header) < ENTRY_HEADER_MIN or header[:2] != ENTRY_MAGIC:
        return None
    return header[3]


def iter_layer_entries(remote: Path) -> Iterator[tuple[str, str, Path]]:
    """(key-dir, name, path) for every candidate file; rejects are yielded too."""
    try:
        subdirs = sorted(os.scandir(remote), key=lambda item: item.name)
    except FileNotFoundError:
        return
    for sub in subdirs:
        if sub.name == "CACHEDIR.TAG":
            continue
        if not sub.is_dir(follow_symlinks=False):
            yield sub.name, "", Path(sub.path)
            continue
        for item in sorted(os.scandir(sub.path), key=lambda entry: entry.name):
            yield sub.name, item.name, Path(item.path)


def publish_result(src: Path, dest: Path) -> str:
    """Hard-link a result entry into place; an existing key always wins."""
    try:
        os.link(src, dest)
        return "promoted"
    except FileExistsError:
        return "existing"
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EMLINK):
            raise
    tmp = dest.parent / f"{TMP_PREFIX}{dest.name}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        copy_synced(src, tmp)
        try:
            os.link(tmp, dest)
        except FileExistsError:
            return "existing"
        return "promoted"
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def copy_synced(src: Path, dest: Path) -> None:
    with src.open("rb") as reader, dest.open("xb") as writer:
        shutil.copyfileobj(reader, writer)
        writer.flush()
        os.fsync(writer.fileno())


def publish_manifest(src: Path, dest: Path, lock_path: Path) -> str:
    """Publish a manifest, replacing an existing one only when strictly newer."""
    with flock(lock_path):
        try:
            existing = dest.lstat()
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if src.lstat().st_mtime_ns <= existing.st_mtime_ns:
                return "existing"
        tmp = dest.parent / f"{TMP_PREFIX}{dest.name}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        try:
            try:
                os.link(src, tmp)
            except OSError:
                copy_synced(src, tmp)
                stat = src.lstat()
                os.utime(tmp, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            os.replace(tmp, dest)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink()
        return "replaced" if existing is not None else "promoted"


def promote_layer(layout: Layout, layer: Path, replace_manifests: bool = True,
                  keys: list[str] | None = None) -> dict[str, int | list[str]]:
    """Publish every valid entry of a green layer into ``shared/``.

    ``replace_manifests=False`` publishes a manifest only where the key is
    absent, exactly like a result entry: a seed never repoints a local key.
    ``keys``, when given, is filled as each key is published, so a caller still
    knows what landed when promotion fails partway.
    """
    counts: dict[str, int] = {"promoted": 0, "replaced": 0, "existing": 0,
                              "rejected": 0, "bytes": 0}
    keys = [] if keys is None else keys
    lock_path = layout.locks / "shared-manifests.lock"
    remote = layer / "remote"
    # The guest owns jobs/<vm> read-write, so it can swap remote/ for a link
    # to any host directory; scandir would follow it. Promote nothing then.
    if layer.is_symlink() or remote.is_symlink():
        counts["rejected"] += 1
        return {**counts, "keys": keys}
    for key_dir, name, path in iter_layer_entries(remote):
        if not KEY_DIR.fullmatch(key_dir) or not KEY_NAME.fullmatch(name):
            counts["rejected"] += 1
            continue
        try:
            info = path.lstat()
        except OSError:
            counts["rejected"] += 1
            continue
        if path.is_symlink() or not path.is_file():
            counts["rejected"] += 1
            continue
        kind = entry_type(path)
        if kind not in (ENTRY_TYPE_RESULT, ENTRY_TYPE_MANIFEST):
            counts["rejected"] += 1
            continue
        dest_dir = layout.shared / key_dir
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / name
        if kind == ENTRY_TYPE_MANIFEST and replace_manifests:
            outcome = publish_manifest(path, dest, lock_path)
        else:
            outcome = publish_result(path, dest)
        counts[outcome] += 1
        if outcome in ("promoted", "replaced"):
            counts["bytes"] += info.st_size
            keys.append(f"{key_dir}{name}")
    return {**counts, "keys": keys}


STATS_KEYS = {"direct_cache_hit", "preprocessed_cache_hit", "cache_miss",
              "remote_storage_hit", "remote_storage_miss", "remote_storage_error"}


def parse_stats(text: str) -> dict[str, int]:
    """Whitelisted integer counters from ``ccache --print-stats`` output."""
    stats: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[0] in STATS_KEYS and parts[1].isdigit() \
                and len(parts[1]) <= 15:
            stats[parts[0]] = int(parts[1])
    return stats


def layer_stats(layer: Path, ccache: str | None) -> dict[str, int] | None:
    """Hit/miss counters for a layer: the guest's own (received as data), or,
    for a host-side layer with a real ``local/`` directory, the host ccache's."""
    received = layer / "stats.json"
    if received.is_file() and not received.is_symlink():
        try:
            data = json.loads(received.read_text())
        except (OSError, ValueError):
            return None
        return {k: v for k, v in data.items() if k in STATS_KEYS and type(v) is int} or None
    local = layer / "local"
    if not ccache or local.is_symlink():
        return None
    # Read no ccache.conf from the layer (ccache_guard.HOST_CCACHE_CONFIG).
    env = dict(os.environ, CCACHE_DIR=str(local), CCACHE_CONFIGPATH=os.devnull)
    try:
        output = subprocess.run([ccache, "--print-stats"], env=env, text=True,
                                capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_stats(output.stdout) or None


# ── Receive (pull a green guest's entries) ─────────────────────────────────

MEMBER = re.compile(r"^remote/([0-9a-z]{2})/([0-9a-z]{8,128})$")
STATS_MEMBER = "stats.txt"
STATS_MAX = 64 * 1024


class ReceiveError(Exception):
    pass


def receive_stream(layout: Layout, vm: str, owner_pid: int, stream,
                   max_bytes: int, now: float | None = None) -> dict[str, int]:
    """Validate a guest's tar stream into a fresh ``jobs/<vm>`` layer.

    Only regular files named ``remote/<k0k1>/<rest>`` that start with a ccache
    entry header, and an optional small ``stats.txt``, are written. Nothing a
    guest names is followed or trusted: no links, no devices, no other paths,
    and every file is created here (O_EXCL|O_NOFOLLOW, 0644, mtime = now), so
    the guest's mtimes and modes never reach the shared store.
    """
    import tarfile  # noqa: PLC0415

    layer = attach(layout, vm, owner_pid)
    remote = layer / "remote"
    stamp = time.time() if now is None else now
    counts = {"received": 0, "rejected": 0, "bytes": 0}
    total = 0
    try:
        with tarfile.open(fileobj=stream, mode="r|") as archive:
            seen_stats = False
            for member in archive:
                # Every member's declared size counts against the cap before any
                # of it is read, whether or not the member is then accepted.
                total += max(member.size, 0) + 512
                if total > max_bytes:
                    raise ReceiveError(f"stream exceeds {max_bytes} bytes")
                name = member.name
                while name.startswith("./"):
                    name = name[2:]
                name = name.rstrip("/")
                if member.isdir() and (name in ("", "remote") or
                                       re.fullmatch(r"remote/[0-9a-z]{2}", name)):
                    continue
                if name == STATS_MEMBER:
                    if seen_stats or not member.isfile() or member.size > STATS_MAX:
                        raise ReceiveError("duplicate or oversized stats member")
                    seen_stats = True
                    handle = archive.extractfile(member)
                    text = handle.read(STATS_MAX).decode("utf-8", "replace") if handle else ""
                    (layer / "stats.json").write_text(json.dumps(parse_stats(text)))
                    continue
                match = MEMBER.fullmatch(name)
                if not match or not member.isfile():
                    counts["rejected"] += 1
                    continue
                handle = archive.extractfile(member)
                header = handle.read(ENTRY_HEADER_MIN) if handle else b""
                if len(header) < ENTRY_HEADER_MIN or header[:2] != ENTRY_MAGIC \
                        or header[3] not in (ENTRY_TYPE_RESULT, ENTRY_TYPE_MANIFEST):
                    counts["rejected"] += 1
                    continue
                key_dir = remote / match.group(1)
                key_dir.mkdir(exist_ok=True)
                dest = key_dir / match.group(2)
                try:
                    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                                 | getattr(os, "O_NOFOLLOW", 0), 0o644)
                except FileExistsError:
                    counts["rejected"] += 1
                    continue
                with os.fdopen(fd, "wb") as out:
                    out.write(header)
                    shutil.copyfileobj(handle, out, 1 << 20)
                os.chmod(dest, 0o644)
                os.utime(dest, (stamp, stamp))
                counts["received"] += 1
                counts["bytes"] += member.size
    except (tarfile.TarError, OSError, ReceiveError) as exc:
        discard_path = unique_target(layout.discard, vm)
        os.rename(layer, discard_path)
        with contextlib.suppress(OSError):
            (layout.owners / vm).unlink()
        remove_tree(discard_path)
        audit(layout, "receive_failed", vm=vm, reason=str(exc)[:200], **counts)
        raise ReceiveError(str(exc)) from exc
    audit(layout, "receive", vm=vm, **counts)
    return counts


def receive(layout: Layout, vm: str, owner_pid: int, command: list[str],
            max_bytes: int, timeout: float) -> dict[str, int]:
    """Run ``command`` (the ssh that tars the guest's layer) under a wall-clock
    bound and receive its stdout."""
    check_vm(vm)
    proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    timer = threading.Timer(timeout, lambda: _kill_group(proc))
    timer.start()
    try:
        counts = receive_stream(layout, vm, owner_pid, proc.stdout, max_bytes)
        # The bound covers the wait too: a command that closes stdout but stays
        # alive is killed (and reaped) when the timer fires.
        rc = proc.wait()
    except ReceiveError:
        _kill_group(proc)
        proc.wait()
        raise
    finally:
        timer.cancel()
    if rc != 0:
        settle_path = layout.jobs / vm
        if settle_path.exists():
            target = unique_target(layout.discard, vm)
            os.rename(settle_path, target)
            remove_tree(target)
        with contextlib.suppress(OSError):
            (layout.owners / vm).unlink()
        audit(layout, "receive_failed", vm=vm, reason=f"rc={rc}", **counts)
        raise ReceiveError(f"pull command exited {rc}")
    return counts


def _kill_group(proc: subprocess.Popen) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def wait_vm_gone(vm: str, is_present: Callable[[str], bool], timeout: float,
                 poll: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        try:
            if not is_present(vm):
                return True
        except Exception:  # noqa: BLE001 - an unreadable inventory proves nothing
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll)


def tart_presence(tart: str) -> Callable[[str], bool]:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from tart_inventory import vm_is_present  # noqa: PLC0415

    return lambda vm: vm_is_present(vm, 10.0, tart)


def process(layout: Layout, name: str, is_present: Callable[[str], bool],
            vm_gone_timeout: float = DEFAULT_VM_GONE_TIMEOUT, poll: float = 5.0,
            ccache: str | None = None, max_size: int | None = None,
            trim_interval: float = DEFAULT_TRIM_INTERVAL) -> str:
    """Finish one settled layer. Returns what happened, for tests and logs."""
    layout.ensure()
    green = layout.green / name
    discard = layout.discard / name
    with flock(layout.locks / f"{name}.lock", blocking=False) as held:
        if not held:
            return "busy"
        if discard.is_dir():
            ok = remove_tree(discard)
            audit(layout, "discard", layer=name, removed=ok)
            return "discarded"
        if not green.is_dir():
            return "missing"
        meta_path = layout.state / "green-meta" / f"{name}.json"
        try:
            meta = json.loads(meta_path.read_text())
        except (OSError, json.JSONDecodeError):
            meta = {"vm": name.split(".", 1)[0]}
        vm = str(meta.get("vm") or name.split(".", 1)[0])
        if not wait_vm_gone(vm, is_present, vm_gone_timeout, poll):
            # The guest may still be able to write into this layer. Promotion
            # needs proof of no writer, so an unproved teardown discards.
            target = unique_target(layout.discard, name)
            os.rename(green, target)
            audit(layout, "discard", vm=vm, layer=name, reason="vm_still_present")
            remove_tree(target)
            with contextlib.suppress(OSError):
                meta_path.unlink()
            return "discarded"
        stats = layer_stats(green, ccache)
        result = promote_layer(layout, green)
        keys = result.pop("keys")
        if keys:
            keys_file = layout.promotions / f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{name}.keys"
            keys_file.write_text("\n".join(keys) + "\n")
        audit(layout, "promote", vm=vm, layer=name, run_id=meta.get("run_id", ""),
              job_id=meta.get("job_id", ""), stats=stats, **result)
        remove_tree(green)
        with contextlib.suppress(OSError):
            meta_path.unlink()
    if max_size:
        trim(layout, max_size, trim_interval)
    return "promoted"


# ── Seed (warm an empty host store from a trusted peer's store) ────────────

HEX64 = re.compile(r"^[0-9a-f]{64}$")
PEER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,62}$")
IDENTITY_SCHEMA = 2
IDENTITY_FIELDS = ("golden", "golden_shape_sha256", "compiler")
# The ``tart get --format json`` keys that describe the golden's VM shape.
# An allowlist: Size (the disk's current used bytes), State and Running change
# with use and between hosts, the key order differs between Tart versions, and
# a key one Tart version adds must not make two hosts on the same golden differ.
# Every key here must be present; a missing one refuses rather than hashing less.
GOLDEN_SHAPE_KEYS = ("CPU", "Memory", "Disk", "DiskFormat", "Display", "OS")
# The compiler line must carry Apple's clang build number, as
# ``xcrun clang --version | head -1`` prints it ("Apple clang version 21.0.0
# (clang-2100.1.1.101)"): the marketing version alone is shared by several
# Xcode builds, and this field is the only one that tells two toolchains apart.
COMPILER_BUILD = re.compile(r"\(clang-[0-9]+(\.[0-9]+)*\)")
DEFAULT_PEER_CACHE_ROOT = "~/.cache/pulp-ci"
CACHE_ROOT_SHAPE = re.compile(r"^(~/|/)[A-Za-z0-9._/-]*$")
# The September write-isolation opt-in kept its store at
# $CACHE_ROOT/ccache/tartci-layers-v1/shared, inside the legacy guest-writable
# mount. Its entries pass header validation, so a source under it would import
# objects a pull-request guest could have written.
# Compared casefolded (APFS is case-insensitive: CCache/ is ccache/), so any
# component starting "ccache" (ccache/, ccache-linux/, the Linux guests'
# read-write mount) or ending "layers-v1" is refused.
FORBIDDEN_ROOT_PREFIX = "ccache"
FORBIDDEN_ROOT_SUFFIX = "layers-v1"


class SeedError(Exception):
    pass


def load_identity(path: Path) -> dict[str, str]:
    """A lane identity: the gate golden's name, the sha256 of its VM shape (see
    ``golden_shape``), and the guest compiler's version line. Strict schema."""
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise SeedError(f"unreadable identity {path}: {exc}") from exc
    if isinstance(value, dict) and value.get("schema") == 1:
        # Schema 1 hashed the raw ``tart get`` output, Size and key order
        # included, so it never matched across hosts and must not be compared.
        raise SeedError(f"identity {path} is schema 1, retired: "
                        f"regenerate it with `ccache_layer.py identity` (schema {IDENTITY_SCHEMA})")
    if not isinstance(value, dict) or set(value) != {"schema", *IDENTITY_FIELDS} \
            or value.get("schema") != IDENTITY_SCHEMA:
        raise SeedError(f"identity {path} must be schema {IDENTITY_SCHEMA} "
                        f"with exactly {IDENTITY_FIELDS}")
    for key in IDENTITY_FIELDS:
        if not isinstance(value[key], str) or not value[key].strip():
            raise SeedError(f"identity {path} field {key} must be a non-empty string")
    if not HEX64.fullmatch(value["golden_shape_sha256"]):
        raise SeedError(f"identity {path} golden_shape_sha256 must be lowercase SHA-256")
    check_compiler(value["compiler"])
    return {key: value[key] for key in IDENTITY_FIELDS}


def check_compiler(line: str) -> str:
    """The guest compiler's version line, which must name a clang build."""
    if not COMPILER_BUILD.search(line):
        raise SeedError(f"compiler {line.strip()!r} has no clang build number such as "
                        "(clang-2100.1.1.101); copy the whole line from this host's gate "
                        "job log or `xcrun clang --version | head -1` in a booted clone")
    return line.strip()


def golden_shape(tart_get_stdout: bytes) -> str:
    """The canonical JSON of the golden's VM shape: ``GOLDEN_SHAPE_KEYS`` only,
    sorted, compact, values as Tart printed them (a type change mismatches)."""
    try:
        config = json.loads(tart_get_stdout)
    except ValueError as exc:
        raise SeedError(f"tart get output is not JSON: {exc}") from exc
    if not isinstance(config, dict):
        raise SeedError("tart get output is not a JSON object")
    missing = [key for key in GOLDEN_SHAPE_KEYS if key not in config]
    if missing:
        raise SeedError(f"tart get output lacks {missing}")
    return json.dumps({key: config[key] for key in GOLDEN_SHAPE_KEYS},
                      sort_keys=True, separators=(",", ":"))


def identity(golden: str, compiler: str, tart: str = "tart") -> dict[str, object]:
    """This host's lane identity, from ``tart get <golden> --format json``.

    It names the same golden, VM shape and compiler line; it does not prove
    the two disks hold the same bytes. The shape keys say nothing about Xcode,
    so ``compiler`` is the field that tells two toolchains apart.

    ``CCACHE_COMPILERCHECK=content`` hashes the file ccache is handed. The gate
    guests compile through ``/usr/bin/cc`` and ``/usr/bin/c++``, the xcrun shim,
    so it does not hash clang itself. What makes a differing host miss is the
    content of every header in each translation unit's include closure (SDK,
    libc++, clang resource headers), plus flags and source, hashed in direct and
    preprocessor mode. A translation unit whose whole include closure is
    byte-identical under two Xcodes can still take an object a different clang
    built; a rebake of the mutable ``:latest`` golden on one host already has
    that exposure."""
    import hashlib  # noqa: PLC0415

    out = subprocess.run([tart, "get", golden, "--format", "json"], capture_output=True,
                         timeout=60, check=False)
    if out.returncode != 0 or not out.stdout.strip():
        raise SeedError(f"tart get {golden} failed (rc={out.returncode})")
    shape = golden_shape(out.stdout)
    return {"schema": IDENTITY_SCHEMA, "golden": golden,
            "golden_shape_sha256": hashlib.sha256(shape.encode()).hexdigest(),
            "compiler": check_compiler(compiler)}


def check_peer_cache_root(root: str) -> str:
    """The peer's CACHE_ROOT; the source is always <root>/ccache-layers-v1/shared."""
    parts = [part for part in root.split("/") if part not in ("", "~")]
    if not CACHE_ROOT_SHAPE.fullmatch(root) or ".." in parts or "." in parts:
        raise SeedError(f"invalid peer cache root: {root!r}")
    bad = [part for part in parts
           if part.casefold().startswith(FORBIDDEN_ROOT_PREFIX)
           or part.casefold().endswith(FORBIDDEN_ROOT_SUFFIX)]
    if bad:
        raise SeedError(f"peer cache root {root!r} names {bad}: the source must be "
                        "<CACHE_ROOT>/ccache-layers-v1/shared, never under a ccache/ mount")
    return root.rstrip("/") or "/"


def _remote_path(root: str, *rest: str) -> str:
    import shlex  # noqa: PLC0415

    tail = "/".join(rest)
    if root == "~" or root.startswith("~/"):
        inner = root[2:].strip("/")
        return '"$HOME"/' + shlex.quote(f"{inner}/{tail}" if inner else tail)
    return shlex.quote(f"{root}/{tail}")


def seed_pull_command(peer: str, peer_cache_root: str, ssh: str = "ssh") -> list[str]:
    """The fixed pull: only keys the peer's own promoter recorded in
    ``ccache-layer-state/promotions/*.keys``, read from
    ``<CACHE_ROOT>/ccache-layers-v1/shared``, renamed to the receive layout."""
    root = check_peer_cache_root(peer_cache_root)
    shared = _remote_path(root, "ccache-layers-v1", "shared")
    promotions = _remote_path(root, "ccache-layer-state", "promotions")
    script = (
        "set -eu; export LC_ALL=C; "
        f"cd {shared}; "
        f"for receipt in {promotions}/*.keys; do "
        "[ -f \"$receipt\" ] || continue; "
        "case \"${receipt##*/}\" in seed-*.keys) continue;; esac; "
        "cat \"$receipt\"; "
        "done | sort -u | "
        "while IFS= read -r k; do "
        # Spelled out, not a range: a locale may let [a-z] match uppercase,
        # and APFS would then resolve AB/... to the ab/... file.
        "case $k in *[!0123456789abcdefghijklmnopqrstuvwxyz]*|?|'') continue;; esac; "
        'f="${k%\"${k#??}\"}/${k#??}"; '
        '[ -f "$f" ] && [ ! -L "$f" ] && printf \'%s\\n\' "$f"; '
        # No AppleDouble ._ members for extended attributes.
        "done | COPYFILE_DISABLE=1 tar --no-mac-metadata -cf - -T - -s '#^#remote/#'"
    )
    return [ssh, "-n", "-o", "BatchMode=yes", peer, script]


def seed_receipts_command(peer: str, peer_cache_root: str, ssh: str = "ssh") -> list[str]:
    """List the source promotion receipts without accepting a free-form command."""
    root = check_peer_cache_root(peer_cache_root)
    promotions = _remote_path(root, "ccache-layer-state", "promotions")
    script = (
        "set -eu; export LC_ALL=C; "
        f"for receipt in {promotions}/*.keys; do "
        "[ -f \"$receipt\" ] || continue; "
        "case \"${receipt##*/}\" in seed-*.keys) continue;; esac; "
        "printf '%s\\n' \"${receipt##*/}\"; "
        "done"
    )
    return [ssh, "-n", "-o", "BatchMode=yes", peer, script]


def _store_has_entries(shared: Path) -> bool:
    if not shared.is_dir():
        return False
    for sub in os.scandir(shared):
        if sub.is_dir(follow_symlinks=False) and KEY_DIR.fullmatch(sub.name):
            if any(not item.name.startswith(".") for item in os.scandir(sub.path)):
                return True
    return False


def seed(layout: Layout, peer: str, local_identity: Path, peer_identity: Path,
         max_bytes: int, timeout: float, max_size: int,
         peer_cache_root: str = DEFAULT_PEER_CACHE_ROOT, force_warm: bool = False,
         ssh: str = "ssh", dry_run: bool = False) -> dict[str, int]:
    """Warm this host's ``shared/`` from a trusted peer's promoted keys.

    Every run writes exactly one ``ccache_seed`` audit event: ``seeded``, or
    ``refused`` with the reason. The pull is built here (ssh to ``peer``, fixed
    source path, promoted keys only) and its stream goes through ``receive``
    unchanged into a ``jobs/seed-<peer>-*`` layer, then ``promote_layer`` with
    manifest replacement off, so an existing local key always wins.
    """
    name = ""
    try:
        if not PEER_NAME.fullmatch(peer):
            raise SeedError(f"invalid peer name: {peer!r}")
        layout.ensure()
        command = seed_pull_command(peer, peer_cache_root, ssh)
        local, remote = load_identity(local_identity), load_identity(peer_identity)
        mismatched = [key for key in IDENTITY_FIELDS if local[key] != remote[key]]
        if mismatched:
            raise SeedError(f"identity_mismatch: {mismatched}")
        receipt_output = subprocess.run(seed_receipts_command(peer, peer_cache_root, ssh),
                                        capture_output=True, text=True, timeout=timeout,
                                        check=True).stdout
        receipts = [line.strip() for line in receipt_output.splitlines() if line.strip()]
        if any(not re.fullmatch(r"[A-Za-z0-9_.-]+\.keys", receipt) for receipt in receipts):
            raise SeedError("invalid source promotion receipt")
        with flock(layout.locks / "seed.lock", blocking=False) as held:
            if not held:
                raise SeedError("busy: another seed is running")
            if any(layout.green.iterdir()):
                # A pending trusted layer would lose its manifests to the
                # seeded ones, which are stamped later.
                raise SeedError("green_pending: a trusted layer is waiting to promote")
            if dry_run:
                audit(layout, "ccache_seed", peer=peer, verdict="planned",
                      source_promotion_receipts=receipts, identity=local,
                      force_warm=force_warm)
                return {"planned": 1, "source_promotion_receipts": len(receipts)}
            name = (f"seed-{peer}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
                    f"-{uuid.uuid4().hex[:6]}")
            received = receive(layout, name, os.getpid(), command, max_bytes, timeout)
            layer = layout.jobs / name
            added: list[str] = []
            try:
                result = promote_layer(layout, layer, replace_manifests=False, keys=added)
            finally:
                # Written even when promotion fails partway, so the rollback
                # list always names every key this seed linked.
                if added:
                    (layout.promotions / f"{name}.keys").write_text("\n".join(added) + "\n")
                remove_tree(layer)
                with contextlib.suppress(OSError):
                    (layout.owners / name).unlink()
            result.pop("keys")
            trimmed = trim(layout, max_size, 0.0)
    except (SeedError, ReceiveError, OSError, ValueError, subprocess.SubprocessError) as exc:
        audit(layout, "ccache_seed", peer=peer[:80], verdict="refused",
              reason=f"{type(exc).__name__}: {exc}"[:300], layer=name)
        if isinstance(exc, SeedError):
            raise
        raise SeedError(str(exc)) from exc
    audit(layout, "ccache_seed", peer=peer, verdict="seeded", layer=name,
          received=received["received"], received_rejected=received["rejected"],
          bytes_received=received["bytes"], identity=local, force_warm=force_warm,
          source_promotion_receipts=receipts, trimmed=trimmed, **result)
    return {"received": received["received"], **result}


# ── Sweep and trim ─────────────────────────────────────────────────────────


def sweep(layout: Layout, is_present: Callable[[str], bool], **process_args: object) -> dict[str, int]:
    """Reclaim layers an interrupted supervisor or promoter left behind."""
    layout.ensure()
    counts = {"orphaned": 0, "resumed": 0, "discarded": 0}
    for layer in sorted(layout.jobs.iterdir()):
        owner_file = layout.owners / layer.name
        try:
            owner = int(owner_file.read_text().strip())
        except (OSError, ValueError):
            owner = 0
        if pid_alive(owner):
            continue
        target = unique_target(layout.discard, layer.name)
        os.rename(layer, target)
        with contextlib.suppress(OSError):
            owner_file.unlink()
        audit(layout, "discard", vm=layer.name, layer=target.name,
              reason="orphaned_active_layer", owner_pid=owner)
        counts["orphaned"] += 1
    for layer in sorted(layout.discard.iterdir()):
        if process(layout, layer.name, is_present, **process_args) == "discarded":
            counts["discarded"] += 1
    for layer in sorted(layout.green.iterdir()):
        if process(layout, layer.name, is_present, **process_args) == "promoted":
            counts["resumed"] += 1
    return counts


def trim(layout: Layout, max_size: int, interval: float = DEFAULT_TRIM_INTERVAL,
         now: float | None = None) -> dict[str, int] | None:
    """Evict the oldest shared entries until under 90% of ``max_size``."""
    now = time.time() if now is None else now
    stamp = layout.shared / TRIM_STAMP
    with flock(layout.locks / "trim.lock", blocking=False) as held:
        if not held:
            return None
        try:
            if interval > 0 and now - stamp.stat().st_mtime < interval:
                return None
        except FileNotFoundError:
            pass
        entries: list[tuple[float, int, Path]] = []
        removed_tmp = 0
        total = 0
        for sub in os.scandir(layout.shared):
            if not sub.is_dir(follow_symlinks=False):
                continue
            for item in os.scandir(sub.path):
                try:
                    info = item.stat(follow_symlinks=False)
                except OSError:
                    continue
                if item.name.startswith(TMP_PREFIX):
                    if now - info.st_mtime > STALE_TMP_SECONDS:
                        with contextlib.suppress(OSError):
                            os.unlink(item.path)
                            removed_tmp += 1
                    continue
                entries.append((info.st_mtime, info.st_size, Path(item.path)))
                total += info.st_size
        evicted = 0
        if total > max_size:
            target = int(max_size * 0.9)
            for _, size, path in sorted(entries, key=lambda row: row[0]):
                if total <= target:
                    break
                with contextlib.suppress(OSError):
                    path.unlink()
                    total -= size
                    evicted += 1
        stamp.touch()
        audit(layout, "trim", evicted=evicted, removed_tmp=removed_tmp,
              bytes_after=total, max_size=max_size)
        return {"evicted": evicted, "removed_tmp": removed_tmp, "bytes_after": total}


# ── CLI ────────────────────────────────────────────────────────────────────


def parse_size(value: str) -> int:
    match = re.fullmatch(r"([1-9][0-9]*)([KMGT])", value)
    if not match:
        raise argparse.ArgumentTypeError(f"invalid size {value!r}; expected e.g. 40G")
    return int(match.group(1)) * 1024 ** "KMGT".index(match.group(2)) * 1024


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ccache_layer")
    parser.add_argument("--root", required=True, type=Path,
                        help="layers root ($CACHE_ROOT/ccache-layers-v1)")
    parser.add_argument("--state", required=True, type=Path,
                        help="host-only state directory (never mounted)")
    sub = parser.add_subparsers(dest="command", required=True)

    attach_cmd = sub.add_parser("attach")
    attach_cmd.add_argument("--vm", required=True)
    attach_cmd.add_argument("--owner-pid", required=True, type=int)

    settle_cmd = sub.add_parser("settle")
    settle_cmd.add_argument("--vm", required=True)
    settle_cmd.add_argument("--runner-rc", required=True, type=int)
    settle_cmd.add_argument("--capture-status", default="")
    settle_cmd.add_argument("--receipt", default="")
    settle_cmd.add_argument("--quarantine", default="")
    settle_cmd.add_argument("--runner-log", type=Path)
    settle_cmd.add_argument("--run-id", default="")
    settle_cmd.add_argument("--job-id", default="")

    for name in ("process", "sweep"):
        cmd = sub.add_parser(name)
        if name == "process":
            cmd.add_argument("--layer", required=True)
        cmd.add_argument("--tart", default=os.environ.get("TARTCI_CCACHE_LAYER_TART", "tart"))
        cmd.add_argument("--vm-gone-timeout", type=float, default=DEFAULT_VM_GONE_TIMEOUT)
        cmd.add_argument("--poll", type=float, default=5.0)
        cmd.add_argument("--ccache", default=shutil.which("ccache"))
        cmd.add_argument("--max-size", type=parse_size)
        cmd.add_argument("--trim-interval", type=float, default=DEFAULT_TRIM_INTERVAL)

    sub.add_parser("prepare")

    verdict_cmd = sub.add_parser("verdict")
    verdict_cmd.add_argument("--runner-rc", required=True, type=int)
    verdict_cmd.add_argument("--capture-status", default="")
    verdict_cmd.add_argument("--receipt", default="")
    verdict_cmd.add_argument("--quarantine", default="")
    verdict_cmd.add_argument("--runner-log", type=Path)
    verdict_cmd.add_argument("--run-id", default="")
    verdict_cmd.add_argument("--job-id", default="")

    receive_cmd = sub.add_parser("receive")
    receive_cmd.add_argument("--vm", required=True)
    receive_cmd.add_argument("--owner-pid", required=True, type=int)
    receive_cmd.add_argument("--max-bytes", type=parse_size, default=parse_size("20G"))
    receive_cmd.add_argument("--timeout", type=float, default=900.0)
    receive_cmd.add_argument("pull", nargs=argparse.REMAINDER)

    seed_cmd = sub.add_parser("seed")
    seed_cmd.add_argument("--from", dest="peer", required=True,
                          help="peer host (ssh name); the source is fixed")
    seed_cmd.add_argument("--peer-cache-root", default=DEFAULT_PEER_CACHE_ROOT,
                          help="the peer's CACHE_ROOT; never a path under ccache/")
    seed_cmd.add_argument("--local-identity", required=True, type=Path)
    seed_cmd.add_argument("--peer-identity", required=True, type=Path)
    seed_cmd.add_argument("--max-bytes", type=parse_size, default=parse_size("20G"))
    seed_cmd.add_argument("--max-size", required=True, type=parse_size,
                          help="trim the store to this size after seeding (CCACHE_MAX_SIZE)")
    seed_cmd.add_argument("--timeout", type=float, default=3600.0)
    seed_cmd.add_argument("--force-warm", action="store_true",
                          help="seed even though the local store already has entries")
    seed_cmd.add_argument("--ssh", default=os.environ.get("TARTCI_CCACHE_SEED_SSH", "ssh"))
    seed_cmd.add_argument("--dry-run", action="store_true",
                          help="validate identities and source receipts without copying")

    identity_cmd = sub.add_parser("identity")
    identity_cmd.add_argument("--golden", required=True)
    identity_cmd.add_argument("--compiler", required=True,
                              help="the guest compiler's version line")
    identity_cmd.add_argument("--tart", default=os.environ.get("TARTCI_CCACHE_LAYER_TART", "tart"))

    trim_cmd = sub.add_parser("trim")
    trim_cmd.add_argument("--max-size", required=True, type=parse_size)
    trim_cmd.add_argument("--trim-interval", type=float, default=0.0)

    args = parser.parse_args(argv)
    layout = Layout(args.root, args.state)
    try:
        if args.command == "prepare":
            layout.ensure()
            print(layout.root)
        elif args.command == "verdict":
            decision, reason = verdict(args.runner_rc, args.capture_status, args.receipt,
                                       args.quarantine, runner_log_result(args.runner_log),
                                       args.run_id, args.job_id)
            print(f"{decision}\t{reason}")
        elif args.command == "receive":
            pull = args.pull[1:] if args.pull[:1] == ["--"] else args.pull
            if not pull:
                parser.error("receive needs the pull command after --")
            print(json.dumps(receive(layout, args.vm, args.owner_pid, pull,
                                     args.max_bytes, args.timeout), sort_keys=True))
        elif args.command == "seed":
            print(json.dumps(seed(layout, args.peer, args.local_identity, args.peer_identity,
                                  args.max_bytes, args.timeout, args.max_size,
                                  args.peer_cache_root, args.force_warm, args.ssh, args.dry_run),
                             sort_keys=True))
        elif args.command == "identity":
            print(json.dumps(identity(args.golden, args.compiler, args.tart), sort_keys=True))
        elif args.command == "attach":
            print(attach(layout, args.vm, args.owner_pid))
        elif args.command == "settle":
            decision, reason, target = settle(
                layout, args.vm, args.runner_rc, args.capture_status, args.receipt,
                args.quarantine, args.runner_log, args.run_id, args.job_id)
            print(f"{decision}\t{reason}\t{target.name if target else ''}")
        elif args.command in ("process", "sweep"):
            options = {"vm_gone_timeout": args.vm_gone_timeout, "poll": args.poll,
                       "ccache": args.ccache, "max_size": args.max_size,
                       "trim_interval": args.trim_interval}
            presence = tart_presence(args.tart)
            if args.command == "process":
                print(process(layout, args.layer, presence, **options))
            else:
                print(json.dumps(sweep(layout, presence, **options), sort_keys=True))
        else:
            print(json.dumps(trim(layout, args.max_size, args.trim_interval)))
    except (OSError, ValueError, ReceiveError, SeedError) as exc:
        print(f"ccache_layer: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
