#!/usr/bin/env python3
"""Check executable TartCI examples and repository paths in agent prose.

The dispatcher is the authority for command names, and a flat argparse script
is the authority for its own option spelling.  Everything the source cannot
settle is reported as unverified instead of being modelled.
"""

from __future__ import annotations

import argparse
import ast
import glob
import re
import shlex
import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple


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


_ARM = r"^\s{2}(-{0,2}[A-Za-z][A-Za-z0-9-]*(?:\|-{0,2}[A-Za-z][A-Za-z0-9-]*)*)\)\s(?P<rest>[^\n]*)"
_FLAG = r"(?<![A-Za-z0-9_])--[a-z][a-z0-9-]*"
_SHORT = r"(?<![A-Za-z0-9_-])-[A-Za-z](?![A-Za-z0-9_-])"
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


_INLINE_TARTCI = re.compile(r"`(tartci(?:\s[^`\n]*)?)`")


def _inline_commands(text: str):
    """`tartci ...` spans outside fenced blocks, such as command tables."""
    in_fence = False
    for number, raw in enumerate(text.splitlines(), 1):
        if re.match(r"^\s*```", raw):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for match in _INLINE_TARTCI.finditer(raw):
            yield number, re.sub(r"<[^<>`]*>", "PLACEHOLDER", match.group(1))


_WRAPPERS = {
    "sudo", "env", "command", "exec", "time", "nohup", "nice", "!",
    "if", "then", "elif", "else", "do", "while", "until",
}
_SEPARATORS = {";", ";;", "&", "&&", "|", "||", "|&", "(", ")", "{", "}"}
_REDIRECT_ONLY = re.compile(r"^\d*(?:<<-|<<<|>>|>&|<&|<>|[<>])$")


def _substitution_bodies(command: str) -> list[str]:
    """Return substitutions, respecting shell quotes and escaped delimiters."""
    bodies: list[str] = []

    def dollar_end(start: int) -> int:
        depth, quote, escaped = 1, None, False
        index = start + 2
        while index < len(command):
            char = command[index]
            if escaped:
                escaped = False
            elif quote == "'":
                if char == "'":
                    quote = None
            elif quote == '"':
                if char == '"':
                    quote = None
                elif char == "\\":
                    escaped = True
            elif char in "'\"":
                quote = char
            elif char == "\\":
                escaped = True
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    return index
            index += 1
        raise ValueError("unterminated command substitution")

    def backtick_end(start: int) -> int:
        escaped = False
        index = start + 1
        while index < len(command):
            char = command[index]
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == "`":
                return index
            index += 1
        raise ValueError("unterminated backtick substitution")

    quote, escaped = None, False
    index = 0
    while index < len(command):
        char = command[index]
        if escaped:
            escaped = False
        elif quote == "'":
            if char == "'":
                quote = None
        elif quote == '"':
            if char == '"':
                quote = None
            elif char == "\\":
                escaped = True
            elif char == "`":
                end = backtick_end(index)
                bodies.append(command[index + 1 : end])
                index = end
            elif char == "$" and index + 1 < len(command) and command[index + 1] == "(":
                end = dollar_end(index)
                bodies.append(command[index + 2 : end])
                index = end
        elif char in "'\"":
            quote = char
        elif char == "\\":
            escaped = True
        elif char == "`":
            end = backtick_end(index)
            bodies.append(command[index + 1 : end])
            index = end
        elif char == "$" and index + 1 < len(command) and command[index + 1] == "(":
            end = dollar_end(index)
            bodies.append(command[index + 2 : end])
            index = end
        index += 1
    if quote == "'" or quote == '"' or escaped:
        # shlex supplies the precise diagnostic for ordinary unterminated
        # quotes; this guard only prevents a substitution scan from silently
        # accepting one while looking for nested commands.
        raise ValueError("unterminated quoted substitution")
    return bodies


def _tartci_invocations(command: str, skipped: list[str] | None = None) -> tuple[list[list[str]], str | None]:
    """Return the argument list of every `tartci` invocation on a command line.

    Shell operators (`&&`, `||`, `;`, `|`, `&`, subshell parentheses) split the
    line into segments and each one is examined, so a valid first invocation
    cannot hide a later invalid one.  Malformed shell input is reported as an
    error string instead of being skipped.
    """
    if "tartci" not in command:
        return [], None
    # Command substitutions (`...` and $(...)) may sit inside quotes; validate
    # each body as its own command line, innermost first.
    nested: list[list[str]] = []
    try:
        bodies = _substitution_bodies(command)
    except ValueError as exc:
        return [], f"malformed shell command ({exc}); cannot validate tartci invocation"
    for body in bodies:
        found, problem = _tartci_invocations(body, skipped)
        if problem:
            return [], problem
        nested.extend(found)
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = "#"
    try:
        tokens = list(lexer)
    except ValueError as exc:
        return [], f"malformed shell command ({exc}); cannot validate tartci invocation"
    groups: list[str] = []
    pending_redirect = False
    placeholder_tokens = {
        index
        for index in range(len(tokens) - 2)
        if tokens[index] == "<" and tokens[index + 2] == ">"
        and tokens[index + 1] not in _SEPARATORS
    }
    has_invocation_token = any(Path(token).name == "tartci" for token in tokens)
    for index, token in enumerate(tokens):
        if token in {"(", "{"}:
            groups.append(token)
        elif token in {")", "}"}:
            if not groups or (token == ")" and groups[-1] != "(") or (token == "}" and groups[-1] != "{"):
                return [], "malformed shell command (unmatched grouping); cannot validate tartci invocation"
            groups.pop()
        if pending_redirect:
            if token in _SEPARATORS or set(token) <= set("<>&"):
                return [], "malformed shell command (incomplete redirection); cannot validate tartci invocation"
            pending_redirect = False
        if index in placeholder_tokens or index - 2 in placeholder_tokens:
            continue
        if _REDIRECT_ONLY.fullmatch(token):
            pending_redirect = True
        if has_invocation_token and token in {"&&", "||", "|", "|&", "&"} and (
            index + 1 == len(tokens) or tokens[index + 1] in _SEPARATORS
        ):
            return [], "malformed shell command (dangling operator); cannot validate tartci invocation"
    if pending_redirect or groups:
        return [], "malformed shell command (incomplete shell syntax); cannot validate tartci invocation"
    segments: list[list[str]] = [[]]
    skip_next = False
    for token in tokens:
        if token in _SEPARATORS or set(token) <= set(";&|()"):
            segments.append([])
            skip_next = False
        elif set(token) <= set("<>&") and ("<" in token or ">" in token):
            skip_next = True  # a redirection: its target is not an argument
            if segments[-1] and segments[-1][-1].isdigit():
                segments[-1].pop()  # the IO number of `2>&1`
        elif skip_next:
            skip_next = False
        else:
            segments[-1].append(token)
    invocations: list[list[str]] = list(nested)
    for segment in segments:
        for index, token in enumerate(segment):
            if Path(token).name == "tartci":
                prefix = segment[:index]
                if all(item in _WRAPPERS or "=" in item for item in prefix):
                    invocations.append(segment[index + 1 :])
                elif skipped is not None:
                    skipped.append(" ".join(prefix))
                break
    unique: list[list[str]] = []
    for args in invocations:
        if args not in unique:
            unique.append(args)
    return unique, None



# ---------------------------------------------------------------------------
# What is verified, and what is not.
#
# The dispatcher is bash and most commands hand off to a shell function that
# dispatches again, so the full grammar of `tartci <command> ...` is not
# recoverable from source.  The check therefore makes a small promise:
#
#   * option spelling is exact: argparse accepts unambiguous prefixes such as
#     `--js` for `--json`, and the runbook is held to the full spelling;
#   * the command name (first argument) is a real dispatcher arm;
#   * for a command whose arm is exactly `shift; <launcher> "$HERE/scripts/X.py"
#     "$@"` and whose X.py is a single flat argparse parser, every long and
#     short option is registered by that parser;
#   * everything else (nested or dynamic subcommands, shell functions, several
#     scripts, a missing or unparsable script, positional choices, option
#     clusters) is reported as *unverified*, never accepted silently.
#
# A modelled grammar is a claim the checker can get wrong; an unverified line
# is a plain statement that nobody looked.  A `--describe` oracle in the CLI
# would replace this narrowing.
# ---------------------------------------------------------------------------

_SIMPLE_ARM = re.compile(
    r'^shift;\s*tartci_[a-z0-9_]+\s+"\$HERE/(?P<ref>scripts/[A-Za-z0-9_./-]+\.py)"\s+"\$@"\s*;;?\s*$'
)
_GLOBAL_OPTIONS = frozenset({"-h", "--help", "-V", "--version"})
_NEGATIVE_NUMBER = re.compile(r"-\d+(?:\.\d+)?")
_NO_VALUE_ACTIONS = {"store_true", "store_false", "store_const", "append_const", "count", "help", "version"}


@dataclass(frozen=True)
class Unverified:
    path: Path
    line: int
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: unverified: {self.message}"


class _Parser(NamedTuple):
    flags: frozenset[str]
    reason: str | None  # why this parser's surface cannot be listed, or None


def _contained(root: Path, path: Path) -> bool:
    """Whether `path` resolves to a location inside `root`."""
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _parse_flat_argparse(source: str) -> _Parser:
    """Options of a script whose parser is one flat `ArgumentParser`.

    Anything that makes the option list or the accepted words open-ended
    (subparsers, pass-through of unknown arguments, parent parsers, positional
    choices, non-literal option names, a syntax error) is returned as a reason,
    so the caller reports the command instead of validating against a guess.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return _Parser(frozenset(), "its parser script does not parse")
    parser_names: set[str] = set()
    for node in ast.walk(tree):
        value = node.value if isinstance(node, (ast.Assign, ast.AnnAssign)) else None
        if not isinstance(value, ast.Call):
            continue
        func = value.func
        constructor = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
        if constructor != "ArgumentParser":
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        parser_names.update(target.id for target in targets if isinstance(target, ast.Name))
    if len(parser_names) > 1:
        return _Parser(frozenset(), "its parser has multiple ArgumentParser objects")
    flags: set[str] = set()
    added = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
        if name in {"add_subparsers", "add_parser"}:
            return _Parser(frozenset(), "its parser has subcommands")
        if name in {"parse_known_args", "parse_intermixed_args", "parse_known_intermixed_args"}:
            return _Parser(frozenset(), "its parser passes unknown arguments through")
        if name == "ArgumentParser" and any(kw.arg in {"parents", "prefix_chars", "fromfile_prefix_chars"}
                                            for kw in node.keywords):
            return _Parser(frozenset(), "its parser inherits or redefines option syntax")
        if name != "add_argument":
            continue
        added = True
        if not isinstance(func, ast.Attribute) or not isinstance(func.value, ast.Name) or func.value.id not in parser_names:
            return _Parser(frozenset(), "its parser option ownership cannot be resolved")
        if not node.args or not all(isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                                    for arg in node.args):
            return _Parser(frozenset(), "its parser registers arguments by a computed name")
        if any(kw.arg is None for kw in node.keywords):
            return _Parser(frozenset(), "its parser registers arguments with computed keywords")
        names = [arg.value for arg in node.args]
        if not names[0].startswith("-"):
            if any(kw.arg == "choices" for kw in node.keywords):
                return _Parser(frozenset(), "its parser takes positional choices")
            continue
        flags.update(names)
    if not added:
        return _Parser(frozenset(), "no argparse options were found in its script")
    return _Parser(frozenset(flags), None)


def _simple_script(root: Path, arm: str) -> tuple[str | None, str | None]:
    """The script a command hands off to, or a reason it cannot be named."""
    match = _SIMPLE_ARM.match(arm.strip())
    if not match:
        return None, "it dispatches through shell code, not directly to one script"
    ref = match.group("ref")
    path = root / ref
    if ".." in Path(ref).parts or not _contained(root, path):
        return None, f"its script reference {ref!r} leaves the checkout"
    if not path.is_file():
        return None, f"its script {ref!r} is missing"
    return ref, None


def _check_flat(args: list[str], parser: _Parser) -> tuple[list[str], list[str]]:
    """(errors, unverified reasons) for the options of one flat-parser call."""
    errors: list[str] = []
    unverified: list[str] = []
    known = set(parser.flags) | {"-h", "--help"}
    for token in args:
        if token == "--":
            break
        if not token.startswith("-") or token == "-" or _NEGATIVE_NUMBER.fullmatch(token):
            continue
        if token.startswith("--"):
            name = token.split("=", 1)[0]
            if name not in known:
                errors.append(f"unknown tartci option {name!r}")
            continue
        if token in known:
            continue
        if len(token) > 2 and f"-{token[1]}" in known:
            unverified.append(f"short option cluster or attached value {token!r}")
            continue
        errors.append(f"unknown tartci option {token[:2]!r}")
    return errors, unverified


def _check_command(args: list[str], arms: dict[str, str], root: Path,
                   cache: dict[str, _Parser]) -> tuple[list[str], list[str]]:
    """Validate one `tartci` invocation: (errors, unverified reasons)."""
    if not args:
        return [], []
    top = args[0]
    if top.startswith("-"):
        if top in _GLOBAL_OPTIONS:
            return [], []
        return [f"unknown tartci option {top!r}"], []
    if top not in arms:
        return [f"unknown tartci command {top!r}"], []
    rest = args[1:]
    if not rest:
        return [], []
    ref, reason = _simple_script(root, arms[top])
    oracle = (_oracle_parser(root, args)
              if reason and "leaves the checkout" not in reason else None)
    if oracle is not None:
        errors, unverified = _check_flat(rest, _Parser(oracle, None))
        return [f"{error} for 'tartci {top}'" for error in errors], [
            f"`tartci {top}`: {item}" for item in unverified]
    if ref is None:
        if reason and "leaves the checkout" in reason:
            return [f"tartci {top}: {reason}"], []
        return [], [f"arguments after `tartci {top}` are not checked: {reason}"]
    if ref not in cache:
        cache[ref] = _parse_flat_argparse((root / ref).read_text(errors="replace"))
    parser = cache[ref]
    if parser.reason:
        return [], [f"arguments after `tartci {top}` are not checked: {parser.reason}"]
    errors, unverified = _check_flat(rest, parser)
    return [f"{error} for 'tartci {top}'" for error in errors], [
        f"`tartci {top}`: {item}" for item in unverified]


def _oracle_parser(root: Path, args: list[str]) -> frozenset[str] | None:
    """Ask the dispatcher for a parser surface when it provides one."""
    dispatcher = root / "tartci"
    if not dispatcher.is_file() or not (root / "scripts" / "tartci_describe.py").is_file():
        return None
    try:
        result = subprocess.run([str(dispatcher), args[0], "--describe", *args[1:]], cwd=root,
                                capture_output=True, text=True, timeout=5, check=False)
        data = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if result.returncode or data.get("verified") is not True:
        return None
    options = data.get("options")
    if not isinstance(options, list):
        return None
    return frozenset(item for item in options if isinstance(item, str))


def _path_candidates(text: str):
    """Yield (value, offset) for every repository path the text names."""
    pattern = r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(p) for p in PATH_PREFIXES) + r")[A-Za-z0-9_./*{},-]+|(?<![A-Za-z0-9_])(?:AGENTS|README)\.md"
    for match in re.finditer(pattern, text):
        value = match.group(0).rstrip(".,:;`'\")")
        if value.endswith("/") or "<" in value or "$" in value:
            continue
        yield value, match.start()


# Host/runtime paths the runbook describes; absent from a source checkout.
_RUNTIME_PATH_PREFIXES = ("launchd/SSH", "launchd/cron", "scripts/host_vitals.sh", "scripts/gates.sh", "profiles/{")
_ALLOWED_RUNTIME_GLOBS = frozenset({
    "fleet/*/events.jsonl",
    "profiles/{m1,m3,m5}-macos-fleet.toml",
})


def _path_problem(root: Path, value: str) -> str | None:
    if ".." in Path(value.split("*", 1)[0]).parts or ".." in Path(value).parts:
        return f"path leaves the checkout: {value}"
    wildcard = any(char in value for char in "*{}")
    if wildcard:
        matches = glob.glob(str(root / value), recursive=True)
        if any(not _contained(root, Path(match)) for match in matches):
            return f"path leaves the checkout: {value}"
        if matches:
            return None
        if value in _ALLOWED_RUNTIME_GLOBS:
            return None
    elif (root / value).exists():
        return None if _contained(root, root / value) else f"path leaves the checkout: {value}"
    if not wildcard and value.startswith(_RUNTIME_PATH_PREFIXES):
        return None
    if not wildcard and (
        re.fullmatch(r"fleet/[^/]+/events\.jsonl", value)
        or value in {"fleet/hosts.tsv", "fleet/discord-machine-room.webhook"}
    ):
        return None
    if value == "docs/profiles.md" or "example-profile" in value:
        return None
    return f"path does not exist: {value}"


def scan(root: Path) -> tuple[list[Finding], list[Unverified]]:
    """Findings (failures) and unverified invocations for a checkout."""
    tartci = root / "tartci"
    arms = _dispatcher_arms(tartci.read_text())
    findings: list[Finding] = []
    unverified: list[Unverified] = []
    cache: dict[str, _Parser] = {}
    for path in _prose_files(root):
        rel = path.relative_to(root)
        if not _contained(root, path):
            findings.append(Finding(rel, 1, "prose file resolves outside the checkout"))
            continue
        text = path.read_text(errors="replace")
        for line, command in (*_logical_commands(text, 1), *_inline_commands(text)):
            skipped: list[str] = []
            invocations, problem = _tartci_invocations(command, skipped)
            unverified += [Unverified(rel, line, f"`tartci` follows an unrecognised prefix ({prefix!r}), so its arguments are not checked")
                           for prefix in skipped]
            if problem:
                findings.append(Finding(rel, line, problem))
            for args in invocations:
                errors, reasons = _check_command(args, arms, root, cache)
                findings += [Finding(rel, line, error) for error in errors]
                unverified += [Unverified(rel, line, reason) for reason in reasons]
        for value, offset in _path_candidates(text):
            message = _path_problem(root, value)
            if message:
                findings.append(Finding(rel, text[:offset].count("\n") + 1, message))
    return findings, unverified


def validate(root: Path) -> list[Finding]:
    return scan(root)[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", default=".", type=Path)
    parser.add_argument("--list-unverified", action="store_true",
                        help="print every invocation whose arguments were not checked")
    args = parser.parse_args(argv)
    findings, unverified = scan(args.root.resolve())
    for finding in findings:
        print(finding, file=sys.stderr)
    if args.list_unverified:
        for item in unverified:
            print(item)
    print(f"runbook command check: {'FAIL' if findings else 'PASS'} "
          f"({len(findings)} finding(s), {len(unverified)} unverified invocation(s))")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
