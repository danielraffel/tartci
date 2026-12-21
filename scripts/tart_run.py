"""Default options for Tart launches from Python."""
from __future__ import annotations

import re
import sys


class HelpUnavailable(ValueError):
    """Tart did not return usable run help."""


def run_options(returncode: int, help_text: str) -> list[str]:
    if returncode or not re.search(r"^[ \t]*--no-graphics(?:\s|$)", help_text, re.MULTILINE):
        raise HelpUnavailable("TartCI could not read tart run --help.")
    if re.search(r"^[ \t]*--no-audio(?:\s|$)", help_text, re.MULTILINE):
        return ["--no-audio"]
    print("Tart does not support --no-audio. Audio pass-through may be active.", file=sys.stderr)
    return []
