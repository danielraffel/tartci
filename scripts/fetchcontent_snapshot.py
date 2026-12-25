#!/usr/bin/env python3
"""Publish a stable copy of Pulp's shared FetchContent sources for a VM mount.

Host builds keep writing to the shared cache: every `setup.sh --deps-only`
repeats a git checkout and submodule update in each dependency, which replaces
its git index and submodule configs, and creates and removes `.<dir>.lock`
directories, even when no source changes. A guest copying the live directory
then fails to open files that were just replaced, and the VM is lost.

`prepare SOURCE` copies the cache (copy-on-write on APFS) into a sibling
directory that nothing else writes, and prints its path. One copy serves every
boot until the sources change.

Each entry's copy must match the live entry as it was read before the copy:
the same files, sizes, modification times and link targets outside `.git`, and
the same checked-out commits. Replaced git metadata is therefore accepted and a
real source change is not: the entry is copied again, and if it keeps changing
nothing is published and the exit status is 75 (try again later).

Lock directories and half-made entries are never copied. A copied lock names a
process of another machine, and setup.sh in the guest would wait on it.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, Iterator, List, Optional

EX_TEMPFAIL = 75
ROOT_NAME = "tartci-fetchcontent-snapshots"
SNAPSHOT_PREFIX = "snap-"
WORK_PREFIXES = (".build-", ".trash-")
ATTEMPTS = 5
# Far longer than any VM lives between its boot and its copy of the sources.
KEEP_UNUSED_SECONDS = 3 * 86400
# Names setup.sh gives a directory it is still building or throwing away.
HALF_MADE = re.compile(r"\.(partial|incomplete\.\d+|stage\.\d+|old\.\d+)$")


class NotStable(Exception):
    """The sources changed while they were read or copied."""


class Unfinished(NotStable):
    """No git index or, for an archive, no marker: it is still being made."""


def _head(git: Path) -> List[str]:
    head = (git / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
    lines = [head]
    if head.startswith("ref: "):
        ref = git / head[5:]
        lines.append(ref.read_text(encoding="utf-8").strip() if ref.is_file() else "")
    return lines


def marker_of(entry: Path) -> Path:
    return entry.parent / f".{entry.name}.complete"


def entry_key(entry: Path) -> str:
    """Digest of an entry's sources and checked-out commits, not its git metadata.

    An archive entry has no git to check itself with: setup.sh trusts only its
    marker and downloads it again without one, so the marker counts too. For a
    git entry every run removes and rewrites the marker, so it does not.
    """
    lines: List[str] = []

    def walk(directory: str, prefix: str) -> None:
        with os.scandir(directory) as found:
            for item in found:
                if item.name in (".git", ".DS_Store"):
                    continue
                rel = prefix + item.name
                info = item.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    lines.append(json.dumps(["l", rel, os.readlink(item.path)]))
                elif stat.S_ISDIR(info.st_mode):
                    lines.append(json.dumps(["d", rel]))
                    walk(item.path, rel + "/")
                else:
                    lines.append(json.dumps(
                        ["f", rel, info.st_mode & 0o111, info.st_size, info.st_mtime_ns]))

    try:
        walk(str(entry), "")
        git = entry / ".git"
        if git.is_dir():
            if not (git / "index").is_file():
                raise Unfinished(f"{entry.name}: its first checkout has not finished")
            lines.append(json.dumps(["head", "", *_head(git)]))
            for directory, names, files in os.walk(git / "modules"):
                if "HEAD" in files:
                    lines.append(json.dumps(["head", os.path.relpath(directory, git),
                                             *_head(Path(directory))]))
                    # A nested submodule lives in modules/<name>/modules.
                    names[:] = [name for name in names if name == "modules"]
        else:
            try:
                marker = marker_of(entry).read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                raise Unfinished(f"{entry.name}: not marked complete yet") from None
            lines.append(json.dumps(["marker", "", *(
                line for line in marker.splitlines() if not line.startswith("completed="))]))
    except FileNotFoundError as exc:
        raise NotStable(f"{entry.name}: {exc.filename} disappeared") from exc
    return hashlib.sha256("\n".join(sorted(lines)).encode()).hexdigest()


def copy_entry(source: Path, target: Path) -> None:
    flags = "-Rpc" if sys.platform == "darwin" else "-Rp"  # -c: APFS copy-on-write
    result = subprocess.run(["/bin/cp", flags, str(source), str(target)],
                            capture_output=True, text=True, errors="replace", check=False)
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines()
        raise NotStable(f"{source.name}: {lines[-1] if lines else 'copy failed'}")


def drop_git_locks(entry: Path) -> None:
    """Git refuses to work beside a *.lock file, and its owner is not in the guest."""
    git = entry / ".git"
    if git.is_dir():
        for directory, _, files in os.walk(git):
            for name in files:
                if name.endswith(".lock"):
                    os.unlink(os.path.join(directory, name))


def entries(source: Path) -> List[Path]:
    return sorted(item for item in source.iterdir()
                  if not item.name.startswith(".") and not HALF_MADE.search(item.name)
                  and item.is_dir() and not item.is_symlink())


def snapshot_name(keys: Dict[str, str]) -> str:
    text = json.dumps(["v1", sorted(keys.items())])
    return SNAPSHOT_PREFIX + hashlib.sha256(text.encode()).hexdigest()[:32]


def copy_stable(entry: Path, build: Path, deadline: float) -> Optional[str]:
    """Copy one entry and return its key; None for an entry still being made."""
    why: NotStable = NotStable(entry.name)
    for attempt in range(1, ATTEMPTS + 1):
        target = build / entry.name
        try:
            key = entry_key(entry)
            copy_entry(entry, target)
            drop_git_locks(target)
            # Absent while a setup.sh run is re-checking a git entry; the
            # guest's setup.sh then checks it again itself.
            with contextlib.suppress(FileNotFoundError):
                shutil.copy2(marker_of(entry), marker_of(target))
            if entry_key(target) == key:
                return key
            why = NotStable(f"{entry.name}: its sources changed during the copy")
        except NotStable as exc:
            why = exc
        if target.exists():
            shutil.rmtree(target)
        with contextlib.suppress(FileNotFoundError):
            marker_of(target).unlink()
        if attempt == ATTEMPTS or time.monotonic() + attempt > deadline:
            break
        time.sleep(attempt)
    if isinstance(why, Unfinished):
        return None
    raise why


def source_keys(source: Path) -> Optional[Dict[str, str]]:
    keys: Dict[str, str] = {}
    for entry in entries(source):
        try:
            keys[entry.name] = entry_key(entry)
        except Unfinished:
            continue  # as in a published snapshot, which leaves it out too
        except NotStable:
            return None
    return keys


@contextlib.contextmanager
def locked(root: Path, deadline: float) -> Iterator[None]:
    with open(root / ".lock", "a", encoding="utf-8") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise NotStable("another boot is still copying the sources") from None
                time.sleep(0.2)
        yield


def discard(root: Path, path: Path) -> None:
    """Rename first: a half-deleted snapshot must never keep a usable name."""
    if not path.name.startswith(WORK_PREFIXES):
        aside = root / f".trash-{os.getpid()}-{path.name}"
        os.rename(path, aside)
        path = aside
    shutil.rmtree(path, ignore_errors=True)


def clear_leftovers(root: Path) -> None:
    """Under the lock, so every work directory belongs to a run that died."""
    for path in list(root.iterdir()):
        if path.name.startswith(WORK_PREFIXES):
            discard(root, path)


def prune(root: Path, keep: str) -> None:
    for path in list(root.iterdir()):
        if path.name.startswith(SNAPSHOT_PREFIX) and path.name != keep:
            if time.time() - path.stat().st_mtime > KEEP_UNUSED_SECONDS:
                discard(root, path)


def prepare(source: Path, timeout: float) -> Path:
    deadline = time.monotonic() + timeout
    source = source.resolve(strict=True)
    root = source.parent / ROOT_NAME
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink():
        raise OSError(f"{root} is a symbolic link")
    with contextlib.suppress(FileExistsError):
        (root / ".metadata_never_index").touch(exist_ok=False)
    with locked(root, deadline):
        clear_leftovers(root)
        keys = source_keys(source)
        if keys is not None:
            ready = root / snapshot_name(keys)
            if ready.is_dir():
                os.utime(ready)  # last use, for prune
                return ready
        build = root / f".build-{os.getpid()}"
        build.mkdir()
        try:
            copied: Dict[str, str] = {}
            for entry in entries(source):
                key = copy_stable(entry, build, deadline)
                if key is None:
                    print(f"fetchcontent-snapshot: left out {entry.name}: still being made",
                          file=sys.stderr)
                else:
                    copied[entry.name] = key
            final = root / snapshot_name(copied)
            if not final.is_dir():
                os.rename(build, final)
            os.utime(final)
        finally:
            if build.exists():
                shutil.rmtree(build, ignore_errors=True)
        prune(root, final.name)
        return final


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Stable FetchContent sources for a VM mount")
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("prepare", help="print the path of a snapshot of SOURCE")
    make.add_argument("source", type=Path)
    make.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args(argv)
    try:
        print(prepare(args.source, args.timeout))
        return 0
    except NotStable as exc:
        print(f"fetchcontent-snapshot: not stable: {exc}", file=sys.stderr)
        return EX_TEMPFAIL
    except OSError as exc:
        print(f"fetchcontent-snapshot: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
