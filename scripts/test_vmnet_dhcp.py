from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import vmnet_dhcp


class VmnetDhcpTests(unittest.TestCase):
    def test_counts_subnets_and_warns_at_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dhcpd_leases"
            path.write_text(
                "".join(
                    f"{{ name=guest-{index} ip_address=192.168.64.{index} "
                    "hw_address=aa:bb:cc:dd:ee:ff lease=0x1234 }\n"
                    for index in range(1, 251)
                )
                + "{ name=guest-other ip_address=192.168.65.2 "
                  "hw_address=aa:bb:cc:dd:ee:01 lease=0x1234 }\n",
                encoding="utf-8",
            )
            lines = vmnet_dhcp.report(path)
            self.assertIn("WARN vmnet DHCP 192.168.64.0/24: 250 leases", lines[0])
            self.assertIn("OK vmnet DHCP 192.168.65.0/24: 1 leases", lines[1])
            self.assertIn("sudo rm -f /var/db/dhcpd_leases", lines[-1])


if __name__ == "__main__":
    unittest.main()
