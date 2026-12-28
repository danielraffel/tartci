"""Shared test helpers: run the suite honestly under the hosts' Python.

Fleet hosts have two interpreters. launchd agents, the interval guard and the
tartci_toml_exec_or_python3 fallbacks run /usr/bin/python3, which is 3.9 and
has no tomllib; the profile-reading paths run under tartci_toml_python
(Homebrew 3.11+). The python-39-tests CI job runs every test module under 3.9,
so a test that needs tomllib must say so instead of failing there, and a test
that does not is proven to work on the hosts' Python.

    @testing_support.requires_tomllib        # one test or class
    testing_support.skip_module_without_tomllib()   # a whole module, at import

Python 3.9-safe.
"""

from __future__ import annotations

import os
import tempfile
import unittest

try:
    import tomllib  # noqa: F401
    HAVE_TOMLLIB = True
except ModuleNotFoundError:  # /usr/bin/python3 on the hosts is 3.9
    HAVE_TOMLLIB = False

REASON = "needs tomllib (Python 3.11+); the hosts' /usr/bin/python3 is 3.9"
requires_tomllib = unittest.skipUnless(HAVE_TOMLLIB, REASON)


RELEASE_CLASS = "vellum-build-macos-release"


def with_release_class(profile_text: str) -> str:
    """A host profile whose first Vellum lane also serves a release class.

    No checked-in profile serves one, so the tests of last_slot_yield's
    release_labels add it here: the first tier of the lane, and the list.
    """
    tier = '[[lane.tier]]\nlabel = "vellum-sterile-consumer"\n'
    end = "] }\nmin_queued_age_seconds"
    if tier not in profile_text or profile_text.count(end) != 1:
        raise AssertionError("the profile's Vellum lane no longer has the expected shape")
    labels = "".join(f'  "{label}",\n' for label in (
        "self-hosted", "macOS", "ARM64", "pulp-build", "pulp-build-vm", "pulp-build-merge-group"))
    return profile_text.replace(
        end, "], release_labels = [\n" + labels + end).replace(
        tier, f'[[lane.tier]]\nlabel = "{RELEASE_CLASS}"\n'
        'workflow = "Locked macOS GPU proof"\nrunner_group_id = 8\n\n' + tier, 1)


def skip_module_without_tomllib() -> None:
    """Skip the importing test module under Python < 3.11 (call before its imports)."""
    if not HAVE_TOMLLIB:
        raise unittest.SkipTest(REASON)


# lead_relay falls back to the installed fleet profile when this is unset; an
# empty value keeps every test off a real relay on a host whose profile sets one.
os.environ.setdefault("TARTCI_LEAD_RELAY_COMMAND", "")

# disk_available caches its macOS reading in a state file: keep tests off the
# real ~/.tartci state. (TARTCI_DISK_PURGEABLE=0 turns the reading off for a
# test that wants raw numbers only.)
os.environ.setdefault("TARTCI_DISK_CACHE_FILE",
                      os.path.join(tempfile.mkdtemp(prefix="tartci-test-disk-"),
                                   "disk-important-cache.json"))
