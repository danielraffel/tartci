"""scripts/lint.sh must parse under macOS /bin/bash 3.2, which runs the pre-push gate."""

import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OLD_SHAPE = """#!/bin/bash
x=()
while IFS= read -r f; do x+=("$f"); done < <(
  {
    case "$1" in
      *.*) ;;
      *) echo a ;;
    esac
  } | sort
)
"""


def bash32() -> bool:
    try:
        out = subprocess.run(["/bin/bash", "-c", "echo ${BASH_VERSINFO[0]}"],
                             capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return False
    return out == "3"


def syntax_ok(path: Path) -> bool:
    return subprocess.run(["/bin/bash", "-n", str(path)], capture_output=True).returncode == 0


class LintBash32Tests(unittest.TestCase):
    """Where /bin/bash is not 3.2 (Linux, a newer macOS) these still pass: the
    parse check is then the current bash's, and the control needs 3.2 to fail."""

    def test_lint_script_parses_under_bin_bash(self):
        self.assertTrue(syntax_ok(ROOT / "scripts" / "lint.sh"))

    def test_control_the_old_inline_case_shape_is_rejected_by_bash_3_2(self):
        if not bash32():
            return  # only bash 3.2 fails this shape; nothing to control for
        with tempfile.TemporaryDirectory() as td:
            fixture = Path(td) / "old.sh"
            fixture.write_text(OLD_SHAPE)
            self.assertFalse(syntax_ok(fixture), "the instrument cannot see the 3.2 parse failure")


class LintPosixFallbackTests(unittest.TestCase):
    def test_lint_script_passes_a_posix_syntax_check_with_the_current_bash(self):
        done = subprocess.run(["bash", "-n", str(ROOT / "scripts" / "lint.sh")], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
