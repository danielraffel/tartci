#!/usr/bin/env python3
"""Replace and restore the sealed TartCI launcher bundle without a gap.

The fleet installer used to replace the launcher with two renames and undo a
failed install with `rm -rf` of the new bundle. A launcher's support tree is
deliberately read-only, so that `rm -rf` removed Contents/MacOS and stopped at
Contents/Resources/support; under `set -e` the restore trap then aborted before
it renamed the previous launcher back or released the pool transition lock
(m5studio, 2026-12-06). The host was left with a bundle with no executable and
an orphaned lock, and every documented recovery refused.

Here nothing is deleted in place:

* `swap` exchanges the verified candidate with the live bundle in one
  renamex_np(RENAME_SWAP) on macOS, so the launcher path always names a whole
  bundle, then moves the previous bundle into the install's backup directory.
  Where the exchange is unavailable it falls back to two renames, and puts the
  previous bundle back if the second rename fails.
* `restore` renames the failed bundle aside, renames the previous one back,
  and only then tries to remove the failed one (making it writable first). A
  removal failure leaves a stray directory, never a broken launcher.

Both print one JSON line and exit 0 on success. Python 3.9 compatible.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import json
import os
import shutil
import stat
import sys
from pathlib import Path

RENAME_SWAP = 0x00000002


def _fsync_dir(path: Path) -> None:
    try:
        descriptor = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _exchange(first: Path, second: Path) -> bool:
    """Atomically exchange two paths (macOS renamex_np RENAME_SWAP)."""
    if os.environ.get("TARTCI_LAUNCHER_SWAP_NO_EXCHANGE") == "1" or sys.platform != "darwin":
        return False
    name = ctypes.util.find_library("c")
    if not name:
        return False
    libc = ctypes.CDLL(name, use_errno=True)
    renamex = getattr(libc, "renamex_np", None)
    if renamex is None:
        return False
    renamex.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    renamex.restype = ctypes.c_int
    return renamex(os.fsencode(str(first)), os.fsencode(str(second)), RENAME_SWAP) == 0


def _fault(step: str) -> None:
    """Test hook: fail at a named step (only under TARTCI_TESTING=1)."""
    if os.environ.get("TARTCI_TESTING") == "1" and os.environ.get("TARTCI_LAUNCHER_SWAP_FAULT") == step:
        raise OSError(f"injected fault at {step}")


def _die(step: str) -> None:
    """Test hook: die like a SIGKILL at a named step (only under TARTCI_TESTING=1)."""
    if os.environ.get("TARTCI_TESTING") == "1" and os.environ.get("TARTCI_LAUNCHER_SWAP_DIE") == step:
        os._exit(137)


def bundle_valid(path: Path) -> bool:
    """A bundle the launcher path may name: an app directory with an executable."""
    macos = path / "Contents" / "MacOS"
    if path.is_symlink() or not path.is_dir() or macos.is_symlink() or not macos.is_dir():
        return False
    return any(entry.is_file() and os.access(entry, os.X_OK) for entry in macos.iterdir())


def remove_tree(path: Path) -> bool:
    """Best-effort removal of a (possibly read-only) tree; True when it is gone."""
    if not _exists(path):
        return True
    if path.is_symlink() or not path.is_dir():
        try:
            path.unlink()
        except OSError:
            return False
        return True
    for root, dirs, _files in os.walk(str(path)):
        for name in [root, *[os.path.join(root, d) for d in dirs]]:
            try:
                mode = os.lstat(name).st_mode
                if not stat.S_ISLNK(mode):
                    os.chmod(name, stat.S_IMODE(mode) | stat.S_IWUSR | stat.S_IXUSR | stat.S_IRUSR)
            except OSError:
                pass
    shutil.rmtree(str(path), ignore_errors=True)
    return not _exists(path)


def _journal(backup: Path) -> Path:
    return backup.with_name(backup.name + ".swap-journal")


def _identity(path: Path) -> list[int] | None:
    try:
        info = os.lstat(str(path))
    except OSError:
        return None
    return [info.st_dev, info.st_ino]


def swap(target: Path, candidate: Path, backup: Path) -> dict:
    if not bundle_valid(candidate):
        raise SystemExit(f"launcher swap refused: the candidate is not a valid bundle: {candidate}")
    if _exists(backup):
        raise SystemExit(f"launcher swap refused: the backup path already exists: {backup}")
    backup.parent.mkdir(parents=True, exist_ok=True)
    # Which directory is the NEW bundle, by inode, kept beside the backup for
    # the install's lifetime: if this process dies after the exchange,
    # `restore --candidate` can tell that the candidate path holds the
    # previous bundle and must be exchanged back, not deleted.
    journal = _journal(backup)
    journal.write_text(json.dumps({"new": _identity(candidate)}))
    _fsync_dir(journal.parent)
    if not _exists(target):
        _fault("install")
        os.rename(str(candidate), str(target))
        _fsync_dir(target.parent)
        return {"ok": True, "had_previous": False, "mode": "rename"}
    if _exchange(candidate, target):
        # The candidate path now holds the previous bundle.
        _fsync_dir(target.parent)
        _die("after-exchange")
        try:
            _fault("after-exchange")
            os.rename(str(candidate), str(backup))
        except OSError:
            # Exchange back, so the live path is the previous bundle again.
            _exchange(candidate, target)
            _fsync_dir(target.parent)
            raise
        _fsync_dir(target.parent)
        _fsync_dir(backup.parent)
        return {"ok": True, "had_previous": True, "mode": "exchange"}
    os.rename(str(target), str(backup))
    _fsync_dir(target.parent)
    _fsync_dir(backup.parent)
    _die("after-backup")
    try:
        _fault("install")
        os.rename(str(candidate), str(target))
    except OSError:
        os.rename(str(backup), str(target))
        _fsync_dir(target.parent)
        raise
    _fsync_dir(target.parent)
    return {"ok": True, "had_previous": True, "mode": "rename"}


def _put_back(target: Path, previous: Path, aside: Path) -> None:
    """Make `previous` the live bundle and move what was live to `aside`.

    One exchange where available, so the live path is never empty; else
    two renames.
    """
    if _exists(target) and _exchange(previous, target):
        _fsync_dir(target.parent)
        _die("restore-mid")
        os.rename(str(previous), str(aside))
    else:
        if _exists(target):
            os.rename(str(target), str(aside))
        _die("restore-mid")
        try:
            _fault("restore")
            os.rename(str(previous), str(target))
        except OSError:
            # An ordinary failure of the second rename: put what was live
            # back, so the live path is never left empty (a whole bundle,
            # the failed one, is better than none), then report it.
            if _exists(aside) and not _exists(target):
                os.rename(str(aside), str(target))
                _fsync_dir(target.parent)
            raise
    _fsync_dir(target.parent)
    _fsync_dir(aside.parent)


def restore(target: Path, backup: Path, aside: Path, had_previous: bool,
            candidate: Path | None = None) -> dict:
    """Put the previous bundle back; never delete the live path in place.

    `candidate` is the path the new bundle was swapped from. It is removed
    only when it is known to hold the NEW bundle; a swap that died after its
    exchange leaves the PREVIOUS bundle there, and that is exchanged back.
    """
    result = {"ok": True, "restored": False, "removed_failed": True, "aside": None}
    journal = _journal(backup)
    new_identity = None
    if journal.is_file():
        try:
            new_identity = json.loads(journal.read_text()).get("new")
        except (OSError, ValueError):
            new_identity = None
    candidate_is_new = (candidate is not None and _exists(candidate)
                        and (not journal.exists() or _identity(candidate) == new_identity))
    candidate_is_previous = (candidate is not None and _exists(candidate) and journal.exists()
                             and new_identity is not None
                             and _identity(target) == new_identity
                             and _identity(candidate) != new_identity)
    if _exists(backup):
        _put_back(target, backup, aside)
        result["restored"] = True
        result["aside"] = str(aside)
    elif candidate_is_previous:
        # The swap died after its exchange: the live path is the new bundle
        # and the candidate path holds the previous one.
        _put_back(target, candidate, aside)
        result["restored"] = True
        result["aside"] = str(aside)
    elif not had_previous and _exists(target) and _identity(target) == new_identity:
        # A first install: there is nothing to restore, so retire the new one.
        os.rename(str(target), str(aside))
        _fsync_dir(target.parent)
        result["aside"] = str(aside)
    # Else the swap never happened and the live bundle is still the previous one.
    if result["aside"] and _exists(Path(result["aside"])):
        result["removed_failed"] = remove_tree(Path(result["aside"]))
    if candidate_is_new and _exists(candidate):
        remove_tree(candidate)
    if had_previous and not bundle_valid(target):
        result["ok"] = False
    if result["ok"]:
        journal.unlink(missing_ok=True)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    swap_cmd = sub.add_parser("swap")
    swap_cmd.add_argument("--target", type=Path, required=True)
    swap_cmd.add_argument("--candidate", type=Path, required=True)
    swap_cmd.add_argument("--backup", type=Path, required=True)
    restore_cmd = sub.add_parser("restore")
    restore_cmd.add_argument("--target", type=Path, required=True)
    restore_cmd.add_argument("--backup", type=Path, required=True)
    restore_cmd.add_argument("--aside", type=Path, required=True)
    restore_cmd.add_argument("--had-previous", choices=("0", "1"), required=True)
    restore_cmd.add_argument("--candidate", type=Path)
    valid_cmd = sub.add_parser("valid")
    valid_cmd.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    if args.command == "swap":
        print(json.dumps(swap(args.target, args.candidate, args.backup)))
        return 0
    if args.command == "restore":
        try:
            value = restore(args.target, args.backup, args.aside, args.had_previous == "1",
                            args.candidate)
        except OSError as exc:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
            return 1
        print(json.dumps(value))
        return 0 if value["ok"] else 1
    return 0 if bundle_valid(args.path) else 1


if __name__ == "__main__":
    raise SystemExit(main())
