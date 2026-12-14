#!/usr/bin/env python3
"""Place one agent command on the host with the most lease headroom."""

from __future__ import annotations

import argparse
import json
import os
import re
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


PROBE_WAIT_SECS = 60


def ssh(host: str, command: str, *, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> subprocess.CompletedProcess[str]:
    """Run a short remote command and capture its output."""
    return runner(
        ["ssh", "-n", "-o", "BatchMode=yes", host, command],
        text=True,
        capture_output=True,
        check=False,
    )


def ssh_stream(host: str, command: str, *, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run) -> subprocess.CompletedProcess[str]:
    """Run the build with output streaming. With a local terminal the remote gets
    a tty, so an interrupt reaches the build and its cleanup trap."""
    flags = ["-tt"] if sys.stdin.isatty() else ["-n"]
    # ssh-stdin: a local terminal is forwarded on purpose so an interrupt reaches the build; without one, -n
    return runner(["ssh", "-o", "BatchMode=yes", *flags, host, command], text=True, check=False)


def remote_build(repo: str, commit: str, command: list[str], wait_secs: int | None = None) -> str:
    """The shell script a host runs: an exact-commit worktree, unique to this
    invocation and outside $TMPDIR (Pulp refuses to configure there), removed on
    exit. The commit must already be on `origin`. Each host's own
    TARTCI_ANYWHERE_REPO overrides the checkout path."""
    if not re.fullmatch(r"[0-9a-f]{7,64}", commit):
        raise ValueError(f"commit must be a hex SHA, got {commit!r}")
    root = '${TARTCI_ANYWHERE_WORKTREES:-${PULP_WORKTREES_ROOT:-$(dirname "$repo")}}'
    wait = f"--wait-secs {int(wait_secs)} " if wait_secs is not None else ""
    quoted_cmd = shlex.join(command)
    return (
        f"set -eu; repo=${{TARTCI_ANYWHERE_REPO:-{shlex.quote(repo)}}}; wt=\"{root}/tartci-anywhere-{commit[:12]}-$$\"; "
        f"git -C \"$repo\" fetch --quiet origin {shlex.quote(commit)}; "
        f"git -C \"$repo\" worktree add --detach \"$wt\" {shlex.quote(commit)}; "
        f"trap 'git -C \"$repo\" worktree remove --force \"$wt\" >/dev/null 2>&1 || true' EXIT; "
        f"trap 'exit 130' INT TERM HUP; "
        # No exec: the EXIT trap must run to remove the worktree.
        f"cd \"$wt\"; rc=0; leased-build {wait}-- {quoted_cmd} || rc=$?; exit $rc"
    )


def place(
    repo: str,
    commit: str,
    command: list[str],
    hosts: list[str],
    *,
    probe: Callable[[str], subprocess.CompletedProcess[str]] = lambda host: ssh(host, "tartci leases status --json"),
    execute: Callable[[str, str], subprocess.CompletedProcess[str]] = lambda host, cmd: ssh_stream(host, cmd),
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run on the host with the most headroom. A host whose lease queue times out
    (exit 75) hands over to the next; only the last host waits the full default.
    A build command that itself exits 75 is indistinguishable and also moves on."""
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
        last = index == len(ordered) - 1
        result = execute(host, remote_build(repo, commit, command, None if last else PROBE_WAIT_SECS))
        if result.returncode != 75 or last:
            return result.returncode
        print(f"tartci run --anywhere: {host} had no lease within {PROBE_WAIT_SECS}s; trying the next host",
              file=sys.stderr)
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
