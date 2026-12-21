#!/usr/bin/env python3
"""Read-only counts of macOS vmnet DHCP leases."""

from __future__ import annotations

import argparse
import ipaddress
import re
from collections import Counter
from pathlib import Path

LEASE = re.compile(r"^lease\s+(\d+\.\d+\.\d+\.\d+)\s*\{")


def lease_counts(path: str | Path) -> Counter[str]:
    counts: Counter[str] = Counter()
    with Path(path).open(encoding="utf-8") as handle:
        for line in handle:
            match = LEASE.match(line)
            if not match:
                continue
            address = ipaddress.ip_address(match.group(1))
            subnet = ipaddress.ip_network(f"{address}/24", strict=False)
            counts[str(subnet.network_address)] += 1
    return counts


def report(path: str | Path, threshold: int = 250) -> list[str]:
    try:
        counts = lease_counts(path)
    except (OSError, ValueError) as exc:
        return [f"WARN vmnet DHCP leases unavailable ({exc})"]
    if not counts:
        return [f"OK vmnet DHCP leases: no leases in {path}"]
    lines = []
    for subnet in sorted(counts, key=lambda value: tuple(map(int, value.split(".")))):
        count = counts[subnet]
        if count >= threshold:
            lines.append(f"WARN vmnet DHCP {subnet}/24: {count} leases (DHCP pool exhausted risk)")
        else:
            lines.append(f"OK vmnet DHCP {subnet}/24: {count} leases")
    lines.append("Owner cleanup command: sudo rm -f /var/db/dhcpd_leases")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--leases-file", default="/var/db/dhcpd_leases")
    args = parser.parse_args()
    for line in report(args.leases_file):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
