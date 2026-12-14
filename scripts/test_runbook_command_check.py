#!/usr/bin/env python3
"""Tests for the documentation command and path drift guard."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import runbook_command_check


DISPATCHER = """#!/bin/sh
cmd_doctor() {
  case \"$1\" in
    fleet) : ;;
  esac
  [ \"$2\" = --doc-only ]
}
cmd_one() { [ \"$1\" = --one-only ]; }
echo --leaky-top-level
cmd_setup() {
  cmd_doctor
}
cmd_up() {
  case \"$1\" in
    warm) : ;;
  esac
  [ \"$2\" = --only-up ]
}
case \"${1:-help}\" in
  doctor) shift; cmd_doctor \"$@\" ;;
  one) shift; cmd_one \"$@\" ;;
  setup) cmd_setup ;;
  up) shift; cmd_up \"$@\" ;;
  *) exit 2 ;;
esac
"""


class RunbookCommandCheckTests(unittest.TestCase):
    def fixture(self, body: str) -> Path:
        root = Path(tempfile.mkdtemp(prefix="runbook-check-"))
        (root / "docs").mkdir()
        (root / "scripts").mkdir()
        (root / "providers").mkdir()
        (root / "tartci").write_text(DISPATCHER)
        (root / "scripts" / "real.py").write_text("parser.add_argument('--json')\n")
        (root / "docs" / "fixture.md").write_text(body)
        (root / "AGENTS.md").write_text("")
        return root

    def test_current_tree_is_clean(self) -> None:
        root = Path(__file__).resolve().parents[1]
        self.assertEqual([], runbook_command_check.validate(root))

    def test_broken_flag_and_path_are_negative_controls(self) -> None:
        root = self.fixture(
            """```sh
tartci doctor --json
tartci doctor --renamed-flag
```

`scripts/does-not-exist.py`
"""
        )
        findings = runbook_command_check.validate(root)
        messages = "\n".join(str(finding) for finding in findings)
        self.assertIn("unknown tartci flag '--renamed-flag'", messages)
        self.assertIn("path does not exist: scripts/does-not-exist.py", messages)

    def test_positional_choices_define_subcommands(self) -> None:
        root = self.fixture("```sh\ntartci pos good\ntartci pos bogus\n```\n")
        (root / "tartci").write_text(
            DISPATCHER.replace("  *) exit 2", "  pos) shift; python3 \"$HERE/scripts/pos.py\" \"$@\" ;;\n  *) exit 2")
        )
        (root / "scripts" / "pos.py").write_text("p.add_argument('action', choices=['good', 'other'])\n")
        messages = [str(f) for f in runbook_command_check.validate(root)]
        self.assertEqual(1, len(messages), messages)
        self.assertIn("unknown tartci subcommand 'bogus' for 'pos'", messages[0])

    def test_uppercase_positional_choices_are_validated(self) -> None:
        root = self.pos_fixture(
            "```sh\ntartci pos BOGUS\n```\n",
            "p.add_argument('action', choices=['good'])\n",
        )
        messages = self.messages(root)
        self.assertEqual(["unknown tartci subcommand 'BOGUS' for 'pos'"], messages)

    def test_shell_branch_parser_options_stay_on_their_branch(self) -> None:
        root = self.fixture(
            "```sh\n"
            "tartci branch a --a-only\n"
            "tartci branch a --b-only\n"
            "tartci branch b --b-only\n"
            "tartci branch b --a-only\n"
            "```\n"
        )
        (root / "tartci").write_text(
            """#!/bin/sh
cmd_branch() {
  local branch="${1:-}"; shift || true
  case "$branch" in
    a) python3 "$HERE/scripts/a.py" "$@" ;;
    b) python3 "$HERE/scripts/b.py" "$@" ;;
  esac
}
case "${1:-help}" in
  branch) shift; cmd_branch "$@" ;;
  *) exit 2 ;;
esac
"""
        )
        (root / "scripts" / "a.py").write_text(
            "import argparse\np = argparse.ArgumentParser()\np.add_argument('--a-only')\n"
        )
        (root / "scripts" / "b.py").write_text(
            "import argparse\np = argparse.ArgumentParser()\np.add_argument('--b-only')\n"
        )
        self.assertEqual(
            ["unknown tartci flag '--b-only' for 'branch'",
             "unknown tartci flag '--a-only' for 'branch'"],
            self.messages(root),
        )

    def test_delegated_shell_case_arms_define_subcommands(self) -> None:
        root = self.fixture("```sh\ntartci branch a\ntartci branch bogus\n```\n")
        (root / "tartci").write_text(
            """#!/bin/sh
dispatch_branch() {
  case "$1" in
    a) : ;;
    b) : ;;
  esac
}
cmd_branch() { dispatch_branch "$@"; }
case "${1:-help}" in
  branch) shift; cmd_branch "$@" ;;
  *) exit 2 ;;
esac
"""
        )
        messages = self.messages(root)
        self.assertEqual(["unknown tartci subcommand 'bogus' for 'branch'"], messages)

    def test_flags_and_subcommands_are_scoped_to_their_command(self) -> None:
        root = self.fixture(
            """```sh
tartci up --only-up
tartci up warm
tartci doctor --only-up
tartci doctor warm
tartci one --one-only
tartci one --only-up
tartci one --one-only -- --passthrough
tartci setup --doc-only
tartci one --leaky-top-level
tartci one warm
```
"""
        )
        messages = [str(f) for f in runbook_command_check.validate(root)]
        self.assertEqual(5, len(messages), messages)
        self.assertIn("unknown tartci flag '--only-up' for 'doctor'", messages[0])
        self.assertIn("unknown tartci subcommand 'warm' for 'doctor'", messages[1])
        self.assertIn("unknown tartci flag '--only-up' for 'one'", messages[2])
        self.assertIn("unknown tartci flag '--doc-only' for 'setup'", messages[3])
        self.assertIn("unknown tartci flag '--leaky-top-level' for 'one'", messages[4])

    def test_every_invocation_on_a_line_is_checked(self) -> None:
        root = self.fixture(
            """```sh
tartci doctor && tartci bogus
tartci doctor; tartci up --nope
tartci doctor | tee out.txt || tartci doctor --nope2
(tartci doctor) && sudo tartci bogus2
tartci doctor > out.txt 2>&1
tartci up 2>/dev/null
echo `tartci bogus3`
echo "$(tartci bogus4)"
echo "$(tartci bogus5 "$(tartci doctor)")"
```
"""
        )
        messages = [str(f) for f in runbook_command_check.validate(root)]
        self.assertEqual(7, len(messages), messages)
        self.assertIn("unknown tartci command 'bogus'", messages[0])
        self.assertIn("unknown tartci flag '--nope' for 'up'", messages[1])
        self.assertIn("unknown tartci flag '--nope2' for 'doctor'", messages[2])
        self.assertIn("unknown tartci command 'bogus2'", messages[3])
        self.assertIn("'bogus3'", messages[4])
        self.assertIn("'bogus4'", messages[5])
        self.assertIn("'bogus5'", messages[6])

    def test_malformed_shell_fails_closed(self) -> None:
        root = self.fixture("```sh\ntartci doctor --json 'unterminated\n```\n".replace("\\n", "\n"))
        messages = [str(f) for f in runbook_command_check.validate(root)]
        self.assertEqual(1, len(messages), messages)
        self.assertIn("malformed shell command", messages[0])
        for body in ("tartci doctor $(printf x", "tartci doctor `printf x"):
            root = self.fixture(f"```sh\n{body}\n```\n")
            messages = [str(f) for f in runbook_command_check.validate(root)]
            self.assertEqual(1, len(messages), messages)
            self.assertIn("malformed shell command", messages[0])

    def test_option_choices_do_not_whitelist_subcommands(self) -> None:
        root = self.fixture("```sh\ntartci pos good\ntartci pos evil\ntartci pos evil2\n```\n".replace("\\n", "\n"))
        (root / "tartci").write_text(
            DISPATCHER.replace("  *) exit 2", "  pos) shift; python3 \"$HERE/scripts/pos.py\" \"$@\" ;;\n  *) exit 2")
        )
        (root / "scripts" / "pos.py").write_text(
            "p.add_argument('action', help=f('x'), choices=['good'])\n"
            "p.add_argument('--mode', choices=['evil'])\n"
            "p.add_argument('x', '--opt', choices=['evil2'])\n"
        )
        messages = [str(f) for f in runbook_command_check.validate(root)]
        self.assertEqual(2, len(messages), messages)
        self.assertIn("'evil' for 'pos'", messages[0])
        self.assertIn("'evil2' for 'pos'", messages[1])

    def test_unknown_top_level_option_is_rejected(self) -> None:
        root = self.fixture("```sh\ntartci --bogus\ntartci --help\ntartci -V\ntartci --version\n```\n".replace("\\n", "\n"))
        messages = [str(f) for f in runbook_command_check.validate(root)]
        self.assertEqual(1, len(messages), messages)
        self.assertIn("unknown tartci option '--bogus'", messages[0])

    def test_global_options_match_the_real_dispatcher(self) -> None:
        source = (Path(__file__).resolve().parent.parent / "tartci").read_text()
        for option in runbook_command_check._GLOBAL_OPTIONS:
            self.assertRegex(source, r"(?m)^\s+[A-Za-z|-]*" + option + r"[|)]", option)

    def test_option_aliased_dispatcher_arms_are_known_commands(self) -> None:
        root = self.fixture("```sh\ntartci version\ntartci help\ntartci bogus\n```\n".replace("\\n", "\n"))
        (root / "tartci").write_text(
            DISPATCHER.replace("  *) exit 2", "  version|--version|-V) shift; echo v ;;\n  help|-h|--help) usage ;;\n  *) exit 2")
        )
        messages = [str(f) for f in runbook_command_check.validate(root)]
        self.assertEqual(1, len(messages), messages)
        self.assertIn("unknown tartci command 'bogus'", messages[0])

    def pos_fixture(self, body: str, script: str) -> Path:
        root = self.fixture(body)
        (root / "tartci").write_text(
            DISPATCHER.replace("  *) exit 2", "  pos) shift; python3 \"$HERE/scripts/pos.py\" \"$@\" ;;\n  *) exit 2")
        )
        (root / "scripts" / "pos.py").write_text(script)
        return root

    def messages(self, root: Path) -> list[str]:
        return [str(f).split(": ", 1)[1] for f in runbook_command_check.validate(root)]

    def test_an_option_value_equal_to_a_subcommand_does_not_choose_it(self) -> None:
        script = (
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('--parent-opt')\n"
            "p.add_argument('--verbose', action='store_true')\n"
            "sub = p.add_subparsers()\n"
            "g = sub.add_parser('good')\n"
            "g.add_argument('--child-only')\n"
        )
        root = self.pos_fixture(
            "```sh\n"
            "tartci pos --parent-opt good --child-only\n"  # `good` is --parent-opt's value
            "tartci pos --parent-opt=good --child-only\n"  # joined value: `--child-only` has no subcommand
            "tartci pos good --child-only\n"  # control: the subcommand is named
            "tartci pos --verbose good --child-only\n"  # control: a boolean option takes no value
            "tartci pos --parent-opt x good --child-only\n"  # control: value consumed, then named
            "```\n", script)
        self.assertEqual(
            ["unknown tartci flag '--child-only' for 'pos'"] * 2, self.messages(root))

    def test_a_flag_with_no_identifiable_parser_is_not_a_parent_option(self) -> None:
        script = (
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('--parent-opt')\n"
            "sub = p.add_subparsers()\n"
            "def add_common(parser):\n"
            "    parser.add_argument('--common-only')\n"
            "o = sub.add_parser('a')\n"
            "o.add_argument('--a-only')\n"
            "o = sub.add_parser('b')\n"
            "o.add_argument('--b-only')\n"
        )
        root = self.pos_fixture(
            "```sh\n"
            "tartci pos --common-only\n"
            "tartci pos --a-only\n"
            "tartci pos a --a-only\n"  # control: the owner names it
            "tartci pos b --b-only\n"  # control: reused variable keeps its own owner
            "tartci pos b --a-only\n"  # sibling
            "tartci pos a --b-only\n"  # sibling
            "tartci pos a --common-only\n"  # an unidentified parser's flag is valid after a subcommand
            "tartci pos --parent-opt\n"  # control: the root parser's flag
            "```\n", script)
        self.assertEqual(
            ["unknown tartci flag '--common-only' for 'pos'",
             "unknown tartci flag '--a-only' for 'pos'",
             "unknown tartci flag '--a-only' for 'pos'",
             "unknown tartci flag '--b-only' for 'pos'"], self.messages(root))

    def test_a_single_parser_script_with_a_helper_keeps_its_flags_on_the_command(self) -> None:
        script = (
            "p = argparse.ArgumentParser()\n"
            "def add_common(parser):\n"
            "    parser.add_argument('--common')\n"
        )
        root = self.pos_fixture("```sh\ntartci pos --common\n```\n", script)
        self.assertEqual([], self.messages(root))

    def test_subcommands_created_at_run_time_fail_closed(self) -> None:
        body = "```sh\ntartci pos anything\ntartci pos --flag\n```\n"
        for script in (
            "for name in names():\n    sub.add_parser(name)\n",
            "sub.add_parser(make_name())\n",
            "for name in ('a', other()):\n    sub.add_parser(name)\n",
            "p.add_argument('action', choices=ACTIONS)\n",
            "p.add_argument('action', choices=list_actions())\n",
        ):
            with self.subTest(script=script):
                root = self.pos_fixture(body, "p = argparse.ArgumentParser()\np.add_argument('--flag')\n"
                                        "sub = p.add_subparsers()\n" + script)
                messages = self.messages(root)
                self.assertEqual(1, len(messages), messages)
                self.assertIn("cannot validate subcommand 'anything' for 'pos'", messages[0])

    def test_static_subcommands_and_a_reused_loop_name_still_validate(self) -> None:
        # Control: literal loops (including a name reused by an unrelated loop
        # and a tuple-unpacked one) are static, so a bogus positional is the
        # ordinary unknown-subcommand finding.
        script = (
            "p = argparse.ArgumentParser()\n"
            "sub = p.add_subparsers()\n"
            "for name in names():\n    print(name)\n"
            "for name, func in (('x', 1), ('y', 2)):\n    sub.add_parser(name)\n"
        )
        root = self.pos_fixture("```sh\ntartci pos x\ntartci pos bogus\n```\n", script)
        self.assertEqual(["unknown tartci subcommand 'bogus' for 'pos'"], self.messages(root))

    def test_a_multi_value_option_can_swallow_a_subcommand_name(self) -> None:
        script = (
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('--files', nargs='+')\n"
            "p.add_argument('--maybe', nargs='?')\n"
            "p.add_argument('--rest', nargs=2)\n"
            "sub = p.add_subparsers()\n"
            "g = sub.add_parser('good')\n"
            "g.add_argument('--child-only')\n"
        )
        root = self.pos_fixture(
            "```sh\n"
            "tartci pos --files a good --child-only\n"  # `good` may be a second --files value
            "tartci pos --maybe good --child-only\n"  # `good` may be --maybe's value
            "tartci pos --rest a good --child-only\n"
            "tartci pos good --child-only\n"  # control
            "tartci pos --files a -- good\n"  # control: nothing after -- is parsed
            "```\n", script)
        self.assertEqual(["unknown tartci flag '--child-only' for 'pos'"] * 3, self.messages(root))

    def test_short_options_are_validated(self) -> None:
        script = (
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('-v', '--verbose', action='store_true')\n"
            "p.add_argument('-q', action='store_true')\n"
            "p.add_argument('-n', '--num')\n"
            "sub = p.add_subparsers()\n"
            "g = sub.add_parser('good')\n"
            "g.add_argument('-c', '--child')\n"
        )
        root = self.pos_fixture(
            "```sh\n"
            "tartci pos -x\n"
            "tartci pos -v -q -h\n"  # controls: known, boolean, help
            "tartci pos -vq\n"  # control: a cluster of known booleans
            "tartci pos -vx\n"  # a bad member of a cluster
            "tartci pos -n5\n"  # control: an attached value
            "tartci pos -n 5 good -c\n"  # control: value consumed, child option after the subcommand
            "tartci pos -c good\n"  # a child option before its subcommand
            "tartci pos good -x\n"
            "tartci pos good -v\n"  # a parent option after the subcommand
            "tartci doctor -z\n"  # a shell-dispatched command
            "tartci doctor -h\n"
            "```\n", script)
        self.assertEqual(
            ["unknown tartci flag '-x' for 'pos'",
             "unknown tartci flag '-x' for 'pos'",
             "unknown tartci flag '-c' for 'pos'",
             "unknown tartci flag '-x' for 'pos'",
             "unknown tartci flag '-v' for 'pos'",
             "unknown tartci flag '-z' for 'doctor'"], self.messages(root))

    def test_add_subparsers_without_a_discoverable_parser_fails_closed(self) -> None:
        for script in ("sub = p.add_subparsers()\n",
                       "sub = p.add_subparsers()\nsub.add_parser(make())\n",
                       "def build(s):\n    s.add_parser('hidden')\nsub = p.add_subparsers()\nbuild(sub)\n"):
            with self.subTest(script=script):
                root = self.pos_fixture("```sh\ntartci pos bogus\n```\n",
                                        "p = argparse.ArgumentParser()\n" + script)
                messages = self.messages(root)
                self.assertEqual(1, len(messages), messages)
                self.assertIn("cannot validate subcommand 'bogus'", messages[0])

    def test_add_subparsers_on_an_unresolved_receiver_fails_closed(self) -> None:
        root = self.pos_fixture(
            "```sh\ntartci pos bogus\n```\n",
            "def build(parser):\n"
            "    parser.add_subparsers()\n"
            "p = argparse.ArgumentParser()\n",
        )
        messages = self.messages(root)
        self.assertEqual(1, len(messages), messages)
        self.assertIn("cannot validate subcommand 'bogus'", messages[0])

    def test_unresolved_nested_subparsers_fail_closed_for_child_parsers(self) -> None:
        root = self.pos_fixture(
            "```sh\ntartci pos child arbitrary\n```\n",
            "p = argparse.ArgumentParser()\n"
            "sub = p.add_subparsers()\n"
            "child = sub.add_parser('child')\n"
            "def add_nested(parser):\n"
            "    parser.add_subparsers()\n",
        )
        messages = self.messages(root)
        self.assertEqual(1, len(messages), messages)
        self.assertIn("cannot validate subcommand 'arbitrary'", messages[0])

    def test_non_string_choices_do_not_leave_the_command_unchecked(self) -> None:
        for choices in ("[1]", "['a', 2]", "(None,)"):
            with self.subTest(choices=choices):
                root = self.pos_fixture(
                    "```sh\ntartci pos bogus\n```\n",
                    f"p = argparse.ArgumentParser()\np.add_argument('action', choices={choices})\n")
                self.assertIn("cannot validate subcommand 'bogus'", self.messages(root)[0])
        # Control: all-string choices are a static word list.
        root = self.pos_fixture(
            "```sh\ntartci pos good\ntartci pos bogus\n```\n",
            "p = argparse.ArgumentParser()\np.add_argument('action', choices=['good'])\n")
        self.assertEqual(["unknown tartci subcommand 'bogus' for 'pos'"], self.messages(root))

    def test_unrelated_loops_do_not_register_subcommands(self) -> None:
        script = (
            "p = argparse.ArgumentParser()\n"
            "sub = p.add_subparsers()\n"
            "sub.add_parser('good')\n"
            "for label in ('evil', 'worse'):\n    print(label)\n"
            "for label in ('good-loop',):\n    other.add_parser(label)\n"
        )
        root = self.pos_fixture("```sh\ntartci pos good\ntartci pos evil\ntartci pos good-loop\n```\n", script)
        self.assertEqual(["unknown tartci subcommand 'evil' for 'pos'",
                          "unknown tartci subcommand 'good-loop' for 'pos'"], self.messages(root))

    def test_nested_parsers_keep_their_hierarchy(self) -> None:
        script = (
            "p = argparse.ArgumentParser()\n"
            "sub = p.add_subparsers()\n"
            "grp = sub.add_parser('grp')\n"
            "grp.add_argument('--grp-only')\n"
            "inner = grp.add_subparsers()\n"
            "leaf = inner.add_parser('leaf')\n"
            "leaf.add_argument('--leaf-only')\n"
        )
        root = self.pos_fixture(
            "```sh\n"
            "tartci pos grp leaf --leaf-only\n"  # control
            "tartci pos grp --grp-only leaf\n"  # control
            "tartci pos leaf\n"  # a grandchild named at the root
            "tartci pos grp bogus\n"  # an invalid child positional
            "tartci pos grp --leaf-only\n"  # a grandchild option before its subcommand
            "tartci pos grp leaf --grp-only\n"  # a child option after its subcommand
            "```\n", script)
        self.assertEqual(["unknown tartci subcommand 'leaf' for 'pos'",
                          "unknown tartci subcommand 'bogus' for 'pos'",
                          "unknown tartci flag '--leaf-only' for 'pos'",
                          "unknown tartci flag '--grp-only' for 'pos'"], self.messages(root))

    def test_a_parser_script_that_does_not_parse_fails_closed(self) -> None:
        root = self.pos_fixture("```sh\ntartci pos bogus\n```\n",
                                "p = argparse.ArgumentParser(\np.add_argument('action', choices=['good'])\n")
        self.assertIn("cannot validate subcommand 'bogus'", self.messages(root)[0])

    def test_missing_parser_script_fails_closed(self) -> None:
        root = self.fixture("```sh\ntartci pos bogus\n```\n")
        (root / "tartci").write_text(
            DISPATCHER.replace(
                "  *) exit 2",
                "  pos) shift; python3 \"$HERE/scripts/missing.py\" \"$@\" ;;\n  *) exit 2",
            )
        )
        messages = self.messages(root)
        self.assertEqual(1, len(messages), messages)
        self.assertIn("cannot validate subcommand 'bogus'", messages[0])

    def test_parser_scanner_uses_python_39_compatible_ast_types(self) -> None:
        root = self.pos_fixture("```sh\ntartci pos\n```\n", "p = argparse.ArgumentParser()\n")
        self.assertEqual([], self.messages(root))

    def test_nested_subcommand_flags_belong_to_that_subcommand(self) -> None:
        root = self.fixture(
            "```sh\n"
            "tartci pos --parent-opt\n"
            "tartci pos --child-only\n"
            "tartci pos --child-only good\n"
            "tartci pos good --child-only\n"
            "tartci pos good --parent-opt\n"
            "tartci pos other --child-only\n"
            "tartci pos other --other-opt\n"
            "```\n"
        )
        (root / "tartci").write_text(
            DISPATCHER.replace("  *) exit 2", "  pos) shift; python3 \"$HERE/scripts/pos.py\" \"$@\" ;;\n  *) exit 2")
        )
        (root / "scripts" / "pos.py").write_text(
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('--parent-opt')\n"
            "sub = p.add_subparsers()\n"
            "g = sub.add_parser('good')\n"
            "g.add_argument('--child-only')\n"
            "for name in ('other',):\n"
            "    o = sub.add_parser(name)\n"
            "    o.add_argument('--other-opt')\n"
        )
        messages = [str(f) for f in runbook_command_check.validate(root)]
        self.assertEqual(
            [
                "unknown tartci flag '--child-only' for 'pos'",
                "unknown tartci flag '--child-only' for 'pos'",
                "unknown tartci flag '--parent-opt' for 'pos'",  # a parent option after the subcommand
                "unknown tartci flag '--child-only' for 'pos'",
            ],
            [m.split(": ", 1)[1] for m in messages],
            messages,
        )


if __name__ == "__main__":
    unittest.main()
