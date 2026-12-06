"""Detect PATH entries that shadow TartCI's installed command entrypoints."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, List, Dict, Optional

ENTRYPOINTS = ("leased-build", "agent-hygiene", "tartci")


def shadows(home: Path, path: Optional[str] = None,
            names: Iterable[str] = ENTRYPOINTS) -> List[Dict[str, str]]:
    """Return executable PATH files found before their installed counterpart."""
    home = Path(home)
    installed_dir = home / ".local" / "bin"
    parts = [Path(part) for part in (path if path is not None else os.environ.get("PATH", "")).split(os.pathsep) if part]
    result: List[Dict[str, str]] = []
    for name in names:
        installed = installed_dir / name
        if not installed.is_file():
            continue
        try:
            installed_resolved = installed.resolve()
        except OSError:
            continue
        installed_index = next((i for i, directory in enumerate(parts)
                                if directory / name == installed), None)
        if installed_index is None:
            # If the canonical directory is not on PATH, the installed entrypoint
            # cannot be shadowed by PATH selection.
            continue
        for index, directory in enumerate(parts[:installed_index]):
            candidate = directory / name
            if not candidate.is_file() or not os.access(candidate, os.X_OK):
                continue
            try:
                candidate_resolved = candidate.resolve()
            except OSError:
                continue
            if candidate_resolved == installed_resolved:
                continue
            result.append({"name": name, "shadow": str(candidate),
                           "installed": str(installed),
                           "shadow_index": str(index),
                           "installed_index": str(installed_index)})
            break
    return result


if __name__ == "__main__":
    import sys
    for row in shadows(Path(sys.argv[1]), sys.argv[2]):
        print("{shadow}\t{installed}\t{name}".format(**row))
