#!/usr/bin/env python3
"""Keep Spotlight out of the host's worktree roots.

VM stores already carry `.metadata_never_index` (docs/runbook.md, "A VM store
directory, excluded from Spotlight"). Worktree roots hold thousands of small
files and rebuilt build trees, so indexing them costs IO and CPU for nothing.
The roots come from the fleet profile's `[reclaim]` table (`worktrees_root`
and `extra_worktree_roots`), the same ones the checkout sweeps use.

The marker is created with O_CREAT|O_EXCL|O_NOFOLLOW, so a pass is idempotent
(an existing marker is left alone, whatever it holds) and never writes through
a link. A root that does not exist is skipped, not created. A root that is the
home directory, a whole volume or anything touching ~/Library is skipped:
turning off indexing there would reach far beyond worktrees.
"""
from __future__ import annotations

import os
import pathlib
from typing import Any

try:  # Python 3.11+; the 3.9 system interpreter has no tomllib.
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

MARKER = ".metadata_never_index"


def roots_from_table(table: Any) -> list[str]:
    if not isinstance(table, dict):
        return []
    out: list[str] = []
    candidates = [table.get("worktrees_root")]
    extra = table.get("extra_worktree_roots")
    if isinstance(extra, list):
        candidates.extend(extra)
    for value in candidates:
        if isinstance(value, str) and value.startswith("/") and value not in out:
            out.append(value)
    return out


def refusal(path: pathlib.Path) -> "str | None":
    resolved = pathlib.Path(os.path.realpath(path))
    home = pathlib.Path(os.path.realpath(os.path.expanduser("~")))
    library = home / "Library"
    if resolved in (pathlib.Path("/"), pathlib.Path("/Users"),
                    pathlib.Path("/Volumes"), home):
        return "whole-system or home directory"
    if resolved.parent == pathlib.Path("/Volumes"):
        return "whole volume"
    if resolved == library or library in resolved.parents or resolved in library.parents:
        return "touches ~/Library"
    return None


def mark(root: str) -> str:
    """created, present, or skipped (<why>) for one root. Never raises."""
    path = pathlib.Path(root)
    if path.is_symlink() or not path.is_dir():
        return "skipped (not a directory)"
    why = refusal(path)
    if why:
        return f"skipped ({why})"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        os.close(os.open(path / MARKER, flags, 0o644))
    except FileExistsError:
        return "present"
    except OSError as exc:
        return f"skipped ({exc.strerror or exc})"
    return "created"


def apply(table: Any, *, fix: bool) -> "dict[str, Any]":
    """The pass over a `[reclaim]` table: report in dry-run, write only under fix."""
    roots = roots_from_table(table)
    if not roots:
        return {"enabled": False}
    if not fix:
        return {"enabled": True, "mode": "dry-run", "roots": roots}
    return {"enabled": True, "mode": "fix", "roots": {r: mark(r) for r in roots}}


def run(*, fix: bool, profile: pathlib.Path) -> "dict[str, Any]":
    """One pass over the fleet profile's `[reclaim]` table. Never raises."""
    if tomllib is None or not profile.is_file():
        return {"enabled": False}
    try:
        with profile.open("rb") as handle:
            table = tomllib.load(handle).get("reclaim")
    except (OSError, ValueError):
        return {"enabled": False}
    return apply(table, fix=fix)
