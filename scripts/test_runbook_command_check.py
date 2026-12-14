#!/usr/bin/env python3
"""Tests for the documentation command and path drift guard."""

from __future__ import annotations

import os
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import runbook_command_check as check


DISPATCHER = """#!/bin/sh
case \"${1:-help}\" in
  flat) shift; tartci_verified_python_run \"$HERE/scripts/flat.py\" \"$@\" ;;
  other) shift; tartci_verified_python_run \"$HERE/scripts/other.py\" \"$@\" ;;
  nested) shift; tartci_verified_python_run \"$HERE/scripts/nested.py\" \"$@\" ;;
  known) shift; tartci_verified_python_run \"$HERE/scripts/known.py\" \"$@\" ;;
  chosen) shift; tartci_verified_python_run \"$HERE/scripts/chosen.py\" \"$@\" ;;
  computed) shift; tartci_verified_python_run \"$HERE/scripts/computed.py\" \"$@\" ;;
  parents) shift; tartci_verified_python_run \"$HERE/scripts/parents.py\" \"$@\" ;;
  broken) shift; tartci_verified_python_run \"$HERE/scripts/broken.py\" \"$@\" ;;
  bare) shift; tartci_verified_python_run \"$HERE/scripts/bare.py\" \"$@\" ;;
  gone) shift; tartci_verified_python_run \"$HERE/scripts/gone.py\" \"$@\" ;;
  ownership) shift; tartci_verified_python_run \"$HERE/scripts/ownership.py\" \"$@\" ;;
  multiple) shift; tartci_verified_python_run \"$HERE/scripts/multiple.py\" \"$@\" ;;
  escape) shift; tartci_verified_python_run \"$HERE/scripts/../../outside.py\" \"$@\" ;;
  link) shift; tartci_verified_python_run \"$HERE/scripts/link.py\" \"$@\" ;;
  shellfn) shift; cmd_shellfn \"$@\" ;;
  setup) cmd_setup ;;
  -h) usage ;;
  *) exit 2 ;;
esac
"""

SCRIPTS = {
    "flat.py": "import argparse\np = argparse.ArgumentParser()\np.add_argument('--json', action='store_true')\np.add_argument('-q', '--quiet')\np.add_argument('target')\n",
    "other.py": "import argparse\np = argparse.ArgumentParser()\np.add_argument('--only-other')\n",
    "nested.py": "s = p.add_subparsers()\ns.add_parser('a').add_argument('--deep')\n",
    "known.py": "p.parse_known_args()\np.add_argument('--json')\n",
    "chosen.py": "import argparse\np = argparse.ArgumentParser()\np.add_argument('action', choices=['good', 'other'])\np.add_argument('--json')\n",
    "computed.py": "import argparse\np = argparse.ArgumentParser()\nfor name in NAMES:\n    p.add_argument(name)\n",
    "parents.py": "p = argparse.ArgumentParser(parents=[base])\np.add_argument('--json')\n",
    "broken.py": "def (:\n",
    "bare.py": "from helpers import build\nparser = build()\n",
    "ownership.py": "import argparse\n\nclass Other:\n    def add_argument(self, *args):\n        pass\n\nparser = argparse.ArgumentParser()\nother = Other()\nother.add_argument('--other-only')\nparser.add_argument('--json')\n",
    "multiple.py": "import argparse\nprimary = argparse.ArgumentParser()\nhelper = argparse.ArgumentParser()\nhelper.add_argument('--helper-only')\nprimary.add_argument('--json')\n",
}


class RunbookCommandCheckTests(unittest.TestCase):
    def fixture(self, body: str) -> Path:
        base = Path(tempfile.mkdtemp(prefix="runbook-check-"))
        root = base / "checkout"
        (root / "docs").mkdir(parents=True)
        (root / "scripts").mkdir()
        (root / "tartci").write_text(DISPATCHER)
        for name, text in SCRIPTS.items():
            (root / "scripts" / name).write_text(text)
        (base / "outside.py").write_text("p.add_argument('--outside-only')\n")
        (base / "outside.txt").write_text("secret\n")
        os.symlink(base / "outside.py", root / "scripts" / "link.py")
        (root / "AGENTS.md").write_text("")
        (root / "docs" / "fixture.md").write_text(body)
        return root

    def run_check(self, *commands: str) -> tuple[list[str], list[str]]:
        body = "```sh\n" + "\n".join(commands) + "\n```\n"
        findings, unverified = check.scan(self.fixture(body))
        return [str(f) for f in findings], [str(u) for u in unverified]

    def test_current_tree_has_no_findings(self) -> None:
        findings, _ = check.scan(Path(__file__).resolve().parents[1])
        self.assertEqual([], [str(f) for f in findings])

    def test_dispatcher_describe_is_json_and_side_effect_free(self) -> None:
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as state:
            result = subprocess.run([str(root / "tartci"), "setup", "--describe"],
                                    cwd=root, env={**os.environ, "TARTCI_HOME": state + "/home"},
                                    capture_output=True, text=True, check=False)
            self.assertEqual(0, result.returncode)
            self.assertEqual(["setup"], json.loads(result.stdout)["argv"])
            self.assertFalse(Path(state, "home").exists())

    def test_oracle_refuses_a_command_that_routes_to_several_scripts(self) -> None:
        root = Path(__file__).resolve().parents[1]
        self.assertIsNone(check._oracle_parser(root, ["host", "quiet", "on"]))

    def test_oracle_describes_a_single_script_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            (root / "tartci").write_text(
                'case "${1:-help}" in\n  one) shift; python3 "$HERE/scripts/one.py" "$@" ;;\nesac\n')
            (root / "scripts" / "one.py").write_text(
                "import argparse\np = argparse.ArgumentParser()\np.add_argument('--alpha')\n")
            import tartci_describe
            data = tartci_describe.describe(root, ["one"])
            self.assertTrue(data["verified"])
            self.assertEqual(["--alpha"], data["options"])

    def test_oracle_puts_describe_before_a_double_dash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            (root / "scripts" / "tartci_describe.py").write_text("")
            dispatcher = root / "tartci"
            dispatcher.write_text('#!/bin/sh\necho "{\\"verified\\": true, \\"options\\": [\\"$*\\"]}"\n')
            dispatcher.chmod(0o755)
            parser = check._oracle_parser(root, ["x", "a", "--", "cmd"])
            self.assertEqual(frozenset(["x --describe a -- cmd"]), parser)

    def test_describe_after_double_dash_is_not_intercepted(self) -> None:
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as state:
            result = subprocess.run([str(root / "tartci"), "help", "--", "--describe"],
                                    cwd=root, env={**os.environ, "TARTCI_HOME": state + "/home"},
                                    capture_output=True, text=True, check=False, timeout=20)
            self.assertNotIn('"verified"', result.stdout)

    def test_options_of_a_flat_parser_are_validated(self) -> None:
        findings, unverified = self.run_check(
            "tartci flat --json -q x target", "tartci flat --quiet=1 -- --anything", "tartci flat -h",
            "tartci flat --quiet -5 target")
        self.assertEqual([], findings + unverified)
        findings, _ = self.run_check("tartci flat --renamed", "tartci flat -z", "tartci flat --js")
        self.assertEqual(3, len(findings), findings)
        self.assertIn("unknown tartci option '--renamed' for 'tartci flat'", findings[0])
        self.assertIn("unknown tartci option '-z'", findings[1])
        self.assertIn("'--js'", findings[2])

    def test_options_are_scoped_to_their_command(self) -> None:
        findings, _ = self.run_check("tartci flat --only-other", "tartci other --json", "tartci other --only-other")
        self.assertEqual(2, len(findings), findings)

    def test_top_level_names_and_options(self) -> None:
        findings, _ = self.run_check("tartci bogus", "tartci --bogus", "tartci --help", "tartci -V", "tartci help")
        self.assertEqual(3, len(findings), findings)
        self.assertIn("unknown tartci command 'bogus'", findings[0])
        self.assertIn("unknown tartci option '--bogus'", findings[1])

    def test_every_invocation_on_a_line_is_checked(self) -> None:
        findings, _ = self.run_check("tartci flat --json && tartci flat --nope | cat", "echo $(tartci flat --nope2)")
        self.assertEqual(2, len(findings), findings)

    def test_inline_command_spans_are_checked(self) -> None:
        body = ("| `tartci flat --json` | ok |\n| `tartci flat --renamed` | stale |\n"
                "| `tartci bogus` | stale |\n| `tartci flat <a b>` | placeholder |\n"
                "```text\n`tartci flat --inside-fence`\n```\n")
        findings, _ = check.scan(self.fixture(body))
        messages = [str(f) for f in findings]
        self.assertEqual(2, len(messages), messages)
        self.assertIn("fixture.md:2: unknown tartci option '--renamed'", messages[0])
        self.assertIn("fixture.md:3: unknown tartci command 'bogus'", messages[1])

    def test_parentheses_inside_quoted_substitutions_are_not_shell_syntax(self) -> None:
        findings, _ = self.run_check("tartci flat \"$(printf '(')\"")
        self.assertEqual([], findings)

    def test_malformed_shell_fails_closed(self) -> None:
        findings, _ = self.run_check(
            "tartci flat --json 'unterminated", "tartci flat `unterminated",
            "tartci setup ||", "tartci setup >", "tartci setup )")
        self.assertEqual(5, len(findings), findings)
        self.assertTrue(all("malformed shell" in f for f in findings), findings)

    def test_malformed_shell_operators_are_findings(self) -> None:
        findings, _ = self.run_check("tartci setup &&", "tartci setup ||", "tartci setup >")
        self.assertEqual(3, len(findings), findings)
        self.assertTrue(all("malformed shell" in f for f in findings), findings)

    def assert_unverified_not_accepted(self, command: str, reason: str) -> None:
        findings, unverified = self.run_check(command)
        self.assertEqual([], findings, command)
        self.assertEqual(1, len(unverified), (command, unverified))
        self.assertIn(reason, unverified[0])

    def test_nested_subcommands_are_reported_not_accepted(self) -> None:
        self.assert_unverified_not_accepted("tartci nested a --bogus", "its parser has subcommands")
        self.assert_unverified_not_accepted("tartci nested bogus", "its parser has subcommands")

    def test_pass_through_parsers_are_reported(self) -> None:
        self.assert_unverified_not_accepted("tartci known --anything", "passes unknown arguments through")

    def test_positional_choices_are_reported(self) -> None:
        self.assert_unverified_not_accepted("tartci chosen BOGUS", "takes positional choices")

    def test_computed_option_names_are_reported(self) -> None:
        self.assert_unverified_not_accepted("tartci computed --x", "computed name")

    def test_inherited_parsers_are_reported(self) -> None:
        self.assert_unverified_not_accepted("tartci parents --x", "inherits or redefines")

    def test_unparsable_and_optionless_scripts_are_reported(self) -> None:
        self.assert_unverified_not_accepted("tartci broken --x", "does not parse")
        self.assert_unverified_not_accepted("tartci bare --x", "no argparse options were found")

    def test_unresolved_argument_ownership_is_reported(self) -> None:
        self.assert_unverified_not_accepted(
            "tartci ownership --other-only", "option ownership cannot be resolved")

    def test_multiple_argument_parsers_are_not_merged(self) -> None:
        self.assert_unverified_not_accepted(
            "tartci multiple --helper-only", "multiple ArgumentParser objects")

    def test_missing_scripts_and_shell_dispatch_are_reported(self) -> None:
        self.assert_unverified_not_accepted("tartci gone --x", "is missing")
        self.assert_unverified_not_accepted("tartci shellfn sub --x", "shell code")

    def test_short_clusters_are_reported(self) -> None:
        self.assert_unverified_not_accepted("tartci flat -qabc", "short option cluster")

    def test_a_tartci_behind_an_unrecognised_prefix_is_reported(self) -> None:
        findings, unverified = self.run_check("ssh m1 ./tartci flat --nope", "sudo -u runner tartci flat --nope")
        self.assertEqual([], findings)
        self.assertEqual(2, len(unverified), unverified)
        self.assertIn("unrecognised prefix ('ssh m1')", unverified[0])

    def test_path_findings_report_their_own_line(self) -> None:
        root = self.fixture("one\n`docs/missing.md`\nthree `docs/missing.md`\n")
        lines = [f.line for f in check.scan(root)[0]]
        self.assertEqual([2, 3], lines)

    def test_a_bare_known_command_has_nothing_to_leave_unverified(self) -> None:
        findings, unverified = self.run_check("tartci shellfn", "tartci nested", "tartci setup")
        self.assertEqual([], findings + unverified)

    def test_a_script_reference_that_leaves_the_checkout_is_a_finding(self) -> None:
        findings, unverified = self.run_check("tartci escape --outside-only")
        self.assertEqual(1, len(findings), findings)
        self.assertIn("leaves the checkout", findings[0])
        self.assertEqual([], unverified)

    def test_a_symlinked_script_that_leaves_the_checkout_is_not_read(self) -> None:
        findings, unverified = self.run_check("tartci link --outside-only", "tartci link --json")
        self.assertEqual(2, len(findings), findings)
        self.assertTrue(all("leaves the checkout" in f for f in findings), findings)

    def test_documented_paths_cannot_reach_outside_the_checkout(self) -> None:
        root = self.fixture(
            "See `scripts/../../outside.txt` and `scripts/link.py` and `docs/missing.md`.\n")
        messages = [str(f) for f in check.scan(root)[0]]
        self.assertEqual(3, len(messages), messages)
        self.assertIn("path leaves the checkout: scripts/../../outside.txt", messages[0])
        self.assertIn("path leaves the checkout: scripts/link.py", messages[1])
        self.assertIn("path does not exist: docs/missing.md", messages[2])

    def test_every_wildcard_match_must_stay_inside_the_checkout(self) -> None:
        root = self.fixture("See `scripts/*.py`.\n")
        os.symlink(root.parent / "outside.py", root / "scripts" / "outside.py")
        messages = [str(f) for f in check.scan(root)[0]]
        self.assertEqual(1, len(messages), messages)
        self.assertIn("path leaves the checkout: scripts/*.py", messages[0])

    def test_unexpected_fleet_runtime_paths_are_not_exempt(self) -> None:
        root = self.fixture("See `fleet/attacker/secret/events.jsonl`.\n")
        messages = [str(f) for f in check.scan(root)[0]]
        self.assertEqual(1, len(messages), messages)
        self.assertIn("path does not exist: fleet/attacker/secret/events.jsonl", messages[0])

    def test_a_traversing_path_is_refused_even_when_nothing_exists_there(self) -> None:
        root = self.fixture("See `docs/../../../nothing-here.md`.\n")
        messages = [str(f) for f in check.scan(root)[0]]
        self.assertEqual(1, len(messages), messages)
        self.assertIn("path leaves the checkout", messages[0])

    def test_a_symlinked_prose_file_outside_the_checkout_is_not_read(self) -> None:
        root = self.fixture("")
        os.symlink(root.parent / "outside.txt", root / "docs" / "linked.md")
        messages = [str(f) for f in check.scan(root)[0]]
        self.assertEqual(1, len(messages), messages)
        self.assertIn("resolves outside the checkout", messages[0])

    def test_existing_in_checkout_paths_pass(self) -> None:
        root = self.fixture("See `scripts/flat.py` and `scripts/f*.py`.\n")
        self.assertEqual([], check.scan(root)[0])

    def test_scanner_uses_python_39_compatible_ast_checks(self) -> None:
        source = Path(check.__file__).read_text()
        self.assertNotIn("ast.Attribute |", source)
        self.assertNotIn("ast.Name |", source)

    def test_main_prints_unverified_only_on_request(self) -> None:
        root = self.fixture("```sh\ntartci nested a\n```\n")
        import contextlib
        import io
        quiet = io.StringIO()
        with contextlib.redirect_stdout(quiet):
            self.assertEqual(0, check.main([str(root)]))
        self.assertIn("1 unverified", quiet.getvalue())
        self.assertNotIn("not checked", quiet.getvalue())
        loud = io.StringIO()
        with contextlib.redirect_stdout(loud):
            check.main([str(root), "--list-unverified"])
        self.assertIn("arguments after `tartci nested` are not checked", loud.getvalue())


if __name__ == "__main__":
    unittest.main()
