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


_ARM = r"^\s{2}([a-z][a-z0-9-]*(?:\|[a-z][a-z0-9-]*)*)\)\s(?P<rest>[^\n]*)"
_FLAG = r"(?<![A-Za-z0-9_])--[a-z][a-z0-9-]*"
_SCRIPT_REF = r"(?:scripts|providers)/[A-Za-z0-9_./-]+\.(?:py|sh)"


def _dispatcher_arms(source: str) -> dict[str, str]:
    """Map each dispatcher command name to the text of its case arm."""
    match = re.search(r"case \"?\$\{1:-help\}\"? in(?P<body>.*?)\nesac", source, re.S)
    if not match:
        return {}
    arms: dict[str, str] = {}
    for arm in re.finditer(_ARM, match.group("body"), re.M):
        for name in arm.group(1).split("|"):
            arms[name] = arm.group("rest")
    return arms


def _dispatcher_commands(source: str) -> set[str]:
    return set(_dispatcher_arms(source))


def _shell_functions(source: str) -> dict[str, str]:
    return {
        m.group(1): m.group("body")
        for m in re.finditer(r"^([a-z_][a-z0-9_]*)\(\) \{(?P<body>[^\n]*[ ;]\}[ \t]*\n|.*?(?=^}\n|^[a-z_][a-z0-9_]*\(\) \{|\Z))", source, re.M | re.S)
    }


def _read_script(root: Path, ref: str) -> str:
    path = root / ref
    return path.read_text(errors="replace") if path.is_file() else ""


def _forwarded(text: str) -> str:
    """Shell segments that pass the caller's arguments on (`"$@"`)."""
    segments = re.split(r"[;&|\n]+", text)
    return "\n".join(seg for seg in segments if re.search(r"\$\{?[@*]|\[@\]", seg))


def _argparse_subcommands(script: str) -> set[str]:
    """Subcommands an owned Python script registers with argparse."""
    values = set(re.findall(r"add_parser\(\s*[\"']([a-z][a-z0-9-]*)[\"']", script))
    for call in re.finditer(r"add_argument\(\s*[\"'][a-z][a-z0-9_-]*[\"']\s*,(?P<rest>[^)]*)\)", script):
        choices = re.search(r"choices\s*=\s*[\[(](?P<items>[^\])]*)[\])]", call.group("rest"))
        if choices:
            values.update(re.findall(r"[\"']([a-z][a-z0-9-]*)[\"']", choices.group("items")))
    if "add_parser(" in script:
        for line in re.findall(r"^\s*for\b[^\n]* in \(.*$", script, re.M):
            values.update(re.findall(r"[\"']([a-z][a-z0-9-]*)[\"']", line))
    return values


def _command_specs(root: Path, source: str) -> dict[str, tuple[set[str], set[str]]]:
    """Return, per dispatcher command, its own option spellings and subcommands.

    A command owns its dispatcher arm, the shell function it calls (and the
    functions that one calls), and the scripts any of those reference.  Options
    and nested subcommands from other commands are never visible to it.
    """
    functions = _shell_functions(source)
    specs: dict[str, tuple[set[str], set[str]]] = {}
    for name, arm in _dispatcher_arms(source).items():
        texts = [arm]
        seen_functions: set[str] = set()
        seen_scripts: set[str] = set()
        pending = [arm]
        own_function = f"cmd_{name.replace('-', '_')}"
        subcommands: set[str] = set()
        queue = [own_function] + re.findall(r"\b(cmd_[a-z0-9_]+)\b", _forwarded(arm))
        while queue or pending:
            if pending:
                text = pending.pop()
                for ref in re.findall(_SCRIPT_REF, _forwarded(text)):
                    if ref not in seen_scripts:
                        seen_scripts.add(ref)
                        body = _read_script(root, ref)
                        texts.append(body)
                        pending.append(body)
                continue
            fn = queue.pop()
            if fn in seen_functions or fn not in functions:
                continue
            seen_functions.add(fn)
            body = functions[fn]
            texts.append(body)
            pending.append(body)
            queue.extend(re.findall(r"\b([a-z_][a-z0-9_]*)\b", _forwarded(body)))
            if fn == own_function:
                for case in re.finditer(r"^\s*([^\n]+)\)\s", body, re.M):
                    for value in case.group(1).split("|"):
                        value = value.strip().strip('"')
                        if re.fullmatch(r"[a-z][a-z0-9-]*", value):
                            subcommands.add(value)
        flags: set[str] = set()
        for text in texts:
            flags.update(re.findall(_FLAG, text))
        for ref in seen_scripts:
            subcommands.update(_argparse_subcommands(_read_script(root, ref)))
        # Usage text the command itself carries: `tartci <name> <a|b>`.
        usage = r"\btartci\s+" + re.escape(name) + r"\s+<?([a-z][a-z0-9-]*(?:\|[a-z][a-z0-9-]*)*)"
        for text in texts:
            for match in re.finditer(usage, text):
                subcommands.update(match.group(1).split("|"))
        specs[name] = (flags, subcommands)
    return specs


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


def _check_command(args: list[str], specs: dict[str, tuple[set[str], set[str]]]) -> list[str]:
    if not args:
        return []
    top = args[0]
    if top.startswith("-"):
        return []
    if top not in specs:
        return [f"unknown tartci command {top!r}"]
    flags, nested = specs[top]
    errors: list[str] = []
    # Everything after `--` is passed through to another tool, not parsed here.
    own = args[1:args.index("--")] if "--" in args[1:] else args[1:]
    for token in own:
        if token.startswith("--"):
            name = token.split("=", 1)[0]
            if name != "--" and name not in flags:
                errors.append(f"unknown tartci flag {name!r} for {top!r}")
    if nested:
        first = next((token for token in own if not token.startswith("-")), "")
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
    specs = _command_specs(root, source)
    findings: list[Finding] = []
    for path in _prose_files(root):
        text = path.read_text(errors="replace")
        for line, command in _logical_commands(text, 1):
            args = _tartci_tokens(command)
            if args is None:
                continue
            for error in _check_command(args, specs):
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
