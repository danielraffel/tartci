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
from typing import Any, NamedTuple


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


def _shell_functions(source: str) -> dict[str, str]:
    functions = {
        m.group(1): m.group("body")
        for m in re.finditer(r"^([a-z_][a-z0-9_]*)\(\) \{(?P<body>[^\n]*[ ;]\}[ \t]*\n|.*?(?=^}\n|^[a-z_][a-z0-9_]*\(\) \{|\Z))", source, re.M | re.S)
    }
    # Bash also permits `function name { ... }`; forwarding through that form
    # must receive the same case-arm analysis as the `name() { ... }` form.
    for match in re.finditer(
            r"^function\s+([a-z_][a-z0-9_]*)\s*\{(?P<body>.*?(?=^}\n|\Z))",
            source, re.M | re.S):
        functions.setdefault(match.group(1), match.group("body"))
    return functions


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


_NO_VALUE_ACTIONS = {"store_true", "store_false", "store_const", "append_const", "count", "help", "version"}
_NAME = re.compile(r"[a-z][a-z0-9-]*")


class _Node:
    """One argparse parser: its options, its subcommands and its positional words.

    `children` are subcommand parsers keyed by name; `words` are positional
    `choices` that name a command word without a parser of their own.
    `dynamic` means subcommands or positional choices exist that cannot be
    listed statically, so any positional word is unverifiable.
    """

    def __init__(self) -> None:
        self.options: dict[str, set[str]] = {}
        self.children: dict[str, "_Node"] = {}
        self.words: set[str] = set()
        self.subparsers = False
        self.dynamic = False
        self.unresolved: dict[str, set[str]] = {}  # options of a parser nobody could identify

    def merge(self, other: "_Node") -> None:
        for flag, kinds in other.options.items():
            self.options.setdefault(flag, set()).update(kinds)
        for flag, kinds in other.unresolved.items():
            self.unresolved.setdefault(flag, set()).update(kinds)
        for name, child in other.children.items():
            self.children.setdefault(name, _Node()).merge(child)
        self.words |= other.words
        self.subparsers |= other.subparsers
        self.dynamic |= other.dynamic


class _Handle:
    """The result of `add_subparsers()`: the parsers whose subcommands it creates."""

    def __init__(self, nodes: list[_Node]) -> None:
        self.nodes = nodes


def _option_kind(call: ast.Call) -> str:
    """How many tokens an option may take: none, one, or an open (or unknown) count."""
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
    return kind


def _static_choices(node: ast.AST) -> list[str] | None:
    """The string choices of a literal list, or None when any member is not a string."""
    if not isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return None
    values = []
    for item in node.elts:
        if not (isinstance(item, ast.Constant) and isinstance(item.value, str)):
            return None
        values.append(item.value)
    return values


_UNRESOLVED = "<unresolved>"


def _parse_argparse(script: str) -> _Node:
    """Model the argparse parsers a Python script builds, in source order.

    Each `add_argument` and `add_parser` is resolved against the parser bound
    to its receiver at that point, so a reused variable, a loop over literal
    names, a group and a chained call keep their own owner and the hierarchy
    of nested subparsers is preserved.  Anything that cannot be resolved
    statically is recorded as such (`dynamic`, `unresolved`), never guessed:
    a script that does not parse is dynamic.
    """
    root = _Node()
    try:
        tree = ast.parse(script)
    except SyntaxError:
        root.dynamic = True
        return root
    loops = _enclosing_loops(tree)
    events: list[tuple[int, int, str, ast.AST]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            events.append((node.lineno, node.col_offset, "assign", node))
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr == "add_argument"):
            events.append((node.lineno, node.col_offset, "arg", node))
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr in ("add_parser", "add_subparsers")):
            events.append((node.lineno, node.col_offset, "call", node))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            events.append((node.lineno, node.col_offset, "def", node))
            events.append((node.end_lineno or node.lineno, 10**6, "enddef", node))
    events.sort(key=lambda event: event[:3])
    binding: dict[str, Any] = {}
    unresolved_nodes: list[_Node] = [root]  # where an unidentified parser's facts are recorded
    created_root = False
    unresolved_subparsers = False

    def resolve(node: ast.AST) -> Any:
        """A list of parsers, a _Handle, or None when the owner cannot be identified."""
        nonlocal created_root
        if isinstance(node, ast.Name):
            return binding.get(node.id)
        if not (isinstance(node, ast.Call) and isinstance(node.func, (ast.Attribute, ast.Name))):
            return None
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id
        if name == "ArgumentParser":
            created_root = True
            return [root]
        receiver = resolve(func.value) if isinstance(func, ast.Attribute) else None
        if name in ("add_argument_group", "add_mutually_exclusive_group"):
            return receiver
        if name == "add_subparsers":
            if not isinstance(receiver, list):
                # A helper can receive a parser that is not visible to this
                # source-order model.  Do not let its unknown subcommands
                # become an empty, permissive parser.
                nonlocal unresolved_subparsers
                unresolved_subparsers = True
                root.subparsers = True
                root.dynamic = True
                return None
            for parser in receiver:
                parser.subparsers = True
            return _Handle(receiver)
        if name == "add_parser" and isinstance(receiver, _Handle):
            names = _parser_names(node, loops)
            if names is None:
                for parser in receiver.nodes:
                    parser.dynamic = True
                return None
            made = []
            for parser in receiver.nodes:
                for child_name in names:
                    made.append(parser.children.setdefault(child_name, _Node()))
            return made
        return None

    scopes: list[dict[str, Any]] = []
    for _line, _col, kind, node in events:
        if kind == "def":
            scopes.append(dict(binding))
            args = node.args
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
                if arg is not None:
                    binding[arg.arg] = None  # a parser passed in has no visible owner
        elif kind == "enddef":
            binding = scopes.pop() if scopes else binding
        elif kind == "assign":
            binding[node.targets[0].id] = resolve(node.value)
        elif kind == "call":
            resolve(node)  # a bare `sub.add_parser(name)` still registers its parser
        else:
            owners = resolve(node.func.value)
            _register(node, owners if isinstance(owners, list) else None, root)
    # add_subparsers() whose parsers were never discovered statically.
    pending = [root]
    while pending:
        parser = pending.pop()
        if parser.subparsers and not parser.children and not parser.words:
            parser.dynamic = True
        pending.extend(parser.children.values())
    if unresolved_subparsers:
        # The unresolved receiver may be a child parser passed through a
        # helper.  Since its owner is unknown, every reachable parser must
        # remain conservative about positional subcommands.
        pending = [root]
        while pending:
            parser = pending.pop()
            parser.dynamic = True
            pending.extend(parser.children.values())
    if "add_parser" not in script:
        # No subcommands exist, so an unidentified parser is the root.
        for flag, kinds in root.unresolved.items():
            root.options.setdefault(flag, set()).update(kinds)
        root.unresolved = {}
    return root


def _parser_names(call: ast.Call, loops: dict[int, list[ast.For]]) -> list[str] | None:
    """Names an `add_parser` call registers (with aliases), or None when not static."""
    if not call.args:
        return None
    arg = call.args[0]
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        names = [arg.value]
    elif isinstance(arg, ast.Name):
        names = _loop_values(loops.get(id(call), []), arg.id)
        if names is None:
            return None
    else:
        return None
    for keyword in call.keywords:
        if keyword.arg == "aliases":
            aliases = _static_choices(keyword.value)
            if aliases is None:
                return None
            names = names + aliases
    return [name for name in names if _NAME.fullmatch(name)] if all(_NAME.fullmatch(n) for n in names) else None


def _register(call: ast.Call, owners: list[_Node] | None, root: _Node) -> None:
    """Record one `add_argument` on the parsers that own it."""
    strings = [arg.value for arg in call.args
               if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
    options = [value.split("=", 1)[0] for value in strings if value.startswith("-")]
    positional = bool(call.args) and not options
    if positional:
        choices = next((kw.value for kw in call.keywords if kw.arg == "choices"), None)
        if choices is None:
            return
        words = _static_choices(choices)
        for parser in owners if owners is not None else [root]:
            if words is None:
                parser.dynamic = True
            else:
                parser.words.update(words)
        return
    kind = _option_kind(call)
    for flag in options:
        if owners is None:
            root.unresolved.setdefault(flag, set()).add(kind)
        else:
            for parser in owners:
                parser.options.setdefault(flag, set()).add(kind)


def _argparse_registered(node: _Node) -> set[str]:
    flags = set(node.options) | set(node.unresolved)
    for child in node.children.values():
        flags |= _argparse_registered(child)
    return flags


class _Spec(NamedTuple):
    flags: set[str]    # options mentioned in the command's shell and script text
    tree: _Node        # parsers of the command's Python scripts, plus shell subcommands
    branch_flags: dict[str, set[str]]  # options owned by a shell-dispatched branch


def _shell_case_partition(text: str) -> tuple[list[str], list[tuple[list[str], str]]]:
    """Split a shell function into text outside cases and their arm bodies.

    The scanner only needs the static command surface, so a small line-oriented
    case parser is preferable to treating every option in a function as global.
    Nested cases remain part of their enclosing arm; their own arm labels are
    not mistaken for sibling commands.
    """
    outside: list[str] = []
    arms: list[tuple[list[str], str]] = []
    depth = 0
    labels: list[str] | None = None
    body: list[str] = []
    arm_re = re.compile(r"^\s*([A-Za-z0-9_.*?+/-]+(?:\|[A-Za-z0-9_.*?+/-]+)*)\)\s*(.*)$")

    def finish() -> None:
        if labels is not None:
            arms.append((labels, "\n".join(body)))

    for raw in text.splitlines():
        stripped = raw.strip()
        starts_case = bool(re.search(r"\bcase\b.*\bin\b", stripped))
        starts_esac = bool(re.match(r"^esac\b", stripped))
        if depth == 0:
            if starts_case:
                depth = 1
                labels = None
                body = []
            else:
                outside.append(raw)
            continue
        if depth == 1:
            match = arm_re.match(raw)
            if match:
                finish()
                labels = [value.strip().strip("\"'") for value in match.group(1).split("|")]
                body = [match.group(2)]
                continue
            if starts_esac:
                finish()
                depth = 0
                labels = None
                body = []
                continue
            body.append(raw)
            if starts_case:
                depth += 1
            continue
        # Inside a nested case: preserve it in the outer arm while tracking
        # depth so nested `esac` cannot close the enclosing case.
        body.append(raw)
        if starts_case:
            depth += 1
        elif starts_esac:
            depth -= 1
    if depth:
        finish()
    return outside, arms


def _shell_case_labels(arms: list[tuple[list[str], str]]) -> list[tuple[str, str]]:
    """Return valid command-word labels and bodies from parsed shell arms."""
    result: list[tuple[str, str]] = []
    for labels, body in arms:
        for label in labels:
            if _NAME.fullmatch(label):
                result.append((label, body))
    return result


def _command_specs(root: Path, source: str) -> dict[str, _Spec]:
    """Return, per dispatcher command, its own option spellings and parser tree.

    A command owns its dispatcher arm, the shell function it calls (and the
    functions that one calls), and the scripts any of those reference.  Options
    and subcommands from other commands are never visible to it.
    """
    functions = _shell_functions(source)
    specs: dict[str, _Spec] = {}
    for name, arm in _dispatcher_arms(source).items():
        texts = [arm]
        seen_functions: set[str] = set()
        seen_scripts: set[str] = set()
        function_bodies: dict[str, str] = {}
        pending = [arm]
        own_function = f"cmd_{name.replace('-', '_')}"
        shell_words: set[str] = set()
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
            function_bodies[fn] = body
            texts.append(body)
            pending.append(body)
            queue.extend(re.findall(r"\b([a-z_][a-z0-9_]*)\b", _forwarded(body)))
        # A case arm selects the parser that receives the remaining "$@".
        # Keep those parsers and shell-only flags on that branch instead of
        # merging every sibling into one permissive root tree.
        branch_scripts: dict[str, set[str]] = {}
        branch_texts: dict[str, list[str]] = {}
        root_texts = [arm]
        for body in function_bodies.values():
            outside, arms = _shell_case_partition(body)
            root_texts.append("\n".join(outside))
            for label, arm_body in _shell_case_labels(arms):
                shell_words.add(label)
                branch_texts.setdefault(label, []).append(arm_body)
                # The script may be called with a literal argument list rather
                # than `"$@"`; it is still owned by this shell branch.  A
                # conservative branch association is safer than merging it
                # into every sibling.
                refs = re.findall(_SCRIPT_REF, arm_body)
                branch_scripts.setdefault(label, set()).update(refs)
        # A script referenced outside a case is common to every shell branch;
        # one referenced only in an arm belongs to that arm.
        branch_refs = set().union(*branch_scripts.values()) if branch_scripts else set()
        root_refs = set(seen_scripts) - branch_refs
        flags: set[str] = set()
        for text in root_texts:
            flags.update(re.findall(_FLAG, text))
            flags.update(re.findall(_SHORT, text))
        branch_flags: dict[str, set[str]] = {
            label: set(re.findall(_FLAG, "\n".join(parts))) | set(re.findall(_SHORT, "\n".join(parts)))
            for label, parts in branch_texts.items()
        }

        def parse_script(ref: str) -> tuple[_Node, set[str]]:
            script = _read_script(root, ref)
            if not (root / ref).is_file():
                # A missing parser script is not an empty parser.  Its
                # command surface is unknown, so positional words must fail
                # closed instead of being accepted as documented commands.
                parsed = _Node()
                parsed.dynamic = True
            else:
                parsed = _parse_argparse(script) if ref.endswith(".py") else _Node()
            registered = _argparse_registered(parsed)
            unregistered = (set(re.findall(_FLAG, script)) | set(re.findall(_SHORT, script))) - registered
            return parsed, unregistered

        tree = _Node()
        for ref in sorted(root_refs):
            parsed, unregistered = parse_script(ref)
            flags.update(unregistered)
            tree.merge(parsed)
        for label, refs in branch_scripts.items():
            child = tree.children.setdefault(label, _Node())
            branch_parts = branch_texts.get(label, [])
            selector_forward = any(
                re.search(r'"\$[A-Za-z_][A-Za-z0-9_]*"\s+"\$@', part)
                for part in branch_parts
            )
            direct_forward = any('"$@"' in part for part in branch_parts) and not selector_forward
            for ref in sorted(refs):
                parsed, unregistered = parse_script(ref)
                branch_flags.setdefault(label, set()).update(unregistered)
                # A dispatcher arm may pass its selector explicitly
                # (`script "$sub" "$@"`), in which case that selector is
                # the parser's own subcommand and the branch owns that child,
                # not the parser root.  Direct `script "$@"` arms keep the
                # complete parser at the branch.
                if label in parsed.children:
                    child.merge(parsed.children[label])
                elif direct_forward:
                    child.merge(parsed)
                else:
                    # A branch-local script that is not visibly fed the
                    # caller's arguments has no statically attributable parser
                    # surface.  Keep the branch conservative rather than
                    # making a sibling's options valid by guesswork.
                    child.dynamic = True
        # Usage text the command itself carries: `tartci <name> <a|b>`.
        usage = r"\btartci\s+" + re.escape(name) + r"\s+<?([a-z][a-z0-9-]*(?:\|[a-z][a-z0-9-]*)*)"
        for text in texts:
            for match in re.finditer(usage, text):
                shell_words.update(match.group(1).split("|"))
        for word in shell_words:
            if word not in tree.children:
                # A subcommand only the shell names: when a common parser is
                # invoked after the dispatch, its root options apply there.
                opaque = tree.children[word] = _Node()
                opaque.options = {flag: set(kinds) for flag, kinds in tree.options.items()}
        specs[name] = _Spec(flags, tree, branch_flags)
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


_IMPLICIT = frozenset({"-h", "--help"})
_NEGATIVE_NUMBER = re.compile(r"-\d+(?:\.\d+)?")


def _kinds(node: _Node, flag: str) -> set[str] | None:
    return node.options.get(flag) or node.unresolved.get(flag)


def _positionals(tokens: list[str], node: _Node, *, strict: bool) -> list[tuple[int, str]]:
    """The non-option tokens of a command, as (index, token), skipping option values.

    An option written `--name=value` carries its value.  A known boolean option
    takes none and a known one-value option takes the next token.  An option
    whose arity is unknown, or that may take several values, is read two ways:
    leniently it takes one token, strictly it takes the next token (unknown) or
    every following non-option token (several values).  A short-option cluster
    or an attached value (`-abc`, `-n5`) takes no further token.
    """
    found: list[tuple[int, str]] = []
    skip = 0
    for index, token in enumerate(tokens):
        if token.startswith("-") and token != "-" and not _NEGATIVE_NUMBER.fullmatch(token):
            skip = 0
            if "=" in token or (not token.startswith("--") and len(token) > 2):
                last = "-" + token[-1]
                kinds = _kinds(node, last)
                if "=" in token or kinds is None or kinds == {"none"}:
                    continue
                if kinds == {"one"}:
                    skip = 1
                elif strict:
                    skip = len(tokens) if "multi" in kinds else 1
                continue
            kinds = _kinds(node, token)
            if kinds == {"none"} or token in _IMPLICIT:
                continue
            if kinds == {"one"}:
                skip = 1
            elif kinds is not None and "multi" in kinds:
                skip = len(tokens) if strict else 1
            else:
                skip = 1 if strict else 0
            continue
        if skip:
            skip -= 1
            continue
        found.append((index, token))
    return found


def _bad_options(tokens: list[str], node: _Node, spec: _Spec, *, after_subcommand: bool,
                 unresolved: dict[str, set[str]], branch: str | None) -> list[str]:
    """Unknown long and short options among `tokens`, which belong to `node`."""
    known = set(spec.flags) | spec.branch_flags.get(branch, set()) | set(node.options) | _IMPLICIT
    if after_subcommand:
        known |= set(unresolved)
    bad: list[str] = []
    for token in tokens:
        if token == "--" or not token.startswith("-") or token == "-" or _NEGATIVE_NUMBER.fullmatch(token):
            continue
        if token.startswith("--"):
            name = token.split("=", 1)[0]
            if name not in known:
                bad.append(name)
            continue
        # Short option: a cluster of flags, optionally ending in an attached value.
        for position, char in enumerate(token[1:], 1):
            flag = f"-{char}"
            if flag not in known:
                bad.append(flag)
                break
            kinds = _kinds(node, flag) or (unresolved.get(flag) if after_subcommand else None)
            if kinds is not None and kinds != {"none"}:
                break  # the rest of the token is this option's value
            if kinds is None and position < len(token) - 1:
                break  # arity unknown: the rest may be an attached value
    return bad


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
    errors: list[str] = []
    # Everything after `--` is passed through to another tool, not parsed here.
    tokens = args[1:args.index("--")] if "--" in args[1:] else args[1:]
    node = spec.tree
    unresolved = spec.tree.unresolved
    branch: str | None = None
    depth = 0
    while True:
        # A subcommand is named by a positional token, never by an option's
        # value; where an option's arity is unknown it counts only when it is
        # the same token whether or not that option takes a value.
        lenient = _positionals(tokens, node, strict=False)
        strict = _positionals(tokens, node, strict=True)
        words = node.words | set(node.children)
        first = lenient[0][1] if lenient else ""
        chosen = next((i for i, t in lenient if t in node.children and (i, t) in strict), -1)
        if chosen >= 0:
            errors += [f"unknown tartci flag {flag!r} for {top!r}" for flag in _bad_options(
                tokens[:chosen], node, spec, after_subcommand=depth > 0, unresolved=unresolved,
                branch=branch)]
            branch = tokens[chosen] if depth == 0 else branch
            node = node.children[tokens[chosen]]
            tokens = tokens[chosen + 1:]
            depth += 1
            continue
        errors += [f"unknown tartci flag {flag!r} for {top!r}" for flag in _bad_options(
            tokens, node, spec, after_subcommand=depth > 0 or first in words,
            unresolved=unresolved, branch=branch)]
        if node.dynamic and first:
            errors.append(
                f"cannot validate subcommand {first!r} for {top!r}: its parser creates "
                "subcommands or positional choices at run time")
        elif words and first and _unknown_positional(first, words):
            errors.append(f"unknown tartci subcommand {first!r} for {top!r}")
        return errors


def _unknown_positional(token: str, words: set[str]) -> bool:
    """Whether a positional token is outside a finite parser word set.

    Angle and square bracket forms are the runbook's explicit placeholders;
    every other token, including uppercase text, is checked against argparse's
    declared choices or shell-dispatched subcommands.
    """
    if token in words:
        return False
    return not re.fullmatch(r"(?:<[^>]+>|\[[^]]+\])", token)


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
