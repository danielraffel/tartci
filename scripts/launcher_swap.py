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


def swap(target: Path, candidate: Path, backup: Path) -> dict:
    if not bundle_valid(candidate):
        raise SystemExit(f"launcher swap refused: the candidate is not a valid bundle: {candidate}")
    if _exists(backup):
        raise SystemExit(f"launcher swap refused: the backup path already exists: {backup}")
    backup.parent.mkdir(parents=True, exist_ok=True)
    if not _exists(target):
        _fault("install")
        os.rename(str(candidate), str(target))
        _fsync_dir(target.parent)
        return {"ok": True, "had_previous": False, "mode": "rename"}
    if _exchange(candidate, target):
        # The candidate path now holds the previous bundle.
        _fsync_dir(target.parent)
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
    try:
        _fault("install")
        os.rename(str(candidate), str(target))
    except OSError:
        os.rename(str(backup), str(target))
        _fsync_dir(target.parent)
        raise
    _fsync_dir(target.parent)
    return {"ok": True, "had_previous": True, "mode": "rename"}


def restore(target: Path, backup: Path, aside: Path, had_previous: bool) -> dict:
    """Put the previous bundle back; never delete the live path in place."""
    result = {"ok": True, "restored": False, "removed_failed": True, "aside": None}
    if _exists(backup):
        if _exists(target):
            os.rename(str(target), str(aside))
            result["aside"] = str(aside)
        _fault("restore")
        os.rename(str(backup), str(target))
        _fsync_dir(target.parent)
        result["restored"] = True
    elif not had_previous and _exists(target):
        # A first install: there is nothing to restore, so retire the new one.
        os.rename(str(target), str(aside))
        _fsync_dir(target.parent)
        result["aside"] = str(aside)
    # Else the swap never happened and the live bundle is still the previous one.
    if result["aside"]:
        result["removed_failed"] = remove_tree(Path(result["aside"]))
    if had_previous and not bundle_valid(target):
        result["ok"] = False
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
    valid_cmd = sub.add_parser("valid")
    valid_cmd.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    if args.command == "swap":
        print(json.dumps(swap(args.target, args.candidate, args.backup)))
        return 0
    if args.command == "restore":
        try:
            value = restore(args.target, args.backup, args.aside, args.had_previous == "1")
        except OSError as exc:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
            return 1
        print(json.dumps(value))
        return 0 if value["ok"] else 1
    return 0 if bundle_valid(args.path) else 1


if __name__ == "__main__":
    raise SystemExit(main())
