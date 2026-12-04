"""Validation for Git object IDs supported by GitHub repositories."""

from __future__ import annotations

import re


FULL_OBJECT_ID_RE = re.compile(r"^(?:[0-9a-f]{64}|[0-9a-f]{40})$")


def is_full_object_id(value: object) -> bool:
    """Return whether value is an exact lowercase SHA-1 or SHA-256 object ID."""
    return isinstance(value, str) and FULL_OBJECT_ID_RE.fullmatch(value) is not None


def full_object_id_pattern(*, abbreviated: bool = False) -> str:
    """Return a bounded pattern for full IDs, optionally including abbreviations."""
    if abbreviated:
        return r"(?<![0-9a-f])(?:[0-9a-f]{64}|[0-9a-f]{40}|[0-9a-f]{7,39})(?![0-9a-f])"
    return r"(?<![0-9a-f])(?:[0-9a-f]{64}|[0-9a-f]{40})(?![0-9a-f])"
