#!/usr/bin/env python3
"""Place a command on the first eligible host with lease capacity."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable

from anywhere import PROBE_WAIT_SECS, headroom, ssh, ssh_stream

try:
    import tomllib
except ImportError:  # pragma: no cover - tartci requires a TOML-capable helper.
    tomllib = None  # type: ignore[assignment]


EX_TEMPFAIL = 75  # no allowed host had room within max_wait; nothing was run
POLL_SECONDS = 2.0
MIN_CORES = 2  # leased-build asks the lease store for at least this many cores
PROBE_TIMEOUT = 30.0


def probe_host(rule: "HostRule") -> subprocess.CompletedProcess[str]:
    """Probe one host, bounded so an unreachable host cannot stall placement."""
    def bounded(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        command = [command[0], "-o", "ConnectTimeout=10", *command[1:]]
        try:
            return subprocess.run(command, timeout=PROBE_TIMEOUT, **kwargs)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(command, 255, "", "probe timed out")
    return ssh(rule.name, probe_command(rule), runner=bounded)


@dataclass(frozen=True)
class HostRule:
    name: str
    max_load: float
    slots: int
    refuse_while_vm: bool
    flags: tuple[str, ...]


@dataclass(frozen=True)
class PlacementConfig:
    classes: dict[str, tuple[HostRule, ...]]
    max_wait: float


def load_config(path: str) -> PlacementConfig:
    if tomllib is None:
        raise ValueError("tartci place requires Python 3.11+ with tomllib")
    try:
        with open(path, "rb") as handle:
            raw = tomllib.load(handle)
    except OSError as exc:
        raise ValueError(f"cannot read placement config {path}: {exc}") from exc
    placement = raw.get("placement")
    hosts = raw.get("hosts")
    classes = raw.get("classes")
    if not isinstance(placement, dict) or not isinstance(hosts, dict) or not isinstance(classes, dict):
        raise ValueError("placement config needs [placement], [hosts.*], and [classes]")
    try:
        max_wait = float(placement.get("max_wait", 600))
    except (TypeError, ValueError) as exc:
        raise ValueError("placement.max_wait must be a number") from exc
    if max_wait < 0:
        raise ValueError("placement.max_wait must be non-negative")
    rules: dict[str, HostRule] = {}
    for name, value in hosts.items():
        if not isinstance(name, str) or not isinstance(value, dict):
            raise ValueError("each host entry must be a table")
        try:
            max_load = float(value["max_load"])
            slots = int(value["slots"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"host {name!r} needs numeric max_load and slots") from exc
        flags = value.get("flags", [])
        if slots < 1 or max_load < 0 or not isinstance(flags, list) or not all(isinstance(x, str) and x for x in flags):
            raise ValueError(f"host {name!r} has invalid slots, max_load, or flags")
        rules[name] = HostRule(name, max_load, slots, bool(value.get("refuse_while_vm", False)), tuple(flags))
    result: dict[str, tuple[HostRule, ...]] = {}
    for job_class, names in classes.items():
        if not isinstance(job_class, str) or not isinstance(names, list) or not names:
            raise ValueError(f"class {job_class!r} must have a non-empty ordered host list")
        try:
            result[job_class] = tuple(rules[name] for name in names)
        except KeyError as exc:
            raise ValueError(f"class {job_class!r} names unknown host {exc.args[0]!r}") from exc
    return PlacementConfig(result, max_wait)


def probe_command(rule: HostRule) -> str:
    flags = repr(list(rule.flags))
    # leases status is the authoritative admission view. The small JSON adapter
    # adds load and blocker state without creating another lease store.
    return (
        "tartci leases status --json | python3 -c "
        + shlex.quote(
            "import json,os,subprocess,sys; d=json.load(sys.stdin); "
            "d['load']=os.getloadavg()[0]; "
            f"d['flags']=[p for p in {flags} if os.path.exists(p)]; "
            "print(json.dumps(d))"
        )
    )


def skip_reason(rule: HostRule, status: dict[str, Any]) -> str | None:
    if status.get("error"):
        return str(status["error"])
    try:
        load = float(status["load"])
    except (KeyError, TypeError, ValueError):
        return "load unavailable"
    if load > rule.max_load:
        return f"load {load:g}>{rule.max_load:g}"
    blocked = [path for path in rule.flags if path in status.get("flags", [])]
    if blocked:
        return "blocker " + ",".join(blocked)
    leases = status.get("leases")
    if not isinstance(leases, list):
        return "leases unavailable"
    if rule.refuse_while_vm and any(str(row.get("command_kind", "")).endswith("-vm") for row in leases if isinstance(row, dict)):
        return "VM running"
    if len(leases) >= rule.slots:
        return f"slots {len(leases)}/{rule.slots}"
    free = headroom(status)
    if free is None:
        return "capacity unavailable"
    if free < MIN_CORES:
        return f"lease unavailable ({free}<{MIN_CORES} cores)"
    return None


def place(
    config: PlacementConfig,
    job_class: str,
    command: list[str],
    *,
    probe: Callable[[HostRule], subprocess.CompletedProcess[str]] | None = None,
    execute: Callable[[str, list[str]], subprocess.CompletedProcess[str]] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.monotonic,
    log: Callable[[str], None] = print,
    workdir: str | None = None,
) -> int:
    rules = config.classes.get(job_class)
    if not rules:
        raise ValueError(f"unknown job class {job_class!r}")
    if not command:
        raise ValueError("a command is required after --")
    probe = probe or probe_host
    prefix = f"cd {shlex.quote(workdir)} && " if workdir else ""
    execute = execute or (lambda host, cmd: ssh_stream(
        host, f"{prefix}leased-build --wait-secs {PROBE_WAIT_SECS} -- " + shlex.join(cmd)))
    started = now()
    while True:
        reasons: list[str] = []
        for rule in rules:
            result = probe(rule)
            status: dict[str, Any]
            if result.returncode:
                status = {"error": (result.stderr or "probe failed").strip()}
            else:
                try:
                    status = json.loads(result.stdout)
                except json.JSONDecodeError:
                    status = {"error": "invalid probe JSON"}
            reason = skip_reason(rule, status)
            if reason is None:
                waited = max(0, now() - started)
                log(f"placement host={rule.name} skipped={';'.join(reasons) or '-'} wait={waited:.1f}s")
                code = execute(rule.name, command).returncode
                if code != EX_TEMPFAIL:
                    return code
                # No lease within PROBE_WAIT_SECS: another job took the slot after the probe. A command
                # that itself exits 75 is indistinguishable, as in `tartci run --anywhere`.
                reasons.append(f"{rule.name}: lost the lease race")
                break
            reasons.append(f"{rule.name}: {reason}")
        waited = max(0, now() - started)
        if waited >= config.max_wait:
            log(f"placement host=none skipped={';'.join(reasons)} wait={waited:.1f}s max_wait={config.max_wait:g}s")
            return EX_TEMPFAIL
        log(f"placement host=waiting skipped={';'.join(reasons)} wait={waited:.1f}s")
        sleep(POLL_SECONDS)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="tartci place")
    parser.add_argument("--class", dest="job_class", default=os.environ.get("TARTCI_PLACE_CLASS", "cxx-build"))
    parser.add_argument("--config", default=os.environ.get(
        "TARTCI_PLACEMENT_CONFIG", os.path.expanduser("~/.config/tartci/placement.toml")
    ))
    parser.add_argument("--workdir", help="directory on the chosen host to run the command in (default: its login directory)")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    try:
        return place(load_config(args.config), args.job_class, command, workdir=args.workdir)
    except ValueError as exc:
        print(f"tartci place: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
