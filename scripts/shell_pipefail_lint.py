#!/usr/bin/env python3
"""Find grep-quiet pipelines whose writer can be SIGPIPE'd under pipefail."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import List, Optional, Set, Tuple

PATTERN = re.compile(r"\|\s*grep\s+(?:-q[^\s]*|--quiet\b)[^&\n]*&&")
BASELINE = Path(__file__).with_name("shell_pipefail_baseline.txt")
SHELL_SHEBANG = re.compile(r"^#!.*(?:/|\s)(?:ba)?sh(?:\s|$)")


def files() -> list[Path]:
    tracked = subprocess.run(["git", "ls-files", "-z", "*.sh"],
                             check=True, capture_output=True, text=False).stdout
    paths = {Path(raw.decode()) for raw in tracked.split(b"\0") if raw}
    for root in (Path("scripts"), Path("providers")):
        for path in root.rglob("*"):
            if path.is_file() and "." not in path.name:
                try:
                    first = path.read_text(errors="replace").splitlines()[0]
                    if SHELL_SHEBANG.match(first):
                        paths.add(path)
                except OSError:
                    pass
    return sorted(paths)


def baseline() -> Set[Tuple[str, int]]:
    rows: Set[Tuple[str, int]] = set()
    if BASELINE.exists():
        for line in BASELINE.read_text().splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            location = line.split(" ", 1)[0]
            path, number = location.rsplit(":", 1)
            rows.add((path, int(number)))
    return rows


def violations(path: Path, text: str, known: Optional[Set[Tuple[str, int]]] = None) -> List[str]:
    known = known or set()
    if "pipefail" not in text:
        return []
    return [f"{path}:{number}: grep -q pipeline can mask a writer failure under pipefail"
            for number, line in enumerate(text.splitlines(), 1)
            if PATTERN.search(line) and (str(path), number) not in known]


def main() -> int:
    known = baseline()
    failures = 0
    for path in files():
        for finding in violations(path, path.read_text(errors="replace"), known):
            print(finding)
            failures += 1
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
