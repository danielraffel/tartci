#!/usr/bin/env python3
"""Check executable TartCI examples and repository paths in agent prose.

The dispatcher is the authority for command names and option spelling.  This
check reads its case arms and parser source, so documentation cannot silently
drift when a flag or subcommand is renamed.
"""

from __future__ import annotations

import argparse
import glob
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path


EXECUTABLE_FENCES = {"bash", "console", "sh", "shell", "shellsession", "zsh"}
PATH_PREFIXES = (
    "scripts/", "docs/", "profiles/", "fleet/", "launchd/", "hooks/",
    "providers/", "tests/", "bench/", "manifests/", "metrics/", "native/",
)


@dataclass(frozen=True)
class Finding:
    path: Path
    line: int
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.message}"


def _dispatcher_commands(source: str) -> set[str]:
    match = re.search(r"case \"?\$\{1:-help\}\"? in(?P<body>.*?)\nesac", source, re.S)
    if not match:
        return set()
    commands: set[str] = set()
    for arm in re.finditer(r"^\s{2}([a-z][a-z0-9-]*(?:\|[a-z][a-z0-9-]*)*)\)\s", match.group("body"), re.M):
        commands.update(arm.group(1).split("|"))
    return commands


def _command_specs(source: str) -> tuple[set[str], dict[str, set[str]]]:
    """Return parser option spelling and nested subcommands from tartci source."""
    flags = set(re.findall(r"(?<![A-Za-z0-9_])--[a-z][a-z0-9-]*", source))
    flags.update(re.findall(r"(?<![A-Za-z0-9_])-\-[a-z][a-z0-9-]*", source))
    subcommands: dict[str, set[str]] = {}
    for function in re.finditer(r"^cmd_([a-z0-9-]+)\(\) \{(?P<body>.*?)(?=^}\n|\Z)", source, re.M | re.S):
        name = function.group(1)
        values: set[str] = set()
        body = function.group("body")
        for case in re.finditer(r"^\s*([^\n]+)\)\s", body, re.M):
            for value in case.group(1).split("|"):
                value = value.strip().strip('"')
                if re.fullmatch(r"[a-z][a-z0-9-]*", value):
                    values.add(value)
        subcommands[name] = values
    return flags, subcommands


def _parser_source(root: Path) -> str:
    parts = [(root / "tartci").read_text()]
    for directory in (root / "scripts", root / "providers"):
        for path in directory.rglob("*"):
            if path.is_file() and path.suffix in {".py", ".sh", ".lib.sh"}:
                parts.append(path.read_text(errors="replace"))
    return "\n".join(parts)


def _documented_subcommands(source: str) -> set[str]:
    values: set[str] = set()
    for match in re.finditer(r"\btartci\s+[a-z][a-z0-9-]*\s+(?:<)?([a-z][a-z0-9-]*(?:\|[a-z][a-z0-9-]*)*)", source):
        values.update(match.group(1).split("|"))
    for match in re.finditer(r"[<\[]([a-z][a-z0-9-]*(?:\|[a-z][a-z0-9-]*)+)[>\]]", source):
        values.update(match.group(1).split("|"))
    return values


def _prose_files(root: Path) -> list[Path]:
    return [root / "AGENTS.md", *sorted((root / "docs").rglob("*.md"))]


def _logical_commands(text: str, start_line: int):
    lines = text.splitlines()
    in_fence = False
    language = ""
    buffer: list[str] = []
    buffer_line = start_line
    for number, raw in enumerate(lines, 1):
        fence = re.match(r"^\s*```\s*([^\s]*)", raw)
        if fence:
            if in_fence:
                if language in EXECUTABLE_FENCES and buffer:
                    yield buffer_line, "\n".join(buffer)
                in_fence = False
                buffer = []
            else:
                language = fence.group(1).lower()
                in_fence = True
                buffer_line = number + 1
            continue
        if not in_fence or language not in EXECUTABLE_FENCES:
            continue
        line = raw.rstrip()
        if buffer and buffer[-1].endswith("\\"):
            buffer[-1] = buffer[-1][:-1] + line.lstrip()
        else:
            if buffer:
                yield buffer_line, "\n".join(buffer)
                buffer_line = number
            buffer = [line]
    if in_fence and language in EXECUTABLE_FENCES and buffer:
        yield buffer_line, "\n".join(buffer)


def _tartci_tokens(command: str) -> list[str] | None:
    try:
        tokens = shlex.split(command, comments=True)
    except ValueError:
        return None
    for index, token in enumerate(tokens):
        if Path(token).name == "tartci" or token == "tartci":
            prefix = tokens[:index]
            if prefix and not all(
                item in {"sudo", "env", "command", "exec"} or "=" in item
                for item in prefix
            ):
                return None
            return tokens[index + 1 :]
    return None


def _check_command(args: list[str], commands: set[str], flags: set[str], subcommands: dict[str, set[str]]) -> list[str]:
    if not args:
        return []
    top = args[0]
    if top.startswith("-"):
        return []
    errors: list[str] = []
    if top not in commands:
        return [f"unknown tartci command {top!r}"]
    for token in args[1:]:
        if token.startswith("--"):
            name = token.split("=", 1)[0]
            if name != "--" and name not in flags:
                errors.append(f"unknown tartci flag {name!r}")
    nested = subcommands.get(top, set())
    if nested:
        first = next((token for token in args[1:] if not token.startswith("-")), "")
        if first and re.fullmatch(r"[A-Za-z][A-Za-z0-9_./:-]*", first) and first not in nested and not re.match(r"^[A-Z_][A-Z0-9_/-]*$", first):
            errors.append(f"unknown tartci subcommand {first!r} for {top!r}")
    return errors


def _path_candidates(text: str):
    pattern = r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(p) for p in PATH_PREFIXES) + r")[A-Za-z0-9_./*{}-]+|(?<![A-Za-z0-9_])(?:AGENTS|README)\.md"
    for match in re.finditer(pattern, text):
        value = match.group(0).rstrip(".,:;`'\")")
        if value.endswith("/") or "<" in value or "$" in value:
            continue
        yield value


def validate(root: Path) -> list[Finding]:
    tartci = root / "tartci"
    source = tartci.read_text()
    commands = _dispatcher_commands(source)
    parser_source = _parser_source(root)
    flags, subcommands = _command_specs(parser_source)
    all_subcommands = (set().union(*subcommands.values()) if subcommands else set()) | _documented_subcommands(parser_source)
    subcommands = {name: values | all_subcommands for name, values in subcommands.items()}
    findings: list[Finding] = []
    for path in _prose_files(root):
        text = path.read_text(errors="replace")
        for line, command in _logical_commands(text, 1):
            args = _tartci_tokens(command)
            if args is None:
                continue
            for error in _check_command(args, commands, flags, subcommands):
                findings.append(Finding(path.relative_to(root), line, error))
        for value in _path_candidates(text):
            if any(char in value for char in "*{}"):
                matches = glob.glob(str(root / value))
                if matches or value.endswith("/events.jsonl"):
                    continue
            elif (root / value).exists():
                continue
            # These are host/runtime paths described by the runbook. They are
            # intentionally absent from a source checkout.
            if value.startswith(("launchd/SSH", "launchd/cron", "scripts/host_vitals.sh", "scripts/gates.sh", "profiles/{")):
                continue
            if value.startswith("fleet/") and (value.endswith("/events.jsonl") or value == "fleet/hosts.tsv" or "discord-" in value):
                continue
            if value == "docs/profiles.md" or "example-profile" in value:
                continue
            findings.append(Finding(path.relative_to(root), text[: text.find(value)].count("\n") + 1, f"path does not exist: {value}"))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", default=".", type=Path)
    args = parser.parse_args(argv)
    findings = validate(args.root.resolve())
    for finding in findings:
        print(finding, file=sys.stderr)
    print(f"runbook command check: {'FAIL' if findings else 'PASS'} ({len(findings)} finding(s))")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
