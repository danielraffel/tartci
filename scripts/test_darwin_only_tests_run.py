#!/usr/bin/env python3
"""Every macOS-only test must be run somewhere, or say why it is not.

CI's unit-test jobs run on Linux, so a test gated on Darwin
(`skipUnless(sys.platform == "darwin")`, `os.uname().sysname`, or a
`skipTest` under such an `if`) skips there and is reported as passing.
test_macos_launcher_runtime skipped that way for 11 days while all 14 of its
tests failed on macOS (tartci#1868).

This test finds every test module with a Darwin gate and fails unless the
module is either run by a macOS CI job (a workflow job whose `runs-on` names
macOS and whose steps run unittest over scripts/, or name the module) or
listed in ALLOWED with the reason no macOS job runs it. A listed module that
no longer has a Darwin gate, or that a macOS job now runs, is a stale entry and
also fails, so the list cannot drift into decoration.
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
WORKFLOWS = ROOT / ".github" / "workflows"

# Pre-push (scripts/prepush.sh) runs on the fleet's Macs, so changed modules
# and their importers do get a macOS run there; nothing else does.
_PREPUSH = "no macOS CI job; runs only in scripts/prepush.sh on a Mac"
ALLOWED = {
    "test_disk_pressure_purgeable": f"{_PREPUSH} (the swift free-space helper)",
    "test_disk_reclaim": f"{_PREPUSH} (darwin task-policy priority)",
    "test_launcher_swap": f"{_PREPUSH} (renamex_np exchange)",
    "test_linux_fleet_lane": f"{_PREPUSH} (macOS setuid /usr/bin/sudo)",
    "test_macos_launcher_runtime": (
        f"{_PREPUSH} (native launcher); its fixture's import closure is "
        "checked on every platform by test_launch_set"),
    "test_signing_prompt_guard": f"{_PREPUSH} (launcher builder)",
    "test_tcc_prompt": f"{_PREPUSH} (window server)",
    "test_vm_reap": f"{_PREPUSH} (macOS file flags)",
    "test_windows_golden_admission": f"{_PREPUSH} (APFS clone snapshot)",
}

DARWIN = re.compile(r"darwin", re.IGNORECASE)


def darwin_gates(source: str) -> list[int]:
    """Line numbers of skips whose condition names Darwin."""
    lines: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if (isinstance(node, ast.Call) and node.args
                and ast.unparse(node.func).split(".")[-1] in {"skipUnless", "skipIf"}
                and DARWIN.search(ast.unparse(node.args[0]))):
            lines.append(node.lineno)
        elif isinstance(node, ast.If) and DARWIN.search(ast.unparse(node.test)):
            for child in ast.walk(ast.Module(body=node.body, type_ignores=[])):
                name = (ast.unparse(child.func).split(".")[-1]
                        if isinstance(child, ast.Call) else "")
                if name in {"skipTest", "SkipTest"}:
                    lines.append(node.lineno)
                    break
    return sorted(set(lines))


def darwin_gated_modules(scripts: Path = SCRIPTS) -> dict[str, list[int]]:
    found = {}
    for path in sorted(scripts.glob("test_*.py")):
        gates = darwin_gates(path.read_text(encoding="utf-8"))
        if gates:
            found[path.stem] = gates
    return found


def _jobs(text: str) -> list[str]:
    """Each job's block of a workflow, split at two-space job keys."""
    body = text.split("\njobs:\n", 1)[-1]
    return re.split(r"\n(?=  [A-Za-z0-9_-]+:\s*\n)", body)


def macos_run_modules(workflows: Path = WORKFLOWS) -> tuple[bool, set[str]]:
    """(a macOS job runs the whole scripts suite, modules a macOS job names)."""
    whole, named = False, set()
    for path in sorted(workflows.glob("*.y*ml")):
        for job in _jobs(path.read_text(encoding="utf-8")):
            runs_on = re.search(r"^\s+runs-on:\s*(.+)$", job, re.MULTILINE)
            if not runs_on or not re.search(r"macos", runs_on.group(1), re.IGNORECASE):
                continue
            if re.search(r"unittest\s+discover\s+-s\s+scripts\b", job):
                whole = True
            named.update(re.findall(r"\b(test_[A-Za-z0-9_]+)\b", job))
    return whole, named


class DarwinOnlyTestsRun(unittest.TestCase):

    def test_every_darwin_gated_module_is_run_or_allowed(self) -> None:
        gated = darwin_gated_modules()
        whole, named = macos_run_modules()
        unrun = {m: lines for m, lines in gated.items()
                 if not whole and m not in named and m not in ALLOWED}
        self.assertEqual({}, unrun,
                         "these modules skip their macOS tests in Linux CI and no macOS "
                         "job runs them: add a macOS job, or list each in ALLOWED with "
                         "the reason (module: lines of the Darwin gates)")

    def test_allowed_entries_are_not_stale(self) -> None:
        gated = darwin_gated_modules()
        whole, named = macos_run_modules()
        stale = sorted(m for m in ALLOWED if m not in gated or whole or m in named)
        self.assertEqual([], stale, "remove these from ALLOWED: no Darwin gate is left, "
                                    "or a macOS job now runs them")
        for module, reason in ALLOWED.items():
            self.assertTrue(reason.strip(), f"{module} needs a reason")

    def test_the_detector_sees_each_gate_form(self) -> None:
        # Control: every form the repository uses is detected, and a
        # non-Darwin gate is not.
        forms = {
            '@unittest.skipUnless(os.uname().sysname == "Darwin", "x")\nclass A: pass\n': 1,
            '@unittest.skipUnless(sys.platform == "darwin" and ok, "x")\ndef t(): pass\n': 1,
            'def t(self):\n    if sys.platform != "darwin":\n        self.skipTest("x")\n': 1,
            'if os.uname().sysname != "Darwin":\n    raise unittest.SkipTest("x")\n': 1,
            '@unittest.skipIf(sys.version_info < (3, 11), "x")\ndef t(): pass\n': 0,
            'if sys.platform == "darwin":\n    X = 1\n': 0,
        }
        for source, count in forms.items():
            with self.subTest(source=source):
                self.assertEqual(count, len(darwin_gates(source)))

    def test_the_detector_finds_the_module_that_went_unrun(self) -> None:
        # Control on the real tree: the module behind tartci#1868 is found.
        self.assertIn("test_macos_launcher_runtime", darwin_gated_modules())

    def test_a_macos_job_counts_and_a_linux_job_does_not(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            wf = Path(td)
            (wf / "ci.yml").write_text(
                "on: push\njobs:\n"
                "  lint:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - run: python3 -m unittest discover -s scripts -p 'test_*.py'\n"
                "  mac:\n    runs-on: [self-hosted, macOS, ARM64]\n    steps:\n"
                "      - run: python3 -m unittest scripts/test_vm_reap.py\n")
            self.assertEqual((False, {"test_vm_reap"}), macos_run_modules(wf))
            (wf / "ci.yml").write_text(
                "on: push\njobs:\n"
                "  mac:\n    runs-on: macos-15\n    steps:\n"
                "      - run: python3 -m unittest discover -s scripts -p 'test_*.py'\n")
            self.assertTrue(macos_run_modules(wf)[0])


if __name__ == "__main__":
    unittest.main()
