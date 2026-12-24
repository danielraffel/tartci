#!/usr/bin/env python3
"""A launchd job runs at full priority unless it is listed as able to wait.

Recovery and alarm jobs act when the host is loaded or a disk is busy, which is when launchd
holds back a job marked Background, niced or low-priority for I/O, and every
child it starts.
"""
import pathlib
import re
import unittest

LAUNCHD = pathlib.Path(__file__).resolve().parent.parent / "launchd"
THROTTLES = ("LowPriorityIO", "LowPriorityBackgroundIO", "Nice", "ProcessType")
# Periodic work that may run slowly; each carries a throttle key on purpose.
# Every other template, including a new one, must carry none.
MAY_WAIT = {
    "com.danielraffel.tartci.artifact-cache-refresh.plist.template",  # large fetches
    "com.danielraffel.tartci.reclaim.plist.template",  # yields disk to gate VMs
    "com.danielraffel.tartci.stranded-work.plist.template",  # only reports
}


def throttles(text):
    # Comments may name a key, and hold "--", which an XML parser refuses.
    body = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    return [k for k in THROTTLES if f"<key>{k}</key>" in body]


class JobPriority(unittest.TestCase):
    def test_only_listed_jobs_carry_a_throttle(self):
        templates = sorted(LAUNCHD.glob("*.plist.template"))
        self.assertEqual(MAY_WAIT - {p.name for p in templates}, set())
        for path in templates:
            if path.name not in MAY_WAIT:
                self.assertEqual(throttles(path.read_text(encoding="utf-8")), [], path.name)

    def test_control_each_key_is_seen_and_a_comment_is_not(self):
        for key in THROTTLES:
            self.assertEqual(throttles(f"<dict><key>{key}</key><true/></dict>"), [key])
            self.assertEqual(throttles(f"<!-- <key>{key}</key> -->"), [])


if __name__ == "__main__":
    unittest.main()
