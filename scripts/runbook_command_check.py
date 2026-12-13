#!/usr/bin/env python3
"""Check executable TartCI examples and repository paths in agent prose.

The dispatcher is the authority for command names and option spelling.  This
check reads its case arms and parser source, so documentation cannot silently
drift when a flag or subcommand is renamed.
"""

from __future__ import annotations

import argparse
import ast
import glob
import re
import shlex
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


def _string_values(node: ast.AST) -> list[str]:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [
            item.value for item in node.elts
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        ]
    return []


def _enclosing_loops(tree: ast.AST) -> dict[int, list[ast.For]]:
    """Map each node to the `for` loops that enclose it, outermost first."""
    enclosing: dict[int, list[ast.For]] = {}

    def visit(node: ast.AST, loops: list[ast.For]) -> None:
        enclosing[id(node)] = loops
        inner = loops + [node] if isinstance(node, ast.For) else loops
        for child in ast.iter_child_nodes(node):
            visit(child, inner)

    visit(tree, [])
    return enclosing


def _loop_values(loops: list[ast.For], name: str) -> list[str] | None:
    """Strings `name` takes in the nearest enclosing loop binding it, or None when not static."""
    for loop in reversed(loops):
        targets = loop.target.elts if isinstance(loop.target, ast.Tuple) else [loop.target]
        for position, target in enumerate(targets):
            if not (isinstance(target, ast.Name) and target.id == name):
                continue
            if not isinstance(loop.iter, (ast.List, ast.Tuple, ast.Set)):
                return None
            values = []
            for item in loop.iter.elts:
                if isinstance(loop.target, ast.Tuple):
                    item = item.elts[position] if isinstance(item, (ast.Tuple, ast.List)) and position < len(item.elts) else None
                if not (isinstance(item, ast.Constant) and isinstance(item.value, str)):
                    return None
                values.append(item.value)
            return values
    return None


def _argparse_subcommands(script: str) -> set[str]:
    """Subcommands an owned Python script registers with argparse.

    Only `add_parser(name)` and the `choices` of a *positional* `add_argument`
    count.  An option's `choices` constrain that option's value, never the
    command word, so they must not whitelist a positional.
    """
    values: set[str] = set()
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return values
    name_re = re.compile(r"[a-z][a-z0-9-]*")
    enclosing = _enclosing_loops(tree)
    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
            continue
        strings = [
            arg.value for arg in call.args
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
        ]
        if call.func.attr == "add_parser" and strings and name_re.fullmatch(strings[0]):
            values.add(strings[0])
        elif call.func.attr == "add_parser" and call.args and isinstance(call.args[0], ast.Name):
            values.update(v for v in _loop_values(enclosing.get(id(call), []), call.args[0].id) or []
                          if name_re.fullmatch(v))
        elif call.func.attr == "add_argument" and strings and not any(s.startswith("-") for s in strings):
            for keyword in call.keywords:
                if keyword.arg == "choices":
                    values.update(v for v in _string_values(keyword.value) if name_re.fullmatch(v))
    if "add_parser(" in script:
        for line in re.findall(r"^\s*for\b[^\n]* in \(.*$", script, re.M):
            values.update(re.findall(r"[\"']([a-z][a-z0-9-]*)[\"']", line))
    return values


_ROOT = "<root>"
_UNRESOLVED = "<unresolved>"
_ANY_SUBCOMMAND = "*"
_NO_VALUE_ACTIONS = {"store_true", "store_false", "store_const", "append_const", "count", "help", "version"}


def _argparse_calls(script: str):
    """Statements of an argparse script, in source order, as (kind, node) pairs."""
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return None, {}
    loops = _enclosing_loops(tree)
    events = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            events.append((node.lineno, node.col_offset, "assign", node))
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr == "add_argument"):
            events.append((node.lineno, node.col_offset, "arg", node))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            events.append((node.lineno, node.col_offset, "def", node))
            events.append((node.end_lineno or node.lineno, 10**6, "enddef", node))
    events.sort(key=lambda event: event[:3])
    return events, loops


def _argparse_flag_owners(script: str) -> tuple[dict[str, set[str]], set[str], set[str]]:
    """Split an argparse script's `--flags` by the parser that registers them.

    Returns (flags per `add_parser` subcommand, flags registered on the root
    parser, flags whose parser could not be identified).  Each `add_argument`
    is resolved against the parser variable bound at that point in the source,
    so a reused variable, a loop over names and a group all keep their own
    owner.  A flag a subcommand registers is valid only after that subcommand
    is named, never on its parent or on a sibling; a flag whose owner cannot
    be resolved is valid only after some subcommand, never before one.
    """
    owned: dict[str, set[str]] = {}
    parent: set[str] = set()
    unresolved: set[str] = set()
    events, loops = _argparse_calls(script)
    if events is None:
        return owned, parent, unresolved
    binding: dict[str, set[str]] = {}

    def resolve(node: ast.AST) -> set[str]:
        if isinstance(node, ast.Name):
            return set(binding.get(node.id, {_UNRESOLVED}))
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name == "ArgumentParser":
                return {_ROOT}
            if name in ("add_argument_group", "add_mutually_exclusive_group") and isinstance(func, ast.Attribute):
                return resolve(func.value)
            if name == "add_parser" and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    return {arg.value}
                if isinstance(arg, ast.Name):
                    values = _loop_values(loops.get(id(node), []), arg.id)
                    if values:
                        return set(values)
        return {_UNRESOLVED}

    scopes: list[dict[str, set[str]]] = []
    for _line, _col, kind, node in events:
        if kind == "def":
            # A parser handed in as a parameter has no visible owner.
            scopes.append(dict(binding))
            args = node.args
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
                if arg is not None:
                    binding[arg.arg] = {_UNRESOLVED}
            continue
        if kind == "enddef":
            binding = scopes.pop() if scopes else binding
            continue
        if kind == "assign":
            binding[node.targets[0].id] = resolve(node.value)
            continue
        flags = {
            arg.value.split("=", 1)[0] for arg in node.args
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith("--")
        }
        for owner in resolve(node.func.value):
            if owner == _ROOT:
                parent.update(flags)
            elif owner == _UNRESOLVED:
                unresolved.update(flags)
            else:
                owned.setdefault(owner, set()).update(flags)
    if "add_parser(" not in script:
        # No subcommands exist, so every parser in the script is the root.
        parent |= unresolved
        unresolved = set()
    return owned, parent, unresolved


def _argparse_arity(script: str) -> dict[str, set[str]]:
    """Per `--flag`, how many tokens argparse lets it take: none, one, or an open count."""
    arity: dict[str, set[str]] = {}
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return arity
    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                and call.func.attr == "add_argument"):
            continue
        kind = "one"
        for keyword in call.keywords:
            value = keyword.value.value if isinstance(keyword.value, ast.Constant) else _UNRESOLVED
            if keyword.arg == "action":
                kind = "none" if value in _NO_VALUE_ACTIONS else ("one" if value in ("store", "append") else "multi")
            if keyword.arg == "nargs":
                if value == 0:
                    kind = "none"
                elif value != 1:
                    kind = "multi"  # '+', '*', '?', REMAINDER, N > 1 or a non-literal
        for arg in call.args:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith("--"):
                arity.setdefault(arg.value.split("=", 1)[0], set()).add(kind)
    return arity


def _has_dynamic_subcommands(script: str) -> bool:
    """True when a script creates subcommands or positional choices at run time."""
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return "add_parser(" in script or "add_subparsers(" in script
    enclosing = _enclosing_loops(tree)

    def static_name(arg: ast.AST, call: ast.AST) -> bool:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return True
        return isinstance(arg, ast.Name) and _loop_values(enclosing.get(id(call), []), arg.id) is not None

    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
            continue
        if call.func.attr == "add_parser":
            if call.args and static_name(call.args[0], call):
                continue
            return True
        if call.func.attr == "add_argument" and not any(
                isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.startswith("-")
                for a in call.args):
            for keyword in call.keywords:
                if keyword.arg == "choices" and not (
                        isinstance(keyword.value, (ast.List, ast.Tuple, ast.Set))
                        and all(isinstance(i, ast.Constant) for i in keyword.value.elts)):
                    return True
    return False


class _Spec(NamedTuple):
    flags: set[str]
    nested: set[str]
    sub_flags: dict[str, set[str]]
    boolean: set[str]  # options known to take no value
    valued: set[str]   # options known to take exactly one value
    multi: set[str]    # options that may take several values
    dynamic: bool      # subcommands are created at run time and cannot be listed


def _command_specs(root: Path, source: str) -> dict[str, _Spec]:
    """Return, per dispatcher command, its own option spellings and subcommands.

    A command owns its dispatcher arm, the shell function it calls (and the
    functions that one calls), and the scripts any of those reference.  Options
    and nested subcommands from other commands are never visible to it.
    """
    functions = _shell_functions(source)
    specs: dict[str, _Spec] = {}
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
        script_bodies = {_read_script(root, ref) for ref in seen_scripts}
        for text in texts:
            if text not in script_bodies:
                flags.update(re.findall(_FLAG, text))
        sub_flags: dict[str, set[str]] = {}
        arity: dict[str, set[str]] = {}
        dynamic = False
        for ref in seen_scripts:
            script = _read_script(root, ref)
            subcommands.update(_argparse_subcommands(script))
            dynamic = dynamic or _has_dynamic_subcommands(script)
            owned, parent_flags, unresolved = _argparse_flag_owners(script)
            for sub, owned_flags in owned.items():
                sub_flags.setdefault(sub, set()).update(owned_flags)
            if unresolved:
                sub_flags.setdefault(_ANY_SUBCOMMAND, set()).update(unresolved)
            # A flag only a subcommand (or an unidentified parser) registers is not a parent option.
            registered = set().union(*owned.values(), unresolved) if owned or unresolved else set()
            flags.update(set(re.findall(_FLAG, script)) - (registered - parent_flags))
            for flag, kinds in _argparse_arity(script).items():
                arity.setdefault(flag, set()).update(kinds)
        # Usage text the command itself carries: `tartci <name> <a|b>`.
        usage = r"\btartci\s+" + re.escape(name) + r"\s+<?([a-z][a-z0-9-]*(?:\|[a-z][a-z0-9-]*)*)"
        for text in texts:
            for match in re.finditer(usage, text):
                subcommands.update(match.group(1).split("|"))
        specs[name] = _Spec(
            flags, subcommands, sub_flags,
            {flag for flag, kinds in arity.items() if kinds == {"none"}},
            {flag for flag, kinds in arity.items() if kinds == {"one"}},
            {flag for flag, kinds in arity.items() if "multi" in kinds},
            dynamic)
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


_WRAPPERS = {
    "sudo", "env", "command", "exec", "time", "nohup", "nice", "!",
    "if", "then", "elif", "else", "do", "while", "until",
}
_SEPARATORS = {";", ";;", "&", "&&", "|", "||", "|&", "(", ")", "{", "}"}


def _substitution_bodies(command: str) -> list[str]:
    """Outermost `$(...)` (balanced) and backtick bodies; callers recurse."""
    if command.count("`") % 2:
        raise ValueError("unterminated backtick substitution")
    bodies = re.findall(r"`([^`]*)`", command)
    index = command.find("$(")
    while index != -1:
        depth, end = 0, index + 1
        while end < len(command):
            depth += {"(": 1, ")": -1}.get(command[end], 0)
            if depth == 0:
                break
            end += 1
        if depth != 0:
            raise ValueError("unterminated command substitution")
        bodies.append(command[index + 2 : end])
        index = command.find("$(", end)
    return bodies


def _tartci_invocations(command: str) -> tuple[list[list[str]], str | None]:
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
        found, problem = _tartci_invocations(body)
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
                break
    unique: list[list[str]] = []
    for args in invocations:
        if args not in unique:
            unique.append(args)
    return unique, None


# Top-level options the `tartci` dispatcher accepts as its first argument.
_GLOBAL_OPTIONS = frozenset({"-h", "--help", "-V", "--version"})


def _positionals(own: list[str], spec: _Spec, *, strict: bool) -> list[tuple[int, str]]:
    """The non-option tokens of a command, as (index, token), skipping option values.

    An option written `--name=value` carries its value.  A known boolean option
    takes none and a known one-value option takes the next token.  An option
    whose arity is unknown, or that may take several values, is read two ways:
    leniently it takes one token, strictly it takes the next token (unknown) or
    every following non-option token (several values).
    """
    found: list[tuple[int, str]] = []
    skip = 0
    for index, token in enumerate(own):
        if token.startswith("-") and token != "-":
            skip = 0
            if "=" in token or token in spec.boolean:
                continue
            if token in spec.valued:
                skip = 1
            elif token in spec.multi:
                skip = len(own) if strict else 1
            else:
                skip = 1 if strict else 0
            continue
        if skip:
            skip -= 1
            continue
        found.append((index, token))
    return found


def _check_command(args: list[str], specs: dict[str, _Spec]) -> list[str]:
    if not args:
        return []
    top = args[0]
    if top.startswith("-"):
        # Dispatch is keyed by the first argument, so only the dispatcher's own
        # top-level options are valid there.
        if top in _GLOBAL_OPTIONS:
            return []
        return [f"unknown tartci option {top!r}"]
    if top not in specs:
        return [f"unknown tartci command {top!r}"]
    spec = specs[top]
    flags, nested, sub_flags = spec.flags, spec.nested, spec.sub_flags
    errors: list[str] = []
    # Everything after `--` is passed through to another tool, not parsed here.
    own = args[1:args.index("--")] if "--" in args[1:] else args[1:]
    # A subcommand's own options are valid only once it is named, and it is
    # named by a positional token: never by the value of an option.  Where an
    # option's arity is unknown, the subcommand counts only when it is the same
    # token whether or not that option takes a value.
    lenient = _positionals(own, spec, strict=False)
    strict = _positionals(own, spec, strict=True)
    chosen_at = next(
        (index for index, token in lenient if token in nested and (index, token) in strict), -1)
    chosen = own[chosen_at] if chosen_at >= 0 else ""
    allowed = flags
    for index, token in enumerate(own):
        if index == chosen_at:
            allowed = flags | sub_flags.get(chosen, set()) | sub_flags.get(_ANY_SUBCOMMAND, set())
        if token.startswith("--"):
            name = token.split("=", 1)[0]
            if name != "--" and name not in allowed:
                errors.append(f"unknown tartci flag {name!r} for {top!r}")
    if spec.dynamic and lenient:
        errors.append(
            f"cannot validate subcommand {lenient[0][1]!r} for {top!r}: its parser creates "
            "subcommands or positional choices at run time")
    elif nested:
        first = lenient[0][1] if lenient else ""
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
            invocations, problem = _tartci_invocations(command)
            if problem:
                findings.append(Finding(path.relative_to(root), line, problem))
            for args in invocations:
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
