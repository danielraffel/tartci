#!/usr/bin/env python3
"""Tests for Git SHA-1 and SHA-256 object-ID boundaries."""

import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from git_object_id import full_object_id_pattern, is_full_object_id


class GitObjectIdTests(unittest.TestCase):
    def test_accepts_both_full_object_id_lengths(self) -> None:
        self.assertTrue(is_full_object_id("a" * 40))
        self.assertTrue(is_full_object_id("b" * 64))

    def test_rejects_near_miss_lengths(self) -> None:
        self.assertFalse(is_full_object_id("c" * 41))
        self.assertFalse(is_full_object_id("d" * 63))

    def test_abbreviated_pattern_does_not_match_a_sha256_prefix(self) -> None:
        import re

        pattern = re.compile(full_object_id_pattern(abbreviated=True))
        self.assertEqual(pattern.search("head:" + ("d" * 64)).group(), "d" * 64)
        self.assertEqual(pattern.search("head:" + ("e" * 39)).group(), "e" * 39)


if __name__ == "__main__":
    unittest.main()
