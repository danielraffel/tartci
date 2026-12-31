"""Folders no reclaim tier may touch, by name, whatever their age.

    [reclaim]
    keep_folders = [".fleet-pass-*", "special-*"]

A pattern names one folder at any depth below a scan root; the folder and
everything in it stays. Pulp's own reapers do not read this list.
"""

from __future__ import annotations

import fnmatch
import pathlib
from typing import Any, Iterable

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - launchd hosts run 3.11+
    tomllib = None  # type: ignore[assignment]

KEY = "keep_folders"


def validate(table: dict[str, Any]) -> list[str]:
    value = table.get(KEY, [])
    if not isinstance(value, list) or not all(
            isinstance(name, str) and "/" not in name and name.strip("*? ") for name in value):
        return [f"reclaim.{KEY} must be a list of folder name patterns, "
                "without a slash and not only wildcards"]
    return []


def of(table: Any) -> tuple[str, ...]:
    """The patterns of a `[reclaim]` table. A bad value raises: it names folders to protect."""
    if not isinstance(table, dict):
        return ()
    problems = validate(table)
    if problems:
        raise ValueError(problems[0])
    return tuple(table.get(KEY, []))


def read(profile: pathlib.Path) -> tuple[str, ...]:
    """The installed profile's patterns. A profile that is there and unreadable raises."""
    try:
        with profile.open("rb") as handle:
            if tomllib is None:
                raise ValueError("no tomllib (needs Python 3.11+)")
            return of(tomllib.load(handle).get("reclaim"))
    except FileNotFoundError:
        return ()


def match(names: Iterable[str], patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for name in names for pattern in patterns)
