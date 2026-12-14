#!/usr/bin/env python3
"""Emit the parser surface for a tartci command without running it."""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path


def _parser_surface(path: Path) -> tuple[list[str], list[str]]:
    try:
        tree = ast.parse(path.read_text(errors="replace"))
    except (OSError, SyntaxError):
        return [], []
    options: set[str] = set()
    commands: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else ""
        if name == "add_argument":
            options.update(arg.value for arg in node.args
                          if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                          and arg.value.startswith("-"))
        elif name == "add_parser" and node.args:
            value = node.args[0]
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                commands.add(value.value)
    return sorted(options), sorted(commands)


def _arms(source: str) -> dict[str, str]:
    match = re.search(r'case "?\$\{1:-help\}"? in(?P<body>.*?)\nesac', source, re.S)
    if not match:
        return {}
    result: dict[str, str] = {}
    for arm in re.finditer(r"^\s{2}(-{0,2}[A-Za-z][A-Za-z0-9-]*(?:\|-{0,2}[A-Za-z][A-Za-z0-9-]*)*)\)\s(?P<body>[^\n]*)", match.group("body"), re.M):
        for name in arm.group(1).split("|"):
            result[name] = arm.group("body")
    return result


def _scripts(body: str) -> list[str]:
    paths = re.findall(r'\$HERE/(scripts/[A-Za-z0-9_./-]+\.py)', body)
    return sorted(set(paths))


def describe(root: Path, argv: list[str]) -> dict[str, object]:
    source = (root / "tartci").read_text(errors="replace")
    arms = _arms(source)
    command = next((item for item in argv if not item.startswith("-")), "help")
    body = arms.get(command, "")
    scripts = _scripts(body)
    if not scripts:
        function = re.search(rf"cmd_{re.escape(command)}\(\) \{{(?P<body>.*?)^\}}", source, re.S | re.M)
        if function:
            scripts = _scripts(function.group("body"))
    # A command that routes subcommands to several scripts has no single
    # parser to describe, so it is reported as unverified.
    script = scripts[0] if len(scripts) == 1 else None
    options, commands = _parser_surface(root / script) if script else ([], [])
    return {"command": command, "argv": argv, "options": options,
            "subcommands": commands, "verified": command in arms and script is not None}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("argv", nargs="*")
    args = parser.parse_args()
    print(json.dumps(describe(args.root, args.argv), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
