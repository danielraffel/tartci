#!/usr/bin/env python3
"""Place one agent command on the host with the most lease headroom."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from typing import Any, Callable


DEFAULT_HOSTS = ("m1", "m3", "m5")
RESERVED_HOSTS = {"m5s", "m5studio"}


def headroom(status: dict[str, Any]) -> int | None:
    """Cores a new agent build can take now: the tighter of the host's free
    cores and its background share, when the host reports one."""
    capacity = status.get("capacity")
    if not isinstance(capacity, dict):
        return None
    try:
        free = int(capacity["available_cores"])
        if "background_available_cores" in capacity:
            free = min(free, int(capacity["background_available_cores"]))
        return max(0, free)
    except (KeyError, TypeError, ValueError):
        return None


def candidates(statuses: dict[str, dict[str, Any]], hosts: list[str]) -> list[str]:
    ranked = []
    for order, host in enumerate(hosts):
        if host in RESERVED_HOSTS:
            continue
        free = headroom(statuses.get(host, {}))
        if free is not None:
            ranked.append((-free, order, host))
    return [host for _, _, host in sorted(ranked)]


def ssh(host: str, command: str, *, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> subprocess.CompletedProcess[str]:
    return runner(
        ["ssh", "-o", "BatchMode=yes", host, command],
        text=True,
        capture_output=True,
        check=False,
    )


def remote_build(repo: str, commit: str, command: list[str]) -> str:
    remote_repo = os.environ.get("TARTCI_ANYWHERE_REPO", repo)
    worktree = f"${{TMPDIR:-/tmp}}/tartci-anywhere-{commit[:12]}"
    quoted_cmd = shlex.join(command)
    return (
        f"set -eu; repo={shlex.quote(remote_repo)}; wt=\"{worktree}\"; "
        f"git -C \"$repo\" fetch --quiet origin {shlex.quote(commit)}; "
        f"git -C \"$repo\" worktree remove --force \"$wt\" 2>/dev/null || true; "
        f"git -C \"$repo\" worktree add --detach \"$wt\" {shlex.quote(commit)}; "
        f"trap 'git -C \"$repo\" worktree remove --force \"$wt\" >/dev/null 2>&1 || true' EXIT; "
        # No exec: the EXIT trap must run to remove the worktree.
        f"cd \"$wt\"; rc=0; leased-build -- {quoted_cmd} || rc=$?; exit $rc"
    )


def place(
    repo: str,
    commit: str,
    command: list[str],
    hosts: list[str],
    *,
    probe: Callable[[str], subprocess.CompletedProcess[str]] = lambda host: ssh(host, "tartci leases status --json"),
    execute: Callable[[str, str], subprocess.CompletedProcess[str]] = lambda host, cmd: ssh(host, cmd),
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    statuses: dict[str, dict[str, Any]] = {}
    for host in hosts:
        if host in RESERVED_HOSTS:
            continue
        result = probe(host)
        if result.returncode != 0:
            continue
        try:
            statuses[host] = json.loads(result.stdout)
        except json.JSONDecodeError:
            continue

    ordered = candidates(statuses, hosts)
    if not ordered:
        print("tartci run --anywhere: no reachable eligible host", file=sys.stderr)
        return 75
    for index, host in enumerate(ordered):
        result = execute(host, remote_build(repo, commit, command))
        if result.returncode != 75 or index == len(ordered) - 1:
            sys.stdout.write(result.stdout)
            sys.stderr.write(result.stderr)
            return result.returncode
        sleep(1)
    return 75


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="tartci run --anywhere")
    parser.add_argument("--anywhere", action="store_true")
    parser.add_argument("--repo", default=os.getcwd())
    parser.add_argument("--commit", default=None)
    parser.add_argument("--hosts", default=os.environ.get("TARTCI_ANYWHERE_HOSTS", ",".join(DEFAULT_HOSTS)))
    parser.add_argument("command", nargs=argparse.REMAINDER)
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    command = list(args.command)
    if command[:1] == ["--"]:
        command = command[1:]
    if not args.anywhere or not command:
        print("usage: tartci run --anywhere [--repo DIR] [--commit SHA] -- CMD...", file=sys.stderr)
        return 2
    commit = args.commit or subprocess.check_output(["git", "-C", args.repo, "rev-parse", "HEAD"], text=True).strip()
    return place(args.repo, commit, command, [host for host in args.hosts.split(",") if host])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
