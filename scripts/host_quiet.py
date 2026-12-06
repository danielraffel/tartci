#!/usr/bin/env python3
"""Atomic host quiet-window state used by the operator CLI and lease broker."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
from typing import Any


def state_path() -> pathlib.Path:
    return pathlib.Path(os.environ.get(
        "TARTCI_HOST_QUIET_FILE",
        str(pathlib.Path.home() / ".tartci" / "state" / "host-quiet.json"),
    )).expanduser()


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_until(value: str, *, current: dt.datetime | None = None) -> dt.datetime:
    text = str(value).strip()
    if not text:
        raise ValueError("--until must be an ISO timestamp or duration")
    parsed: dt.datetime | None = None
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        match = re.fullmatch(r"(\d+)([smhd])", text.lower())
        if match:
            parsed = (current or now()) + dt.timedelta(
                seconds=int(match.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
            )
    if parsed is None:
        raise ValueError("--until must be an ISO timestamp or duration such as 30m")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _remove(path: pathlib.Path) -> None:
    try:
        path.unlink()
    except (FileNotFoundError, OSError):
        pass


def read(path: pathlib.Path | None = None, *, current: dt.datetime | None = None) -> dict[str, Any] | None:
    path = path or state_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("until"), str):
        return None
    try:
        until = parse_until(payload["until"])
    except ValueError:
        return None
    if until <= (current or now()):
        _remove(path)
        return None
    return {"until": iso(until), "reason": str(payload.get("reason") or "")}


def write(until: dt.datetime, reason: str, path: pathlib.Path | None = None) -> dict[str, Any]:
    path = path or state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"until": iso(until), "reason": reason}
    temporary = path.with_name(path.name + f".tmp.{os.getpid()}")
    temporary.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tartci host quiet")
    sub = parser.add_subparsers(dest="command")
    on = sub.add_parser("on", help="refuse new non-gate leases until a deadline")
    on.add_argument("--until", required=True, help="ISO timestamp or duration such as 30m")
    on.add_argument("--reason", required=True)
    sub.add_parser("off", help="end the quiet window")
    status = sub.add_parser("status", help="show the quiet window")
    status.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    path = state_path()
    if args.command == "on":
        reason = str(args.reason).strip()
        if not reason:
            parser.error("--reason must not be empty")
        try:
            payload = write(parse_until(args.until), reason, path)
        except ValueError as exc:
            parser.error(str(exc))
        print(f"host quiet: on until {payload['until']} ({payload['reason']})")
        return 0
    if args.command == "off":
        _remove(path)
        print("host quiet: off")
        return 0
    if args.command == "status":
        payload = read(path)
        result = {"active": payload is not None, **(payload or {})}
        if args.json:
            print(json.dumps(result, sort_keys=True))
        elif payload:
            print(f"host quiet: on until {payload['until']} ({payload['reason']})")
        else:
            print("host quiet: off")
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
