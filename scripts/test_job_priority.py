#!/usr/bin/env python3
"""A recovery or alarm launchd job runs at full priority.

These jobs act when the host is loaded or a disk is busy, which is when launchd
holds back a job marked Background, niced or low-priority for I/O, and every
child it starts.
"""
import pathlib
import re
import unittest

LAUNCHD = pathlib.Path(__file__).resolve().parent.parent / "launchd"
THROTTLES = ("LowPriorityIO", "LowPriorityBackgroundIO", "Nice", "ProcessType")
# Jobs that notice a fault or repair one. Add a new one here.
RECOVERY_OR_ALARM = ("persistent-runner-heal", "runner-host-health", "disk-watchdog", "launchd-watchdog")


def throttles(text):
    # Comments may name a key, and hold "--", which an XML parser refuses.
    body = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    return [k for k in THROTTLES if f"<key>{k}</key>" in body]


class JobPriority(unittest.TestCase):
    def test_recovery_and_alarm_jobs_carry_no_throttle(self):
        for name in RECOVERY_OR_ALARM:
            path = LAUNCHD / f"com.danielraffel.tartci.{name}.plist.template"
            self.assertEqual(throttles(path.read_text(encoding="utf-8")), [], name)

    def test_control_each_key_is_seen_and_a_comment_is_not(self):
        for key in THROTTLES:
            self.assertEqual(throttles(f"<dict><key>{key}</key><true/></dict>"), [key])
            self.assertEqual(throttles(f"<!-- <key>{key}</key> -->"), [])


if __name__ == "__main__":
    unittest.main()
