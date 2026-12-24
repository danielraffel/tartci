#!/usr/bin/env python3
from __future__ import annotations

import testing_support  # noqa: E402
testing_support.skip_module_without_tomllib()
import plistlib
import json
import datetime as dt
import os
import re
import shutil
import tomllib
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import tartci_support_manifest as support_manifest
import network_profile as network
import macos_fleet_lanes as fleet
import job_claim
import macos_launcher_probe


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "profiles" / "m1-macos-fleet.toml"
HOST_CONFIGS = {
    "m1": ROOT / "profiles" / "m1-macos-fleet.toml",
    "studio": ROOT / "profiles" / "m3-macos-fleet.toml",
    "m5": ROOT / "profiles" / "m5-macos-fleet.toml",
    "m5studio": ROOT / "profiles" / "m5studio-macos-fleet.toml",
}
# The Pulp gate classes each host's pulp-gate serves.
GATE_CLASSES = {
    "m1": ["pulp-build-pr-head"],
}
BOTH_GATE_CLASSES = ["pulp-build-merge-group", "pulp-build-pr-head"]


def gate_classes(host_id: str) -> list[str]:
    return GATE_CLASSES.get(host_id, BOTH_GATE_CLASSES)


RUNNER_GROUP_IDS = {
    "Generous-Corp/pulp": 1,
    "danielraffel/spectr": 1,
    "Generous-Corp/forge": 11,
    "Generous-Corp/vellum": 8,
}


def write_support_manifest(root: Path, path: Path) -> None:
    path.write_text(json.dumps({
        "schema": 2,
        "repository": "https://github.com/danielraffel/tartci.git",
        "source_commit": "a" * 40,
        "members": [
            support_manifest.member(root, name)
            for name in sorted(support_manifest.filesystem_names(root))
        ],
    }))


def freeze_support_cohort(root: Path, manifest: Path) -> None:
    for name in support_manifest.filesystem_names(root):
        target = root / name
        target.chmod((target.stat().st_mode & 0o777) & ~0o222)
    manifest.chmod(0o444)
    for directory in [root, *root.rglob("*")]:
        if directory.is_dir() and not directory.is_symlink():
            directory.chmod(0o555)


def thaw_support_cohort(root: Path) -> None:
    for directory in [root, *root.rglob("*")]:
        if directory.is_dir() and not directory.is_symlink():
            directory.chmod(0o755)


def copy_support_cohort(root: Path) -> None:
    for name in sorted(support_manifest.filesystem_names(ROOT)):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)


def _ignore_host_disk(case: unittest.TestCase) -> None:
    """fleet_readiness reads the test host's own volumes (disk_pressure), so
    these readiness tests failed on m5studio once its home volume crossed the
    raw-free floor (17 GiB free, 2026-12-16). They test lane state, not the
    host's disk; test_disk_pressure_purgeable covers disk_pressure itself."""
    patcher = mock.patch.object(fleet, "disk_pressure", return_value=[])
    patcher.start()
    case.addCleanup(patcher.stop)


class MacosFleetLaneTests(unittest.TestCase):

    def test_spectr_guest_profiles_have_no_signing_paths(self):
        forbidden = r"(?i)(?:/secrets|Keychains|\.p8\b)"
        for path in fleet.fleet_profiles(ROOT):
            data = fleet.load(path)
            for lane in data["lane"]:
                with self.subTest(profile=path.name, lane=lane["id"]):
                    self.assertNotIn("spectr-release", lane["labels"])
                    self.assertNotRegex(json.dumps(fleet.lane_plist(data, lane)), forbidden)

    def test_profile_rejects_release_label_on_guest(self):
        source = (ROOT / "profiles/m5studio-macos-fleet.toml").read_text()
        for label in ("spectr-release", "Spectr-Release"):
            candidate = source.replace('"spectr-gate-fast"]', f'"spectr-gate-fast", "{label}"]')
            self.assertNotEqual(candidate, source)
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "profile.toml"
                path.write_text(candidate)
                with self.assertRaisesRegex(ValueError, "spectr-release requires a host-native runner"):
                    fleet.load(path)

    def setUp(self) -> None:
        _ignore_host_disk(self)

    def test_loaded_snapshot_subset_is_accepted_only_when_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            agents = Path(td)
            for name in ("one.plist", "two.plist"):
                (agents / name).write_bytes(b"x")
            receipt = {"plists": ["one.plist", "two.plist"]}
            args = (Path("r"), Path("c"), agents, Path("s"))
            with mock.patch.object(fleet, "verify_receipt", return_value=receipt), \
                 mock.patch.object(fleet, "_verify_loaded_output", return_value="ok"):
                self.assertEqual(
                    fleet.verify_loaded_snapshot(*args, {"one": "o"}, allow_subset=True),
                    {"one.plist": "ok"},
                )
                with self.assertRaises(ValueError):
                    fleet.verify_loaded_snapshot(*args, {"one": "o"})
                with self.assertRaises(ValueError):
                    fleet.verify_loaded_snapshot(
                        *args, {"one": "o", "stray": "o"}, allow_subset=True
                    )
                self.assertEqual(
                    set(fleet.verify_loaded_snapshot(*args, {"one": "o", "two": "o"})),
                    {"one.plist", "two.plist"},
                )
    def test_private_source_variables_are_rendered_into_lane_plists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            profiles = root / "profiles"
            supply = root / "fleet" / "advertised-labels.json"
            profiles.mkdir()
            (profiles / "canary-macos-fleet.toml").write_text(CONFIG.read_text())
            supply.parent.mkdir()
            source = fleet.fleet_source.FleetSource(root, profiles, supply, True)
            supply.write_text(json.dumps({
                "schema": "tartci.advertised-labels/v1",
                "generated_from": {
                    "repo": "ORG/private-fleet-authority",
                    "commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "profiles": ["profiles/canary-macos-fleet.toml"],
                    "profiles_sha256": source.profiles_sha256,
                },
                "registrations": [{}],
            }))
            fleet.fleet_source.write_marker(root, "ORG/private-fleet-authority", "a" * 40)
            with mock.patch.dict(os.environ, {
                "TARTCI_FLEET_SOURCE_ROOT": str(root),
                "TARTCI_FLEET_SOURCE_COMMIT": "a" * 40,
                "TARTCI_FLEET_SOURCE_REPOSITORY": "ORG/private-fleet-authority",
            }, clear=False):
                data = fleet.load(CONFIG)
                env = fleet.lane_plist(data, data["lane"][0])["EnvironmentVariables"]
            self.assertEqual(env["TARTCI_FLEET_SOURCE_ROOT"], str(root.resolve()))
            self.assertEqual(env["TARTCI_FLEET_SOURCE_COMMIT"], "a" * 40)
            self.assertEqual(env["TARTCI_FLEET_SOURCE_REPOSITORY"], "ORG/private-fleet-authority")
            self.assertEqual(env["TARTCI_ADVERTISED_LABELS"], str(supply.resolve()))
            self.assertEqual(env["TARTCI_JOB_CLAIM_SUPPLY"], str(supply.resolve()))

    def test_m3_worktree_cleanup_contract_is_dormant_and_rendered(self) -> None:
        data = fleet.load(HOST_CONFIGS["studio"])
        self.assertFalse(data["worktree_cleanup"]["apply"])
        for body in fleet.rendered_plists(data).values():
            env = plistlib.loads(body)["EnvironmentVariables"]
            cleanup_keys = {key for key in env if key.startswith("TARTCI_WORKTREE_CLEANUP_")}
            self.assertEqual(cleanup_keys, set())
        for profile in (HOST_CONFIGS["m1"], HOST_CONFIGS["m5"]):
            for body in fleet.rendered_plists(fleet.load(profile)).values():
                env = plistlib.loads(body)["EnvironmentVariables"]
                self.assertFalse(any(key.startswith("TARTCI_WORKTREE_CLEANUP_") for key in env))

    def test_enabled_cleanup_authority_renders_only_m3_pulp_slots(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/"m3.toml"; body=HOST_CONFIGS["studio"].read_text().replace("apply = false","apply = true")
            path.write_text(body); rendered=fleet.rendered_plists(fleet.load(path)); pulp_count=0
            for plist_body in rendered.values():
                env=plistlib.loads(plist_body)["EnvironmentVariables"]; keys={key for key in env if key.startswith("TARTCI_WORKTREE_CLEANUP_")}
                if env["TARTCI_QUEUE_LANE_ID"] in {"studio-pulp-gate","studio-pulp-gate-slot2"}:
                    pulp_count+=1; self.assertEqual(env["TARTCI_RUNNER_REPO"],"Generous-Corp/pulp"); self.assertIn("TARTCI_WORKTREE_CLEANUP_PROVIDER",keys)
                else: self.assertEqual(keys,set())
            self.assertEqual(pulp_count,2)

    def test_worktree_cleanup_rejected_outside_exact_m3_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "bad.toml"
            path.write_text(HOST_CONFIGS["studio"].read_text().replace(
                'provider = "merged-main-v1"', 'provider = "other"'
            ))
            with self.assertRaisesRegex(ValueError, "reviewed M3"):
                fleet.load(path)

    def _m3_with_cleanup(self, td: str, **values: object) -> Path:
        """The M3 profile with worktree_cleanup values replaced."""
        import re as _re
        body = HOST_CONFIGS["studio"].read_text()
        for key, value in values.items():
            literal = f'"{value}"' if isinstance(value, str) else str(value).lower()
            body, n = _re.subn(rf"(?m)^{key} = .*$", f"{key} = {literal}", body, count=1)
            self.assertEqual(1, n, key)
        path = Path(td) / "m3.toml"
        path.write_text(body)
        return path

    def test_worktree_cleanup_paths_come_from_the_profile_within_limits(self) -> None:
        tart_home = fleet.load(HOST_CONFIGS["studio"])["host"]["tart_home"]
        volume = "/".join(tart_home.split("/")[:3])       # this profile's /Volumes/<volume>
        with tempfile.TemporaryDirectory() as td:
            data = fleet.load(self._m3_with_cleanup(
                td, primary=f"{volume}/Src/team/pulp", prefix=f"{volume}/Src",
                max_trees=2, max_gib=64, timeout_seconds=60, cooldown_seconds=7200))
            self.assertEqual(f"{volume}/Src/team/pulp", data["worktree_cleanup"]["primary"])
            for values, pattern in (
                    ({"prefix": volume, "primary": f"{volume}/pulp"}, "below an external volume root"),
                    # The volume root itself, with a primary deep enough on its own.
                    ({"prefix": volume, "primary": f"{volume}/Src/pulp"}, "below an external volume root"),
                    ({"prefix": f"{volume}/Src", "primary": f"{volume}/Other/pulp"}, "inside"),
                    ({"prefix": f"{volume}/Src", "primary": f"{volume}/Src"}, "below an external volume root"),
                    ({"prefix": "/Users/example/Code", "primary": "/Users/example/Code/pulp"},
                     "below an external volume root"),
                    ({"prefix": f"{volume}/Src/..", "primary": f"{volume}/Src/../pulp"},
                     "below an external volume root"),
                    ({"prefix": "/Volumes/OtherVolume/Src", "primary": "/Volumes/OtherVolume/Src/pulp"},
                     "same volume as host.tart_home"),
                    ({"max_trees": 9}, "max_trees must be an integer from 1 to 8"),
                    ({"max_gib": 513}, "max_gib must be an integer from 1 to 512"),
                    ({"timeout_seconds": 301}, "timeout_seconds must be an integer from 1 to 300"),
                    ({"max_trees": 0}, "max_trees must be an integer from 1 to 8"),
                    ({"cooldown_seconds": 3599}, "cooldown_seconds must be an integer from 3600"),
                    ({"repo": "Generous-Corp/forge"}, "reviewed M3"),
                    ({"main_ref": "origin/other"}, "reviewed M3")):
                with self.subTest(values=values):
                    with self.assertRaisesRegex(ValueError, pattern):
                        fleet.load(self._m3_with_cleanup(td, **values))

    def test_worktree_cleanup_stays_on_the_m3_host(self) -> None:
        body = HOST_CONFIGS["studio"].read_text()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m3.toml"
            path.write_text(body.replace('id = "studio"', 'id = "elsewhere"', 1))
            with self.assertRaisesRegex(ValueError, "private M3 profile"):
                fleet.load(path)

    def test_enabled_cleanup_renders_the_tart_store_it_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m3.toml"
            path.write_text(HOST_CONFIGS["studio"].read_text().replace("apply = false", "apply = true"))
            data = fleet.load(path)
            stores = {plistlib.loads(body)["EnvironmentVariables"].get("TARTCI_WORKTREE_CLEANUP_TART_HOME")
                      for body in fleet.rendered_plists(data).values()}
        self.assertEqual({None, data["host"]["tart_home"]}, stores)

    def test_build_disagreement_table_is_accepted_and_policed(self) -> None:
        self.assertIs(fleet.load(HOST_CONFIGS["studio"])["build_disagreement"]["enabled"], True)
        body = HOST_CONFIGS["studio"].read_text()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m3.toml"
            for bad, pattern in (("enabled = true\nreset = true", "unknown build_disagreement"),
                                 ('enabled = "yes"', "must be a boolean")):
                path.write_text(body.replace("[build_disagreement]\nenabled = true",
                                             "[build_disagreement]\n" + bad))
                with self.assertRaisesRegex(ValueError, pattern):
                    fleet.load(path)

    def test_leases_table_is_canaried_on_m5_only_and_policed(self) -> None:
        # m5 carries the table explicitly (baseline: off) so the canary flip is one line.
        self.assertIn(fleet.load(HOST_CONFIGS["m5"])["leases"]["rank_vm_waiters"], (True, False))
        for host, path in HOST_CONFIGS.items():
            if host not in ("m5", "m5studio"):
                # Only slot_priority is shipped elsewhere; ranked waiters stay
                # on hosts that serve the VM fleet.
                self.assertNotIn("rank_vm_waiters", fleet.load(path).get("leases", {}), host)
        body = HOST_CONFIGS["m5"].read_text()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m5.toml"
            for bad, pattern in (("rank_vm_waiters = true\nextra = 1", "unknown leases"),
                                 ('rank_vm_waiters = "yes"', "must be a boolean"),
                                 ("rank_vm_waiters = true\nwaiter_fresh_secs = 5",
                                  "from 30 to 600")):
                mutated = re.sub(r"(?m)^rank_vm_waiters = \w+$", lambda _m: bad, body, count=1)
                self.assertNotEqual(mutated, body, "control: the leases value was rewritten")
                path.write_text(mutated)
                with self.assertRaisesRegex(ValueError, pattern):
                    fleet.load(path)

    def test_last_slot_yield_renders_on_both_supervisors(self) -> None:
        import plistlib
        rendered = fleet.rendered_plists(fleet.load(HOST_CONFIGS["m5"]))
        envs = {name: plistlib.loads(body)["EnvironmentVariables"]
                for name, body in rendered.items() if ".m5.vellum-gate" in name}
        slot2 = next(env for name, env in envs.items() if name.endswith(".slot2.plist"))
        slot1 = next(env for name, env in envs.items() if not name.endswith(".slot2.plist"))
        for env in (slot1, slot2):
            self.assertEqual(env["TARTCI_YIELD_TO_REPO"], "Generous-Corp/pulp")
            self.assertEqual(env["TARTCI_YIELD_TO_WORKFLOW_NAME"], "Build and Test")
            self.assertNotIn("pulp-build-merge-group", env["TARTCI_YIELD_TO_LABELS"].split(","))
            self.assertEqual(env["TARTCI_YIELD_LAST_SLOT_ONLY"], "1")
        body = HOST_CONFIGS["m5"].read_text()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m5.toml"
            for old, new, pattern in (
                    ('repo = "Generous-Corp/pulp", workflow = "Build and Test", labels',
                     'repo = "pulp", workflow = "Build and Test", labels', "last_slot_yield must"),
                    ("supervisors = 2\n# A supervisor whose boot", "supervisors = 1\n# A supervisor whose boot",
                     "needs supervisors = 2"),
                    ("supervisors = 2\n# A supervisor whose boot", "supervisors = 2\nwarm_vm = true\n# A supervisor whose boot",
                     "cannot be combined with warm_vm")):
                mutated = body.replace(old, new, 1)
                self.assertNotEqual(mutated, body, f"control: {old!r} was rewritten")
                path.write_text(mutated)
                with self.assertRaisesRegex(ValueError, pattern):
                    fleet.load(path)

    def test_m5studio_merge_group_yield_renders_and_validates(self) -> None:
        import plistlib
        rendered = fleet.rendered_plists(fleet.load(HOST_CONFIGS["m5studio"]))
        envs = [plistlib.loads(body)["EnvironmentVariables"]
                for name, body in rendered.items() if ".m5studio.vellum-gate" in name]
        self.assertEqual(len(envs), 2)
        for env in envs:
            merge_group = env["TARTCI_YIELD_TO_LABELS_MERGE_GROUP"].split(",")
            # A Vellum merge group no longer yields the last slot to a Pulp
            # merge group (2026-12-16); slot priority decides between them.
            self.assertEqual(merge_group,
                             ["self-hosted", "macOS", "ARM64", "pulp-build", "pulp-build-vm"])
            self.assertNotIn("pulp-build-merge-group", merge_group)
            self.assertNotIn("pulp-build-pr-head", merge_group)
            self.assertIn("pulp-build-pr-head", env["TARTCI_YIELD_TO_LABELS"].split(","))
        # Control: a lane without the key renders no narrower set.
        m5 = fleet.rendered_plists(fleet.load(HOST_CONFIGS["m5"]))
        for name, body in m5.items():
            if ".m5.vellum-gate" in name:
                self.assertNotIn("TARTCI_YIELD_TO_LABELS_MERGE_GROUP",
                                 plistlib.loads(body)["EnvironmentVariables"])
        body = HOST_CONFIGS["m5studio"].read_text()
        key = '], merge_group_labels = [\n  "self-hosted",\n  "macOS",\n  "ARM64",\n'
        self.assertIn(key, body)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m5studio.toml"
            for old, new in (
                    # Not a subset of labels: it could widen the yield.
                    ('  "pulp-build-vm",\n], release_labels',
                     '  "pulp-build-vm",\n  "pulp-other",\n], release_labels'),
                    # Missing a required base label.
                    (key, '], merge_group_labels = [\n  "macOS",\n  "ARM64",\n'),
                    # Duplicate labels.
                    (key, key + '  "ARM64",\n')):
                mutated = body.replace(old, new, 1)
                self.assertNotEqual(mutated, body, f"control: {old!r} was rewritten")
                path.write_text(mutated)
                with self.assertRaisesRegex(ValueError, "merge_group_labels must"):
                    fleet.load(path)

    def test_the_validator_checks_release_labels(self) -> None:
        key = '], release_labels = [\n  "self-hosted",\n  "macOS",\n  "ARM64",\n'
        for host in ("m5", "m5studio"):
            body = HOST_CONFIGS[host].read_text()
            self.assertEqual(body.count(key), 1)
            with tempfile.TemporaryDirectory() as td:
                path = Path(td) / f"{host}.toml"
                path.write_text(body)
                fleet.load(path)  # control: the shipped list is accepted
                for new in ('], release_labels = [\n  "macOS",\n  "ARM64",\n',
                            key + '  "ARM64",\n',
                            key + '  "pulp-build-pr-head",\n'):
                    path.write_text(body.replace(key, new, 1))
                    with self.assertRaisesRegex(ValueError, "release_labels must"):
                        fleet.load(path)
                # No release tier: the list would never be used.
                path.write_text(body.replace('"vellum-build-macos-release"',
                                             '"vellum-build-macos-tagged"'))
                with self.assertRaisesRegex(ValueError, "release_labels must"):
                    fleet.load(path)

    def test_m3_vellum_gate_runs_two_supervisors(self) -> None:
        # m3's two Vellum slots are two one-supervisor lanes, because a legacy
        # lane has one strict tier order: vellum-gate serves merge groups
        # first, vellum-gate-pr serves PR heads first.
        lanes = {lane["id"]: lane for lane in fleet.load(HOST_CONFIGS["studio"])["lane"]}
        merge_first, pr_first = lanes["vellum-gate"], lanes["vellum-gate-pr"]
        self.assertEqual(merge_first["supervisors"], 1)
        self.assertEqual(pr_first["supervisors"], 1)
        # Each 7-core Vellum lease fits alone in m3's 12-core non-gate budget,
        # so lease-fit keeps the two one-supervisor lanes from occupying both
        # macOS slots while Pulp has gate demand.
        self.assertEqual(merge_first["vm_cores"], 7)
        self.assertEqual(pr_first["vm_cores"], 7)
        self.assertEqual(
            [tier["label"] for tier in merge_first["tier"]],
            ["vellum-build-macos-release", "vellum-sterile-consumer",
             "vellum-build-macos-merge-group", "vellum-build-macos"])
        self.assertEqual(
            [tier["label"] for tier in pr_first["tier"]],
            ["vellum-build-macos-release", "vellum-sterile-consumer",
             "vellum-build-macos", "vellum-build-macos-merge-group"])
        # Apart from the id, the tier order, the retired slot-2 agent and the
        # discovery-budget settings (only vellum-gate carries them, see
        # test_m3_vellum_lanes_share_one_forced_discovery_allowance) the two
        # lanes are identical.
        skip = ("id", "tier", "replaces_launchd_labels", "refresh_after_every_serve",
                "forced_discoveries_per_hour", "pr_class_yield_to_merge_group",
                "merge_group_grace_secs")
        strip = lambda lane: {k: v for k, v in lane.items() if k not in skip}
        self.assertEqual(strip(merge_first), strip(pr_first))

    def test_m5studio_vellum_gate_yields_last_slot_to_pulp(self) -> None:
        import plistlib

        lane = next(
            lane for lane in fleet.load(HOST_CONFIGS["m5studio"])["lane"]
            if lane["id"] == "vellum-gate"
        )
        self.assertEqual(lane["supervisors"], 2)
        self.assertEqual(
            lane["last_slot_yield"],
            {
                "repo": "Generous-Corp/pulp",
                "workflow": "Build and Test",
                "labels": [
                    "self-hosted",
                    "macOS",
                    "ARM64",
                    "pulp-build",
                    "pulp-build-vm",
                    "pulp-gate-fast",
                    "pulp-build-pr-head",
                    "pulp-build-merge-group",
                ],
                "merge_group_labels": [
                    "self-hosted",
                    "macOS",
                    "ARM64",
                    "pulp-build",
                    "pulp-build-vm",
                ],
                "release_labels": [
                    "self-hosted",
                    "macOS",
                    "ARM64",
                    "pulp-build",
                    "pulp-build-vm",
                    "pulp-build-merge-group",
                ],
            },
        )
        rendered = fleet.rendered_plists(fleet.load(HOST_CONFIGS["m5studio"]))
        envs = {
            name: plistlib.loads(body)["EnvironmentVariables"]
            for name, body in rendered.items()
            if ".m5studio.vellum-gate" in name
        }
        self.assertEqual(len(envs), 2)
        for env in envs.values():
            self.assertEqual(env["TARTCI_YIELD_TO_REPO"], "Generous-Corp/pulp")
            self.assertEqual(env["TARTCI_YIELD_LAST_SLOT_ONLY"], "1")

    def test_m3_vellum_lanes_share_one_forced_discovery_allowance(self) -> None:
        # forced_discoveries_per_hour is a fleet-wide Vellum share that
        # queue_scan.py's API budget check has headroom for (about 9). Summed over
        # every lane of one repo on this host it must stay within that budget,
        # and must not exceed what vellum-gate alone requests.
        import queue_scan
        lanes = fleet.load(HOST_CONFIGS["studio"])["lane"]
        vellum = [lane for lane in lanes if lane["repo"] == "Generous-Corp/vellum"]
        self.assertEqual({lane["id"] for lane in vellum}, {"vellum-gate", "vellum-gate-pr"})
        total = sum(lane.get("forced_discoveries_per_hour", 0) for lane in vellum)
        self.assertEqual(total, 8)
        defaults = queue_scan.BUDGET_DEFAULTS
        calls = queue_scan.fleet_discovery_calls_per_hour(
            discovery_ttl=defaults["TARTCI_QUEUE_DISCOVERY_TTL_SECS"],
            maximum_calls=queue_scan.scan_maximum_calls(
                defaults["TARTCI_QUEUE_RUN_PAGES"], defaults["TARTCI_QUEUE_JOB_FETCHES"]),
            expected_fleet_hosts=defaults["TARTCI_QUEUE_EXPECTED_FLEET_HOSTS"],
            expected_discovery_namespaces=defaults["TARTCI_QUEUE_EXPECTED_DISCOVERY_NAMESPACES"],
            forced_discoveries_per_hour=total,
        )
        self.assertLessEqual(calls, defaults["TARTCI_QUEUE_FLEET_API_BUDGET_PER_HOUR"])
        # Control: repeating vellum-gate's 8 on the second lane doubles it past the budget.
        calls_doubled = queue_scan.fleet_discovery_calls_per_hour(
            discovery_ttl=defaults["TARTCI_QUEUE_DISCOVERY_TTL_SECS"],
            maximum_calls=queue_scan.scan_maximum_calls(
                defaults["TARTCI_QUEUE_RUN_PAGES"], defaults["TARTCI_QUEUE_JOB_FETCHES"]),
            expected_fleet_hosts=defaults["TARTCI_QUEUE_EXPECTED_FLEET_HOSTS"],
            expected_discovery_namespaces=defaults["TARTCI_QUEUE_EXPECTED_DISCOVERY_NAMESPACES"],
            forced_discoveries_per_hour=2 * total,
        )
        self.assertGreater(calls_doubled, defaults["TARTCI_QUEUE_FLEET_API_BUDGET_PER_HOUR"])

    def test_vellum_pr_lane_restrictions_the_rollout_doc_states_are_enforced(self) -> None:
        # docs/assignment-v2-rollout.md says Vellum's PR-first slot is a second
        # legacy lane because: per-slot order exists only on event-class-v2, and
        # an event-class-v2 lane refuses short_jobs and refresh_after_every_serve.
        # (The group-8 claim is enforced by the "event-class-v2 requires
        # repository-scoped registration" check in validate_lane, which the
        # doc links; it sits behind the tier-shape check, so it is not mutated here.)
        base = HOST_CONFIGS["studio"].read_text()
        anchor = 'id = "vellum-gate-pr"\n'
        self.assertEqual(base.count(anchor), 1)
        section = base[base.index(anchor):]
        lane_end = section.index("# The support LaunchAgents")
        lane_text = section[:lane_end]

        def with_lane(new_lane_text: str) -> str:
            return base.replace(lane_text, new_lane_text, 1)

        slot_order = ('assignment_slot_tier_order = { 1 = ["vellum-sterile-consumer", '
                      '"vellum-build-macos", "vellum-build-macos-merge-group"] }\n')
        v2 = 'assignment_mode = "event-class-v2"\n'
        cases = {
            "per-slot order on a legacy lane": (anchor + slot_order, "assignment_slot_tier_order"),
            "short_jobs on a v2 lane": (anchor + v2, "short_jobs needs a queue_scan lane"),
            "refresh on a v2 lane": (
                anchor + v2 + "refresh_after_every_serve = true\nforced_discoveries_per_hour = 8\n",
                "refresh_after_every_serve must be a boolean",
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, (injected, message) in cases.items():
                with self.subTest(name=name):
                    mutated = lane_text.replace(anchor, injected, 1)
                    if name == "refresh on a v2 lane":
                        mutated = mutated.replace("short_jobs = ", "# short_jobs = ", 1)
                    self.assertNotEqual(mutated, lane_text)
                    path = Path(td) / "mutated.toml"
                    path.write_text(with_lane(mutated))
                    with self.assertRaises(ValueError) as caught:
                        fleet.load(path)
                    self.assertIn(message, str(caught.exception))

    def test_m3_vellum_gate_pr_retires_the_old_slot2_agent(self) -> None:
        # vellum-gate no longer renders .slot2. Self-update stops that agent and
        # pool on never re-enables it, so _demand_spawn fails closed and rolls
        # back unless the install receipt lists it in retired_launchd_labels,
        # which comes only from replaces_launchd_labels.
        old_slot2 = "com.danielraffel.tartci.tart-runner-macos-fleet.studio.vellum-gate.slot2"
        data = fleet.load(HOST_CONFIGS["studio"])
        lanes = {lane["id"]: lane for lane in data["lane"]}
        self.assertEqual(lanes["vellum-gate-pr"]["replaces_launchd_labels"], [old_slot2])
        self.assertEqual(lanes["vellum-gate"]["replaces_launchd_labels"], [])
        self.assertIn(old_slot2, fleet.replacements(data))
        rendered = fleet.rendered_plists(data)
        self.assertFalse(any(old_slot2 in name for name in rendered), sorted(rendered))
        self.assertTrue(any("studio.vellum-gate-pr" in name for name in rendered))

    def test_removed_managed_lane_is_retired_but_rendered_and_unmanaged_are_not(self) -> None:
        data = fleet.load(HOST_CONFIGS["m5"])
        rendered = fleet.rendered_plists(data)
        rendered_name = next(iter(rendered))
        removed = "com.danielraffel.tartci.tart-runner-macos-fleet.m5.pulp-release.plist"
        self.assertNotIn(removed, rendered)
        retired = fleet.retired_managed_labels(data, {
            removed, rendered_name, "com.example.unmanaged.plist",
        })
        self.assertIn(removed.removesuffix(".plist"), retired)
        self.assertNotIn(rendered_name.removesuffix(".plist"), retired)
        self.assertNotIn("com.example.unmanaged", retired)

    def test_legacy_replacement_labels_are_kept_and_accepted_by_the_receipt(self) -> None:
        legacy = "com.danielraffel.pulp.tart-runner"
        data = fleet.load(HOST_CONFIGS["m5"])
        data["lane"][0]["replaces_launchd_labels"] = [legacy, "com.example.unmanaged"]
        retired = fleet.retired_managed_labels(data, {"com.example.other.plist"})
        self.assertIn(legacy, retired)
        self.assertNotIn("com.example.unmanaged", retired)
        self.assertNotIn("com.example.other", retired)
        # verify_receipt must accept a pre-change receipt listing a legacy label.
        self.assertTrue(fleet.is_retirable_label(legacy))
        self.assertFalse(fleet.is_retirable_label("com.example.unmanaged"))
        # Pre-change receipts keep lane order, which need not be sorted.
        source = Path(fleet.__file__).read_text()
        self.assertNotIn("recorded_retired != sorted(set(recorded_retired))", source)

    def test_vm_slot_lending_is_a_policed_boolean_on_the_m5_canary(self) -> None:
        self.assertIs(fleet.load(HOST_CONFIGS["m5"])["leases"]["vm_slot_lending"], True)
        vellum = next(lane for lane in fleet.load(HOST_CONFIGS["m5"])["lane"]
                      if lane["id"] == "vellum-gate")
        self.assertEqual(vellum["supervisors"], 2)
        body = HOST_CONFIGS["m5"].read_text()
        mutated = re.sub(r"(?m)^vm_slot_lending = \w+$", "vm_slot_lending = 1", body, count=1)
        self.assertNotEqual(mutated, body, "control: the vm_slot_lending value was rewritten")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m5.toml"
            path.write_text(mutated)
            with self.assertRaisesRegex(ValueError, "vm_slot_lending must be a boolean"):
                fleet.load(path)

    def test_every_host_profile_turns_slot_priority_on_and_the_reader_sees_it(self) -> None:
        import host_profile
        for host, path in HOST_CONFIGS.items():
            self.assertEqual(fleet.load(path)["leases"]["slot_priority"], "on", host)
            with tempfile.TemporaryDirectory() as td:
                installed = Path(td) / "macos-fleet-profile.toml"
                installed.write_text(path.read_text())
                settings = host_profile.lease_policy_settings(str(installed))
            self.assertEqual(settings["slot_priority"], "on", host)
            self.assertEqual(settings["slot_priority_promote_after_secs"], 2700, host)
        # Control: a profile without the key reads off.
        with tempfile.TemporaryDirectory() as td:
            bare = Path(td) / "p.toml"
            bare.write_text("[host]\n")
            self.assertEqual(host_profile.lease_policy_settings(str(bare))["slot_priority"], "off")
        body = HOST_CONFIGS["m1"].read_text()
        bad = body.replace('slot_priority = "on"', 'slot_priority = "maybe"', 1)
        self.assertNotEqual(bad, body)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m1.toml"
            path.write_text(bad)
            with self.assertRaisesRegex(ValueError, "slot_priority"):
                fleet.load(path)

    def test_external_volume_profile_uses_stable_signed_resident_launcher(self) -> None:
        data = fleet.load(HOST_CONFIGS["studio"])
        rendered = fleet.rendered_plists(data)
        for body in rendered.values():
            value = plistlib.loads(body)
            arguments = value["ProgramArguments"]
            self.assertEqual(
                arguments,
                [
                    "/Users/danielraffel/.local/libexec/TartCILauncher.app/Contents/MacOS/tartci-launcher",
                    "--lane",
                    value["EnvironmentVariables"]["TARTCI_QUEUE_LANE_ID"],
                ],
            )

    def test_every_profile_renders_lanes_with_a_stable_privacy_identity(self) -> None:
        import launchd_identity_lint
        seen = 0
        for name, config in HOST_CONFIGS.items():
            for body in fleet.rendered_plists(fleet.load(config)).values():
                program = launchd_identity_lint.program_of(plistlib.loads(body))
                verdict = launchd_identity_lint.classify_static(program)
                with self.subTest(host=name, program=program):
                    self.assertIn(verdict["kind"], ("launcher", "platform"), verdict)
                seen += 1
        self.assertGreater(seen, len(HOST_CONFIGS), "every host rendered its lanes")

    def test_external_volume_profile_fails_closed_without_launch_helper(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m3.toml"
            body = HOST_CONFIGS["studio"].read_text()
            start = body.index("[launch_helper]\n")
            end = body.index("[stacked_images]\n", start)
            path.write_text(body[:start] + body[end:])
            with self.assertRaisesRegex(ValueError, "external-volume"):
                fleet.load(path)

    def test_launcher_accepts_a_differently_named_external_volume(self) -> None:
        """m5studio keeps its store on /Volumes/Atelier, not Workshop."""
        data = fleet.load(ROOT / "profiles" / "m5studio-macos-fleet.toml")
        self.assertEqual(data["host"]["tart_home"], "/Volumes/Atelier/VMs")
        self.assertEqual(
            data["launch_helper"]["approval_sha256_path"],
            "/Users/danielraffel/.config/tartci/m5studio-launcher-approved.sha256")
        self.assertNotIn("worktree_cleanup", data)
        self.assertNotIn("build_disagreement", data)
        self.assertEqual(data["reclaim"]["repo"], "/Volumes/Atelier/Code/pulp")

    def test_launcher_rejects_a_store_at_the_volume_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m3.toml"
            path.write_text(HOST_CONFIGS["studio"].read_text().replace(
                'tart_home = "/Volumes/Workshop/VMs"', 'tart_home = "/Volumes/Workshop"'
            ))
            with self.assertRaisesRegex(ValueError, "below an external volume root"):
                fleet.load(path)

    def test_launcher_approval_path_stays_in_the_private_config_dir(self) -> None:
        body = HOST_CONFIGS["studio"].read_text()
        for bad in ("/Users/danielraffel/m3-launcher-approved.sha256",
                    "/Users/danielraffel/.config/tartci/m3-approved.sha256",
                    "/Users/danielraffel/.config/tartci/../m3-launcher-approved.sha256"):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as td:
                path = Path(td) / "m3.toml"
                path.write_text(body.replace(
                    "/Users/danielraffel/.config/tartci/m3-launcher-approved.sha256", bad))
                with self.assertRaisesRegex(ValueError, "approval_sha256_path"):
                    fleet.load(path)

    def test_launchd_context_probe_is_bounded_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            config = root / "m3.toml"
            config.write_text(
                HOST_CONFIGS["studio"].read_text()
                .replace("/Users/danielraffel", str(home))
            )
            helper = {
                "path": str(home / ".local/libexec/tartci-launcher"),
                "sha256": "a" * 64,
                "designated_requirement_sha256": "b" * 64,
            }
            missing = subprocess.CompletedProcess(
                [], 113, "", "Could not find service\n"
            )
            ok = subprocess.CompletedProcess([], 0, "", "")
            terminal = subprocess.CompletedProcess(
                [], 0, "state = exited\nlast exit code = 0\n", ""
            )
            with mock.patch.object(fleet, "verify_receipt", return_value={
                "launch_helper": helper,
            }), mock.patch.object(
                macos_launcher_probe.subprocess, "run",
                side_effect=[missing, ok, ok, terminal, ok],
            ) as run:
                result = fleet.probe_launch_helper(
                    Path("receipt"), config, root / "agents", root / "support"
                )
            self.assertTrue(result["passed"])
            self.assertEqual(result["path"], "/Volumes/Workshop/VMs")
            self.assertEqual(run.call_args_list[-1].args[0][1], "bootout")
            # launchd can defer the probe's RunAtLoad launch indefinitely on a
            # busy host, so it is kickstarted right after bootstrap.
            verbs = [call.args[0][1] for call in run.call_args_list]
            self.assertEqual(verbs[verbs.index("bootstrap") + 1], "kickstart")

            cleanup_failed = subprocess.CompletedProcess(
                [], 5, "", "bootout failed\n"
            )
            with mock.patch.object(fleet, "verify_receipt", return_value={
                "launch_helper": helper,
            }), mock.patch.object(
                macos_launcher_probe.subprocess, "run",
                side_effect=[missing, ok, ok, terminal, cleanup_failed],
            ):
                with self.assertRaisesRegex(ValueError, "could not remove"):
                    fleet.probe_launch_helper(
                        Path("receipt"), config, root / "agents", root / "support"
                    )

            probe_failed = subprocess.CompletedProcess(
                [], 0, "state = exited\nlast exit code = 74\n", ""
            )
            with mock.patch.object(fleet, "verify_receipt", return_value={
                "launch_helper": helper,
            }), mock.patch.object(
                macos_launcher_probe.subprocess, "run",
                side_effect=[missing, ok, ok, probe_failed, cleanup_failed],
            ):
                with self.assertRaisesRegex(
                    ValueError, "exited 74; .*could not remove"
                ):
                    fleet.probe_launch_helper(
                        Path("receipt"), config, root / "agents", root / "support"
                    )

    def test_exit_timeout_accepts_live_macos26_and_macos27_renderings(self) -> None:
        self.assertTrue(fleet._loaded_exit_timeout_matches(
            "\texit timeout = 30 seconds\n", 30
        ))
        self.assertTrue(fleet._loaded_exit_timeout_matches(
            "\texit timeout = 30\n", 30
        ))
        self.assertFalse(fleet._loaded_exit_timeout_matches(
            "\texit timeout = 31\n", 30
        ))

    def test_persistent_plist_records_require_safe_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            label = "actions.runner.owner.repo.preamble"
            path = root / f"{label}.plist"
            path.write_bytes(plistlib.dumps({"Label": label}))
            path.chmod(0o644)
            data = {"host": {"persistent_runner_labels": [label]}}
            self.assertEqual(
                0o644,
                fleet.persistent_plist_records(data, root)[path.name]["mode"],
            )
            path.chmod(0o600)
            self.assertEqual(
                0o600,
                fleet.persistent_plist_records(data, root)[path.name]["mode"],
            )
            path.chmod(0o666)
            with self.assertRaisesRegex(ValueError, "group/world-writable"):
                fleet.persistent_plist_records(data, root)
            path.chmod(0o644)
            with mock.patch.object(fleet.os, "getuid", return_value=os.getuid() + 1):
                with self.assertRaisesRegex(ValueError, "owned by the caller"):
                    fleet.persistent_plist_records(data, root)
            path.unlink()
            target = root / "target.plist"
            target.write_bytes(plistlib.dumps({"Label": label}))
            path.symlink_to(target)
            with self.assertRaisesRegex(ValueError, "unavailable"):
                fleet.persistent_plist_records(data, root)

    def test_persistent_loaded_verifier_binds_keepalive_and_exact_environment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            agents = Path(td)
            name = "actions.runner.owner.repo.preamble.plist"
            label = name.removesuffix(".plist")
            value = {
                "Label": label,
                "ProgramArguments": ["/usr/bin/true", "--serve"],
                "WorkingDirectory": "/tmp/work",
                "StandardOutPath": "/tmp/out",
                "StandardErrorPath": "/tmp/err",
                "EnvironmentVariables": {"RUNNER_ALLOW_RUNASROOT": "0"},
                "ProcessType": "Interactive",
                "SessionCreate": True,
                "RunAtLoad": True,
            }
            payload = plistlib.dumps(value)
            output = (
                "\tstate = running\n"
                "\tpid = 4242\n"
                f"\tpath = {agents / name}\n"
                "\tprogram = /usr/bin/true\n"
                "\targuments = {\n\t\t/usr/bin/true\n\t\t--serve\n\t}\n"
                "\tworking directory = /tmp/work\n"
                "\tstdout path = /tmp/out\n"
                "\tstderr path = /tmp/err\n"
                "\texit timeout = 5 seconds\n"
                "\tenvironment = {\n"
                "\t\tRUNNER_ALLOW_RUNASROOT => 0\n"
                "\t\tOSLogRateLimit => 64\n"
                f"\t\tXPC_SERVICE_NAME => {label}\n"
                "\t}\n"
                "\tspawn type = interactive (4)\n"
                "\tproperties = runatload | creates session | inferred program\n"
            )
            fleet._verify_persistent_loaded_output(name, payload, output, agents)
            with self.assertRaisesRegex(ValueError, "is not running"):
                fleet._verify_persistent_loaded_output(
                    name,
                    payload,
                    output.replace("state = running", "state = exited"),
                    agents,
                )
            with self.assertRaisesRegex(ValueError, "no numeric pid"):
                fleet._verify_persistent_loaded_output(
                    name,
                    payload,
                    output.replace("\tpid = 4242\n", ""),
                    agents,
                )
            with self.assertRaisesRegex(ValueError, "keepalive does not match"):
                fleet._verify_persistent_loaded_output(
                    name,
                    payload,
                    output.replace(
                        "properties = runatload",
                        "properties = keepalive | runatload",
                    ),
                    agents,
                )
            with self.assertRaisesRegex(ValueError, "session creation does not match"):
                fleet._verify_persistent_loaded_output(
                    name,
                    payload,
                    output.replace(" | creates session", ""),
                    agents,
                )
            with self.assertRaisesRegex(ValueError, "process type does not match"):
                fleet._verify_persistent_loaded_output(
                    name,
                    payload,
                    output.replace("spawn type = interactive (4)", "spawn type = background (3)"),
                    agents,
                )
            with self.assertRaisesRegex(ValueError, "exit timeout does not match"):
                fleet._verify_persistent_loaded_output(
                    name,
                    payload,
                    output.replace("exit timeout = 5", "exit timeout = 6"),
                    agents,
                )
            with self.assertRaisesRegex(ValueError, "environment does not match"):
                fleet._verify_persistent_loaded_output(
                    name,
                    payload,
                    output.replace(
                        "\t}\n\tspawn type",
                        "\t\tTARTCI_UNRECEIPTED => 1\n\t}\n\tspawn type",
                    ),
                    agents,
                )

    def test_readiness_requires_receipted_persistent_runner_loaded(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agents = root / "agents"
            agents.mkdir()
            dynamic = "dynamic"
            persistent = "actions.runner.owner.repo.preamble"
            state_dir = root / "state"
            state_dir.mkdir()
            start = "Mon Sep  1 00:00:00 2026"
            (state_dir / "dynamic.state.json").write_text(json.dumps({
                "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
                "supervisor_pid": "101",
                "supervisor_pid_started_at": start,
            }))
            (agents / f"{dynamic}.plist").write_bytes(plistlib.dumps({
                "EnvironmentVariables": {
                    "HOME": str(root), "TARTCI_STATE_DIR": str(state_dir),
                },
            }))
            (agents / f"{persistent}.plist").write_text("persistent")
            receipt = {
                "plists": {f"{dynamic}.plist": "a"},
                "persistent_plists": {f"{persistent}.plist": {}},
                "retired_launchd_labels": [],
            }
            running = subprocess.CompletedProcess(
                [], 0, "state = running\npid = 101\n", ""
            )
            missing = subprocess.CompletedProcess(
                [], 113, "", "Could not find service\n"
            )
            process_table = subprocess.CompletedProcess(
                [], 0,
                f"101 1 {start} bash {root}/.local/share/tartci-generations/current/providers/tart-macos/runner.sh --loop\n",
                "",
            )
            domain = subprocess.CompletedProcess([], 0, "", "")
            args = (Path("receipt"), Path("config"), agents, Path("support"))
            with mock.patch.object(fleet, "verify_receipt", return_value=receipt), \
                 mock.patch.object(
                     fleet.subprocess, "run",
                     side_effect=[running, missing, process_table, domain],
                 ), \
                 mock.patch.object(fleet, "verify_loaded_snapshot", return_value={}):
                value = fleet.fleet_readiness(
                    *args, participating=True, pool_state="on"
                )
            self.assertFalse(value["fleet_ready"])
            self.assertIn(
                "unloaded_service", {item["code"] for item in value["problems"]}
            )

    def test_a_supervisor_with_a_stale_vm_state_and_a_fresh_heartbeat_is_ready(self) -> None:
        # A Linux supervisor holding a VM owns two state files. The VM's sorts
        # first and is only written at job start, so a long job made the lane
        # read heartbeat_stale while its persistent heartbeat was current.
        start = "Mon Sep  1 00:00:00 2026"
        now = dt.datetime.now(dt.timezone.utc)
        stale = (now - dt.timedelta(seconds=900)).isoformat()
        for persistent_ts, expect_ready in ((now.isoformat(), True), (stale, False)):
            with self.subTest(persistent_fresh=expect_ready), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                agents = root / "agents"
                agents.mkdir()
                state_dir = root / "state"
                state_dir.mkdir()
                for name, ts, phase in (
                    ("linux-ephr-101-1", stale, "job-running"),
                    ("m5-lane", persistent_ts, "job-active"),
                ):
                    (state_dir / f"{name}.state.json").write_text(json.dumps({
                        "ts": ts, "phase": phase, "supervisor_pid": "101",
                        "supervisor_pid_started_at": start,
                    }))
                (agents / "lane.plist").write_bytes(plistlib.dumps({
                    "EnvironmentVariables": {
                        "HOME": str(root), "TARTCI_STATE_DIR": str(state_dir),
                    },
                }))
                receipt = {"plists": {"lane.plist": "a"}, "retired_launchd_labels": []}
                running = subprocess.CompletedProcess([], 0, "state = running\npid = 101\n", "")
                domain = subprocess.CompletedProcess([], 0, "", "")
                process_table = subprocess.CompletedProcess(
                    [], 0,
                    f"101 1 {start} bash {root}/.local/share/tartci-generations/current/providers/tart-linux/runner.sh --loop\n",
                    "",
                )
                with mock.patch.object(fleet, "verify_receipt", return_value=receipt), \
                     mock.patch.object(
                         fleet.subprocess, "run",
                         side_effect=[running, process_table, domain],
                     ), \
                     mock.patch.object(fleet, "verify_loaded_snapshot", return_value={}):
                    value = fleet.fleet_readiness(
                        Path("receipt"), Path("config"), agents, Path("support"),
                        participating=True, pool_state="on",
                    )
                self.assertEqual(value["fleet_ready"], expect_ready, value["problems"])
                if not expect_ready:
                    self.assertEqual(
                        {p["code"] for p in value["problems"]}, {"heartbeat_stale"})

    def test_receipt_backed_readiness_separates_intent_from_capacity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agents = root / "agents"
            agents.mkdir()
            receipt = {"plists": {"one.plist": "a", "two.plist": "b"},
                       "retired_launchd_labels": []}
            heartbeat_ts = dt.datetime.now(dt.timezone.utc).isoformat()
            starts = {
                101: "Mon Sep  1 00:00:00 2026",
                102: "Mon Sep  1 00:00:01 2026",
            }
            for index, label in enumerate(("one", "two"), start=101):
                state_dir = root / f"{label}-state"
                state_dir.mkdir()
                (state_dir / f"{label}.state.json").write_text(json.dumps({
                    "ts": heartbeat_ts,
                    "supervisor_pid": str(index),
                    "supervisor_pid_started_at": starts[index],
                }))
                (agents / f"{label}.plist").write_bytes(plistlib.dumps({
                    "EnvironmentVariables": {
                        "HOME": str(root), "TARTCI_STATE_DIR": str(state_dir),
                    },
                }))
            running_one = subprocess.CompletedProcess(
                [], 0, "state = running\npid = 101\n", ""
            )
            running_two = subprocess.CompletedProcess(
                [], 0, "state = running\npid = 102\n", ""
            )
            missing = subprocess.CompletedProcess(
                [], 113, "", "Could not find service\n"
            )
            domain = subprocess.CompletedProcess([], 0, "", "")
            unmanaged_list = subprocess.CompletedProcess(
                [], 0, "PID\tStatus\tLabel\n-\t0\tcom.example.idle\n", ""
            )
            process_table = subprocess.CompletedProcess(
                [], 0,
                f"101 1 {starts[101]} bash {root}/.local/share/tartci-generations/current/providers/tart-macos/runner.sh --loop\n"
                f"102 1 {starts[102]} bash {root}/.local/share/tartci-generations/current/providers/tart-macos/runner.sh --loop\n"
                f"555 101 {starts[101]} bash {root}/.local/share/tartci-generations/current/providers/tart-macos/runner.sh --loop\n",
                "",
            )
            args = (Path("receipt"), Path("config"), agents, Path("support"))
            with mock.patch.object(fleet, "verify_receipt", return_value=receipt), \
                 mock.patch.object(
                     fleet.subprocess, "run",
                     side_effect=[running_one, missing, process_table, unmanaged_list, domain],
                 ), \
                 mock.patch.object(fleet, "verify_loaded_snapshot", return_value={}):
                value = fleet.fleet_readiness(*args, participating=True, pool_state="on")
            self.assertFalse(value["fleet_ready"])
            self.assertEqual(value["verified_running_supervisors"], 1)
            self.assertEqual(value["expected_supervisors"], 2)
            self.assertEqual(
                {problem["code"] for problem in value["problems"]},
                {"unloaded_service", "orphaned_supervisor"},
            )
            self.assertIn(
                {"code": "unloaded_service", "label": "two"},
                value["problems"],
            )

            with mock.patch.object(fleet, "verify_receipt", return_value=receipt), \
                 mock.patch.object(
                     fleet.subprocess, "run",
                     side_effect=[running_one, running_two, process_table, domain],
                 ), \
                 mock.patch.object(fleet, "verify_loaded_snapshot", return_value={}):
                value = fleet.fleet_readiness(*args, participating=True, pool_state="on")
            self.assertTrue(value["fleet_ready"])
            self.assertEqual(value["verified_running_supervisors"], 2)
            # The full readiness path reports config verdicts beside, not in,
            # problems; with no installed profile they are not applicable.
            self.assertEqual(value["config"]["profile_drift"]["state"], "not_applicable")
            self.assertEqual(value["config"]["supply"]["state"], "not_applicable")

            orphan_table = subprocess.CompletedProcess(
                [], 0,
                process_table.stdout
                + f"999 1 Mon Sep  1 00:00:02 2026 bash {root}/.local/share/tartci-generations/old/providers/tart-macos/runner.sh --loop\n",
                "",
            )
            with mock.patch.object(fleet, "verify_receipt", return_value=receipt), \
                 mock.patch.object(
                     fleet.subprocess, "run",
                     side_effect=[running_one, running_two, orphan_table, unmanaged_list, domain],
                 ), \
                 mock.patch.object(fleet, "verify_loaded_snapshot", return_value={}):
                value = fleet.fleet_readiness(*args, participating=True, pool_state="on")
            self.assertFalse(value["fleet_ready"])
            self.assertIn("orphaned_supervisor", {
                problem["code"] for problem in value["problems"]
            })
            # A sealed-launcher host runs supervisors from inside the app, not
            # from a generation directory; an orphan there is an orphan too
            # (m5studio slot2, 2026-10-22).
            launcher_orphan_table = subprocess.CompletedProcess(
                [], 0,
                process_table.stdout
                + f"999 1 Mon Sep  1 00:00:02 2026 bash {root}/.local/libexec/TartCILauncher.app/Contents/Resources/support/providers/tart-macos/runner.sh --loop\n",
                "",
            )
            with mock.patch.object(fleet, "verify_receipt", return_value=receipt), \
                 mock.patch.object(
                     fleet.subprocess, "run",
                     side_effect=[running_one, running_two, launcher_orphan_table,
                                  unmanaged_list, domain],
                 ), \
                 mock.patch.object(fleet, "verify_loaded_snapshot", return_value={}):
                value = fleet.fleet_readiness(*args, participating=True, pool_state="on")
            self.assertFalse(value["fleet_ready"])
            self.assertIn("orphaned_supervisor", {
                problem["code"] for problem in value["problems"]
            })
            unexpected_domain = subprocess.CompletedProcess(
                [], 0,
                "34889 143 com.danielraffel.tartci.tart-runner-macos-fleet.m3.extra\n",
                "",
            )
            with mock.patch.object(fleet, "verify_receipt", return_value=receipt), \
                 mock.patch.object(
                     fleet.subprocess, "run",
                     side_effect=[running_one, running_two, process_table, unexpected_domain],
                 ), \
                 mock.patch.object(fleet, "verify_loaded_snapshot", return_value={}):
                value = fleet.fleet_readiness(*args, participating=True, pool_state="on")
            self.assertIn("unexpected_managed_service", {
                problem["code"] for problem in value["problems"]
            })

            with mock.patch.object(fleet, "verify_receipt", return_value=receipt), \
                 mock.patch.object(
                     fleet.subprocess, "run",
                     side_effect=[
                         missing, missing,
                         subprocess.CompletedProcess([], 0, "", ""), domain,
                     ],
                 ):
                value = fleet.fleet_readiness(*args, participating=False, pool_state="off")
            self.assertFalse(value["fleet_ready"])
            self.assertEqual(value["problems"], [])

            with mock.patch.object(fleet, "verify_receipt", side_effect=ValueError("tampered")):
                value = fleet.fleet_readiness(*args, participating=True, pool_state="on")
            # None, never 0: an unverifiable receipt means the supervisors were
            # not checked, which must not be reported as having checked them and
            # found none running. A healthy fleet observed from the wrong root
            # would otherwise read as a dead one.
            self.assertIsNone(value["verified_running_supervisors"])
            self.assertEqual(value["problems"][0]["code"], "receipt_mismatch")

            recorded_receipt = {
                **receipt,
                "fleet_source": {
                    "root": str(root / "source"),
                    "configured": True,
                    "commit": "a" * 40,
                    "repository": "ORG/private-fleet-authority",
                    "tree_sha256": "b" * 64,
                    "published_supply_sha256": "c" * 64,
                    "profiles_dir": str(root / "source" / "profiles"),
                    "published_supply": str(root / "source" / "fleet" / "advertised-labels.json"),
                },
            }
            with mock.patch.object(fleet, "verify_receipt", return_value=recorded_receipt), \
                 mock.patch.object(
                     fleet.fleet_source,
                     "resolve_recorded",
                     side_effect=ValueError("source disappeared"),
                 ):
                value = fleet.fleet_readiness(*args, participating=True, pool_state="on")
            self.assertFalse(value["fleet_ready"])
            self.assertIsNone(value["verified_running_supervisors"])
            self.assertEqual(value["problems"][0]["code"], "receipt_mismatch")
            self.assertIn("source disappeared", value["problems"][0]["detail"])

    def test_an_orphan_serving_a_launcher_lane_is_named_not_heartbeat_missing(self) -> None:
        """m5studio slot2, 2026-10-22: the replaced launcher's supervisor kept
        serving the lane beside its replacement, holding a VM reservation, and
        pool status said only heartbeat_missing."""
        started = "Mon Sep  1 00:00:00 2026"
        orphan_start = "Mon Sep  1 00:00:09 2026"
        heartbeat_ts = dt.datetime.now(dt.timezone.utc).isoformat()

        def scenario(two_writer: int, *, orphan_alive: bool = True,
                     handoff: bool = False, reservation: bool = True,
                     zombie: bool = False):
            td = tempfile.TemporaryDirectory()
            self.addCleanup(td.cleanup)
            root = Path(td.name)
            agents = root / "agents"
            agents.mkdir()
            app = f"{root}/.local/libexec/TartCILauncher.app/Contents/Resources/support"
            receipt = {"plists": {"one.plist": "a", "two.plist": "b"},
                       "retired_launchd_labels": []}
            for label, writer in (("one", 201), ("two", two_writer)):
                state_dir = root / f"{label}-state"
                state_dir.mkdir()
                (state_dir / f"{label}.state.json").write_text(json.dumps({
                    "ts": heartbeat_ts, "supervisor_pid": str(writer),
                    "supervisor_pid_started_at": orphan_start if writer == 777 else started,
                }))
                if label == "two" and handoff:
                    (state_dir / "two.handoff").write_text("202 x\n")
                (agents / f"{label}.plist").write_bytes(plistlib.dumps({
                    "EnvironmentVariables": {"HOME": str(root),
                                             "TARTCI_STATE_DIR": str(state_dir)}}))
            if reservation:
                resv = root / ".config/tartci/macos-vm-reservations"
                resv.mkdir(parents=True)
                (resv / "resv.abc123").write_text("777 1792679439")
            table = (
                f"101 1 {started} /x/tartci-launcher --lane one\n"
                f"102 1 {started} /x/tartci-launcher --lane two\n"
                f"201 101 {started} bash {app}/providers/tart-macos/runner.sh --loop\n"
                f"202 102 {started} bash {app}/providers/tart-macos/runner.sh --loop\n"
                f"888 555 {started} bash {app}/providers/tart-macos/runner.sh --loop\n"
            )
            if zombie:
                # macOS shows a zombie's command as <defunct>.
                table += f"777 1 {orphan_start} <defunct>\n"
            elif orphan_alive:
                table += (f"777 1 {orphan_start} bash "
                          f"{app}/providers/tart-macos/runner.sh --loop\n")
            calls = [
                subprocess.CompletedProcess([], 0, "state = running\npid = 101\n", ""),
                subprocess.CompletedProcess([], 0, "state = running\npid = 102\n", ""),
                subprocess.CompletedProcess([], 0, table, ""),
            ]
            if orphan_alive:
                calls.append(subprocess.CompletedProcess(
                    [], 0, "PID\tStatus\tLabel\n-\t0\tcom.example.idle\n", ""))
            calls.append(subprocess.CompletedProcess([], 0, "", ""))
            args = (Path("receipt"), Path("config"), agents, Path("support"))
            with mock.patch.object(fleet, "verify_receipt", return_value=receipt), \
                 mock.patch.object(fleet.subprocess, "run", side_effect=calls), \
                 mock.patch.object(fleet, "verify_loaded_snapshot", return_value={}):
                return fleet.fleet_readiness(*args, participating=True, pool_state="on")

        value = scenario(777)
        self.assertFalse(value["fleet_ready"])
        named = [p for p in value["problems"] if p["code"] == "orphaned_supervisor"]
        self.assertEqual(1, len(named), value["problems"])
        self.assertEqual("two", named[0]["label"])
        self.assertIn("orphaned supervisor pid 777", named[0]["detail"])
        self.assertIn("serving two", named[0]["detail"])
        self.assertIn("holds a VM reservation", named[0]["detail"])
        self.assertNotIn("heartbeat_missing", {p["code"] for p in value["problems"]})

        # Without a reservation it says so by leaving the clause out.
        value = scenario(777, reservation=False)
        named = [p for p in value["problems"] if p["code"] == "orphaned_supervisor"]
        self.assertNotIn("VM reservation", named[0]["detail"])

        # CONTROL: once the writer is gone, nothing is serving the lane but its
        # own (silent) supervisor: that is heartbeat_missing.
        value = scenario(777, orphan_alive=False)
        self.assertIn("heartbeat_missing", {p["code"] for p in value["problems"]})
        self.assertNotIn("orphaned_supervisor", {p["code"] for p in value["problems"]})

        # A zombie can be neither signalled nor served by: it is never named as
        # an orphan, so pool status never tells anyone to kill it.
        value = scenario(777, orphan_alive=False, zombie=True)
        self.assertNotIn("orphaned_supervisor", {p["code"] for p in value["problems"]})
        self.assertFalse(any("kill -TERM 777" in str(p.get("detail")) for p in value["problems"]))

        # A replacement waiting for the previous supervisor's job is a handoff.
        value = scenario(888, orphan_alive=False, handoff=True)
        pending = [p for p in value["problems"] if p["code"] == "supervisor_handoff_pending"]
        self.assertEqual(1, len(pending), value["problems"])
        self.assertIn("supervisor pid 888 still serves this lane", pending[0]["detail"])
        self.assertIn("kill -TERM 888", pending[0]["detail"])

    def test_heartbeat_identity_spans_wrapper_and_direct_topologies(self) -> None:
        """A lane on an external volume runs through a signed launch_helper, so
        launchd's job pid is the helper and the heartbeat is written by its
        child. A lane on the internal disk writes from the job pid itself. Both
        are healthy, so identity is ancestry rather than pid equality -- but it
        stays scoped to the lane, and the recorded start time is still compared
        against the writer, which is what guards against pid reuse.
        """
        wrapper_start = "Mon Sep  1 00:00:00 2026"
        direct_start = "Mon Sep  1 00:00:01 2026"
        child_start = "Mon Sep  1 00:00:02 2026"
        heartbeat_ts = dt.datetime.now(dt.timezone.utc).isoformat()

        def scenario(one_writer: int, one_writer_start: str,
                     release_managed: bool | None = None):
            td = tempfile.TemporaryDirectory()
            root = Path(td.name)
            agents = root / "agents"
            agents.mkdir()
            receipt = {"plists": {"one.plist": "a", "two.plist": "b"},
                       "retired_launchd_labels": []}
            writers = {"one": (one_writer, one_writer_start),
                       "two": (102, direct_start)}
            for label, (writer, started) in writers.items():
                state_dir = root / f"{label}-state"
                state_dir.mkdir()
                (state_dir / f"{label}.state.json").write_text(json.dumps({
                    "ts": heartbeat_ts,
                    "supervisor_pid": str(writer),
                    "supervisor_pid_started_at": started,
                }))
                (agents / f"{label}.plist").write_bytes(plistlib.dumps({
                    "EnvironmentVariables": {
                        "HOME": str(root), "TARTCI_STATE_DIR": str(state_dir),
                    },
                }))
            gen = f"{root}/.local/share/tartci-generations/current"
            table = (
                f"101 1 {wrapper_start} bash {gen}/providers/tart-macos/runner.sh --loop\n"
                f"102 1 {direct_start} bash {gen}/providers/tart-macos/runner.sh --loop\n"
                f"201 101 {child_start} bash {gen}/providers/tart-macos/runner.sh --loop\n"
                f"202 102 {child_start} bash {gen}/providers/tart-macos/runner.sh --loop\n"
            )
            if release_managed is not None:
                # Same generations path and ppid 1 as a real release-lane
                # supervisor, rooted at THIS scenario's home so the orphan
                # predicate actually sees it.
                table += (
                    f"999 1 Mon Sep  1 00:00:03 2026 bash "
                    f"{gen}/providers/tart-macos/runner.sh --loop\n"
                )
            calls = [
                subprocess.CompletedProcess([], 0, "state = running\npid = 101\n", ""),
                subprocess.CompletedProcess([], 0, "state = running\npid = 102\n", ""),
                subprocess.CompletedProcess([], 0, table, ""),
            ]
            if release_managed is not None:
                listing = "PID\tStatus\tLabel\n"
                if release_managed:
                    listing += "999\t0\tcom.danielraffel.pulp.tart-runner-macos-release\n"
                calls.append(subprocess.CompletedProcess([], 0, listing, ""))
            calls.append(subprocess.CompletedProcess([], 0, "", ""))
            args = (Path("receipt"), Path("config"), agents, Path("support"))
            with mock.patch.object(fleet, "verify_receipt", return_value=receipt), \
                 mock.patch.object(fleet.subprocess, "run", side_effect=calls), \
                 mock.patch.object(fleet, "verify_loaded_snapshot", return_value={}):
                value = fleet.fleet_readiness(*args, participating=True, pool_state="on")
            td.cleanup()
            return value

        # 201 is a child of lane one's job pid 101; lane two writes from 102 itself.
        value = scenario(201, child_start)
        self.assertTrue(value["fleet_ready"])
        self.assertEqual(value["verified_running_supervisors"], 2)
        self.assertEqual(value["problems"], [])

        # NEGATIVE CONTROL: 202 is live and on the generations path, but it
        # descends from the OTHER lane's job. One lane must not be verified by
        # its neighbour's writer.
        value = scenario(202, child_start)
        self.assertFalse(value["fleet_ready"])
        self.assertIn("heartbeat_missing", {
            problem["code"] for problem in value["problems"]
        })

        # NEGATIVE CONTROL: the writer pid is a correct descendant, but the
        # recorded start time is not that writer's. This is the pid-reuse guard,
        # and it must compare against the writer rather than the job.
        value = scenario(201, "Mon Sep  1 09:09:09 2026")
        self.assertFalse(value["fleet_ready"])
        self.assertIn("heartbeat_missing", {
            problem["code"] for problem in value["problems"]
        })

        # POSITIVE CONTROL for the assertion below: with launchd reporting
        # nothing, the same process IS reported as an orphan. Without this the
        # next assertion could pass by never seeing the process at all.
        value = scenario(201, child_start, release_managed=False)
        self.assertIn("orphaned_supervisor", {
            problem["code"] for problem in value["problems"]
        })

        # A managed supervisor outside the fleet lanes -- the release lane lives
        # on the same host -- is not an orphan, whatever its ppid.
        value = scenario(201, child_start, release_managed=True)
        self.assertNotIn("orphaned_supervisor", {
            problem["code"] for problem in value["problems"]
        })
        self.assertTrue(value["fleet_ready"])

    def test_all_host_profiles_validate_with_exact_paths_and_routing(self) -> None:
        expected = {
            "m1": ("/Users/danielraffel/VMs", "vellum-host-m1", False),
            "studio": ("/Volumes/Workshop/VMs", "vellum-host-m3", False),
            "m5": ("/Users/danielraffel/VMs", "vellum-host-m5", False),
            "m5studio": ("/Volumes/Atelier/VMs", "vellum-host-m5studio", False),
        }
        for host_id, config in HOST_CONFIGS.items():
            with self.subTest(host=host_id):
                valid = subprocess.run(
                    [str(ROOT / "tartci"), "fleet-macos", "validate", str(config)],
                    text=True, capture_output=True, check=False,
                )
                self.assertEqual(valid.returncode, 0, valid.stderr)
                self.assertIn(
                    f"host={host_id} lanes={6 if host_id == 'studio' else 4}",
                    valid.stdout,
                )
                data = tomllib.loads(config.read_text())
                self.assertEqual(data["host"]["id"], host_id)
                self.assertEqual(data["host"]["home"], "/Users/danielraffel")
                self.assertEqual(data["host"]["tart_home"], expected[host_id][0])
                self.assertEqual(
                    data["host"].get("github_api_timeout_seconds"),
                    30,
                    f"{host_id}: every fleet host pins the GitHub API timeout at 30s. "
                    "The 15s default was the dominant assignment-scan failure on the "
                    "hosts that had not pinned it (m3 88%, m5 81%, measured 2026-09-21).",
                )
                self.assertEqual(
                    data["host"].get("persistent_runner_labels", []),
                    [],
                    f"{host_id}: no host keeps a persistent runner; the preamble lane "
                    "runs GitHub-hosted.",
                )
                self.assertEqual(
                    next(lane for lane in data["lane"] if lane["id"] == "vellum-gate")["labels"][-1],
                    expected[host_id][1],
                )
                pulp_labels = next(
                    lane for lane in data["lane"] if lane["id"] == "pulp-gate"
                )["labels"]
                pulp_lane = next(
                    lane for lane in data["lane"] if lane["id"] == "pulp-gate"
                )
                self.assertEqual(
                    pulp_lane.get("runner_idle_timeout_seconds"),
                    120 if host_id == "m1" else None,
                )
                self.assertEqual("pulp-gate-fast" in pulp_labels, expected[host_id][2])
                # Release classes are absent from the m5 profile.
                release_tiers = [] if host_id == "m5" else [
                    "pulp-release-tagged", "pulp-release-tagged", "pulp-release-pr-gate"
                ]
                self.assertEqual(
                    [tier["label"] for tier in pulp_lane["tier"]],
                    [*gate_classes(host_id), *release_tiers],
                )
                self.assertEqual(
                    [tier["runner_group_id"] for tier in pulp_lane["tier"]],
                    [1] * (len(gate_classes(host_id)) + len(release_tiers)),
                )
                self.assertEqual(pulp_lane["assignment_mode"], "event-class-v2")
                self.assertEqual(
                    pulp_lane.get("assignment_top_tier_receipt_max_age_seconds"),
                    180 if host_id == "m1" else None,
                )
                self.assertEqual(pulp_lane["registration_scope"], "repository")
                self.assertEqual(pulp_lane["assignment_omit_labels"], ["pulp-gate-fast"])
                self.assertNotIn("priority", pulp_lane)
                self.assertEqual(
                    pulp_lane.get("vm_cores"),
                    7 if host_id == "studio" else (8 if host_id == "m5studio" else None),
                )
                self.assertEqual(
                    pulp_lane["supervisors"], 2
                )
                self.assertEqual(
                    {lane["repo"]: lane["runner_group_id"] for lane in data["lane"]},
                    {**RUNNER_GROUP_IDS, **({"Generous-Corp/tone3000-on-pulp-native": 1}
                                           if host_id == "studio" else {})},
                )

                spectr_lane = next(
                    lane for lane in data["lane"] if lane["id"] == "spectr-gate"
                )
                self.assertEqual(
                    spectr_lane.get("runner_idle_timeout_seconds"),
                    120 if host_id == "m1" else None,
                )
                self.assertEqual(spectr_lane["registration_scope"], "repository")
                expected_spectr_labels = [
                    "self-hosted", "macOS", "ARM64", "spectr-build",
                    "spectr-build-vm", "spectr-gate-fast",
                ]
                self.assertEqual(spectr_lane["labels"], expected_spectr_labels)
                expected_spectr_workflows = [
                    "Spectr M5 Product Acceptance", "Spectr Release",
                ]
                if host_id == "m5studio":
                    expected_spectr_workflows = ["Spectr M5 Product Acceptance"]
                self.assertEqual(spectr_lane["workflows"], expected_spectr_workflows)
                self.assertEqual(
                    spectr_lane["min_queued_age_seconds"],
                    600 if host_id == "m1" else 0,
                )
                self.assertEqual(
                    next(lane for lane in data["lane"] if lane["id"] == "forge-gate")["workflows"],
                    ["build", "protected macOS build"],
                )
                self.assertEqual(
                    next(lane for lane in data["lane"] if lane["id"] == "forge-gate")["chrome_app_dir"],
                    "/Applications/Google Chrome.app",
                )
                self.assertEqual(
                    data["stacked_images"],
                    {
                        "enabled": False,
                        "minimum_macos_major": 27,
                        "minimum_tart_version": "2.36.0",
                        "registry_username_file": "/Users/danielraffel/.config/pulp/secrets/ghcr-stackbench-username",
                        "registry_token_file": "/Users/danielraffel/.config/pulp/secrets/ghcr-stackbench-token",
                        "flat_rollback": "pulp-build-runner:latest",
                    },
                )
                with tempfile.TemporaryDirectory() as td:
                    rendered = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "render", str(config),
                         "--output", td],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(rendered.returncode, 0, rendered.stderr)
                    # The macOS lanes. A [[linux_lane]] renders its own
                    # isolated contract (test_linux_fleet_lane.py).
                    values = [
                        plistlib.loads(path.read_bytes())
                        for path in Path(td).glob("*.plist")
                        if ".tart-runner-linux-fleet." not in path.name
                    ]
                    self.assertEqual(
                        sorted(path.name for path in Path(td).glob("*.tart-runner-linux-fleet.*.plist")),
                        (["com.danielraffel.tartci.tart-runner-linux-fleet."
                          "m5studio.fleet-handbook-ci.plist",
                          "com.danielraffel.tartci.tart-runner-linux-fleet."
                          "m5studio.fleet-handbook-ci.slot2.plist"]
                         if host_id == "m5studio" else
                         [f"com.danielraffel.tartci.tart-runner-linux-fleet."
                          f"{host_id}.fleet-handbook-ci.plist"]
                         if host_id == "m5" else []),
                    )
                    receipt_dirs = {
                        value["EnvironmentVariables"]["TARTCI_DISK_DENIAL_RECEIPT_DIR"]
                        for value in values
                    }
                    self.assertEqual(
                        receipt_dirs,
                        {f"{data['host']['home']}/.tartci/state/disk-admission"},
                    )
                    self.assertEqual(
                        {
                            value["EnvironmentVariables"]["TARTCI_RECEIPT_HOST_ID"]
                            for value in values
                        },
                        {host_id},
                    )
                    self.assertTrue(all(
                        value["EnvironmentVariables"].get("TARTCI_GH_TIMEOUT_SECS")
                        == "30"
                        for value in values
                    ))
                    self.assertTrue(all(
                        value["EnvironmentVariables"].get(
                            "TARTCI_ASSIGNMENT_V2_TOP_TIER_RECEIPT_MAX_AGE_SECS"
                        ) == ("180" if host_id == "m1" else None)
                        for value in values
                        if value["EnvironmentVariables"]["TARTCI_RUNNER_REPO"]
                        == "Generous-Corp/pulp"
                    ))
                    expected_groups = {**RUNNER_GROUP_IDS, **({"Generous-Corp/tone3000-on-pulp-native": 1}
                                                              if host_id == "studio" else {})}
                    self.assertEqual(
                        {
                            value["EnvironmentVariables"]["TARTCI_RUNNER_REPO"]:
                            value["EnvironmentVariables"]["TARTCI_RUNNER_GROUP_ID"]
                            for value in values
                        },
                        {
                            repo: str(group_id)
                            for repo, group_id in expected_groups.items()
                        },
                    )
                    self.assertEqual(
                        {
                            value["EnvironmentVariables"]["TARTCI_RUNNER_REPO"]:
                            value["EnvironmentVariables"]["SHIPYARD_GH_APP_REPO"]
                            for value in values
                        },
                        {repo: repo for repo in expected_groups},
                    )
                    github_app_keys = (
                        "SHIPYARD_GITHUB_APP_ID",
                        "SHIPYARD_GITHUB_APP_PRIVATE_KEY_PATH",
                        "SHIPYARD_GITHUB_APP_CACHE_DIR",
                    )
                    if host_id in {"m1", "m5"}:
                        expected_github_app = {
                            "SHIPYARD_GITHUB_APP_ID": "3878000",
                            "SHIPYARD_GITHUB_APP_PRIVATE_KEY_PATH":
                                "/Users/danielraffel/.config/shipyard/github-apps/shipyard-local.private-key.pem",
                            "SHIPYARD_GITHUB_APP_CACHE_DIR":
                                "/Users/danielraffel/.config/shipyard/ghapp-cache",
                        }
                        self.assertTrue(all(
                            {key: value["EnvironmentVariables"][key]
                             for key in github_app_keys} == expected_github_app
                            for value in values
                        ))
                    else:
                        self.assertTrue(all(
                            not any(key in value["EnvironmentVariables"]
                                    for key in github_app_keys)
                            for value in values
                        ))
                    self.assertTrue(all(
                        not any(
                            key.startswith("TARTCI_STACKED_")
                            or key.startswith("TARTCI_REGISTRY_")
                            or key == "TARTCI_FLAT_ROLLBACK_GOLDEN"
                            for key in value["EnvironmentVariables"]
                        )
                        for value in values
                    ))
                    self.assertEqual(
                        {
                            value["EnvironmentVariables"]["TARTCI_RUNNER_REPO"]:
                            value["EnvironmentVariables"].get("TARTCI_VM_LEASE_PRIORITY")
                            for value in values
                        },
                        {
                            "Generous-Corp/pulp": None,
                            "danielraffel/spectr": "vm" if host_id == "m1" else "gate",
                            "Generous-Corp/forge": "gate",
                            **({"Generous-Corp/tone3000-on-pulp-native": "gate"}
                               if host_id == "studio" else {}),
                            # m5studio serves Vellum from its gate reserve.
                            "Generous-Corp/vellum": "gate" if host_id == "m5studio" else "vm",
                        },
                    )
                    for value in values:
                        env = value["EnvironmentVariables"]
                        expected_vm_cores = (
                            "7"
                            if host_id == "studio"
                            and env["TARTCI_RUNNER_REPO"] == "Generous-Corp/pulp"
                            else "7"
                            if host_id == "studio"
                            and env["TARTCI_RUNNER_REPO"] in {
                                "Generous-Corp/vellum",
                                "Generous-Corp/tone3000-on-pulp-native",
                            }
                            else (
                                "8"
                                if host_id == "m5studio"
                                and env["TARTCI_RUNNER_REPO"] == "Generous-Corp/pulp"
                                else None
                            )
                        )
                        self.assertEqual(
                            env.get("TARTCI_MACOS_VM_CORES"),
                            expected_vm_cores,
                        )
                        # m5's Pulp slots carry the sizing rule, not a size.
                        sized_from_reserve = (
                            host_id == "m5"
                            and env["TARTCI_RUNNER_REPO"] == "Generous-Corp/pulp"
                            and env.get("TARTCI_RUNNER_WORKFLOW_TIERS", "").startswith(
                                "pulp-build-merge-group")
                        )
                        self.assertEqual(
                            (env.get("TARTCI_MACOS_VM_CORES_FROM"),
                             env.get("TARTCI_MACOS_VM_CORES_SLOTS")),
                            ("gate-reserve", "2") if sized_from_reserve else (None, None),
                        )
                    chrome_routes = {
                        value["EnvironmentVariables"]["TARTCI_RUNNER_REPO"]:
                        value["EnvironmentVariables"].get("TARTCI_RUNNER_CHROME_APP_DIR")
                        for value in values
                    }
                    self.assertEqual(
                        chrome_routes,
                        {
                            "Generous-Corp/pulp": None,
                            "danielraffel/spectr": None,
                            "Generous-Corp/forge": "/Applications/Google Chrome.app",
                            "Generous-Corp/vellum": None,
                            **({"Generous-Corp/tone3000-on-pulp-native": None}
                               if host_id == "studio" else {}),
                        },
                    )
                    pulp_plists = [
                        value for value in values
                        if value["EnvironmentVariables"]["TARTCI_RUNNER_REPO"]
                        == "Generous-Corp/pulp"
                        and value["EnvironmentVariables"].get(
                            "TARTCI_RUNNER_ASSIGNMENT_MODE"
                        ) == "event-class-v2"
                    ]
                    self.assertEqual(len(pulp_plists), 2)
                    identities = {
                        (
                            value["Label"],
                            value["EnvironmentVariables"]["TARTCI_RUNNER_SLOT"],
                            value["EnvironmentVariables"]["TARTCI_STATE_DIR"],
                            value["EnvironmentVariables"]["TARTCI_EVENT_LOG"],
                            value["EnvironmentVariables"]["TARTCI_MACOS_LOGS"],
                            value["EnvironmentVariables"]["TARTCI_QUEUE_LANE_ID"],
                            value["EnvironmentVariables"]["TARTCI_RUNNER_NAME_PREFIX"],
                        )
                        for value in pulp_plists
                    }
                    self.assertEqual(len(identities), len(pulp_plists))
                    for value in pulp_plists:
                        env = value["EnvironmentVariables"]
                        self.assertNotIn("TARTCI_VM_LEASE_PRIORITY", env)
                        self.assertEqual(env["TARTCI_ADMISSION_CLEAN_MODE"], "required")
                        self.assertEqual(env["TARTCI_RUNNER_ASSIGNMENT_MODE"], "event-class-v2")
                        self.assertEqual(env["TARTCI_ASSIGNMENT_V2_OMIT_LABELS"], "pulp-gate-fast")
                        self.assertEqual(env["TARTCI_ASSIGNMENT_V2_REQUIRED_OMIT_LABELS"], "pulp-gate-fast")
                        # Every host declares the release classes.
                        classes = [*gate_classes(host_id)]
                        if host_id != "m5":
                            classes.extend(["pulp-release-tagged", "pulp-release-pr-gate"])
                        self.assertEqual(
                            env["TARTCI_ASSIGNMENT_V2_CLASS_LABELS"],
                            ",".join(classes),
                        )
                        self.assertEqual(
                            env["TARTCI_RUNNER_WORKFLOW_TIER_GROUPS"],
                            "\n".join(f"{label}|1" for label in classes),
                        )

    def _m5_with_release_yield_bound(self, td: str, value: str) -> Path:
        body = re.sub(r"(?m)^yield_max_wait_seconds = .*\n", "",
                      HOST_CONFIGS["m5"].read_text())
        marker = 'yield_to_workflow = "Build and Test"\n'
        self.assertEqual(body.count(marker), 1)
        path = Path(td) / "m5.toml"
        path.write_text(body.replace(
            marker, marker + f"yield_max_wait_seconds = {value}\n"
        ))
        return path

    def _release_env(self, data: dict) -> dict:
        rendered = fleet.rendered_plists(data)
        return plistlib.loads(rendered[
            "com.danielraffel.tartci.tart-runner-macos-fleet.m5.pulp-release.plist"
        ])["EnvironmentVariables"]

    @unittest.skip("m5 release lane is intentionally disabled")
    def test_yield_bound_is_enabled_only_on_m5_release_lane(self) -> None:
        # The bound is enabled deliberately per host, never by an upgrade:
        # only m5's pulp-release lane carries it.
        release_plist = (
            "com.danielraffel.tartci.tart-runner-macos-fleet.m5.pulp-release.plist"
        )
        seen = 0
        for host, profile in HOST_CONFIGS.items():
            for name, body in fleet.rendered_plists(fleet.load(profile)).items():
                with self.subTest(host=host, plist=name):
                    env = plistlib.loads(body)["EnvironmentVariables"]
                    if host == "m5" and name == release_plist:
                        seen += 1
                        self.assertEqual(env["TARTCI_YIELD_MAX_WAIT_SECONDS"], "2700")
                    else:
                        self.assertNotIn("TARTCI_YIELD_MAX_WAIT_SECONDS", env)
        # Control: the instrument actually rendered the m5 release lane.
        self.assertEqual(seen, 1)

    @unittest.skip("m5 release lane is intentionally disabled")
    def test_yield_bound_exports_only_a_positive_value(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = self._release_env(fleet.load(
                self._m5_with_release_yield_bound(td, "2700")
            ))
            self.assertEqual(env["TARTCI_YIELD_MAX_WAIT_SECONDS"], "2700")
            # Control for the absence assertions: the same lane still yields.
            self.assertEqual(env["TARTCI_YIELD_TO_WORKFLOW_NAME"], "Build and Test")
        with tempfile.TemporaryDirectory() as td:
            env = self._release_env(fleet.load(
                self._m5_with_release_yield_bound(td, "0")
            ))
            self.assertNotIn("TARTCI_YIELD_MAX_WAIT_SECONDS", env)
            self.assertEqual(env["TARTCI_YIELD_TO_WORKFLOW_NAME"], "Build and Test")

    @unittest.skip("m5 release lane is intentionally disabled")
    def test_claim_delay_exports_only_a_positive_value(self) -> None:
        marker = 'yield_to_workflow = "Build and Test"\n'
        base = re.sub(r"^claim_rank = \d+\n", "", HOST_CONFIGS["m5"].read_text(), flags=re.M)
        self.assertEqual(base.count(marker), 1)
        peers = 'claim_delay_peers = ["m5studio"]\n'
        for value, expected in (("30", "30"), ("0", None)):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as td:
                path = Path(td) / "m5.toml"
                extra = peers if expected is not None else ""
                path.write_text(base.replace(
                    marker, marker + f"claim_delay_seconds = {value}\n" + extra))
                env = self._release_env(fleet.load(path))
                if expected is None:
                    self.assertNotIn("TARTCI_CLAIM_DELAY_SECONDS", env)
                    self.assertNotIn("TARTCI_CLAIM_DELAY_PEERS", env)
                else:
                    self.assertEqual(env["TARTCI_CLAIM_DELAY_SECONDS"], expected)
                    self.assertEqual(
                        env["TARTCI_CLAIM_DELAY_PEERS"],
                        f"m5studio={fleet.fallback_peer_target('m5studio')}")
        # Only the pulp-gate lane is ranked in the shipped profiles
        # (test_shipped_profiles_rank_only_the_pulp_gate); every other lane
        # still renders no claim delay.
        for host, profile in HOST_CONFIGS.items():
            for name, body in fleet.rendered_plists(fleet.load(profile)).items():
                if ".pulp-gate." in name:
                    continue
                env = plistlib.loads(body)["EnvironmentVariables"]
                self.assertNotIn("TARTCI_CLAIM_DELAY_SECONDS", env, (host, name))
                self.assertNotIn("TARTCI_CLAIM_DELAY_PEERS", env, (host, name))

    @unittest.skip("m5 release lane is intentionally disabled")
    def test_claim_delay_rejects_invalid_values(self) -> None:
        marker = 'yield_to_workflow = "Build and Test"\n'
        base = re.sub(r"^claim_rank = \d+\n", "", HOST_CONFIGS["m5"].read_text(), flags=re.M)
        peers = 'claim_delay_peers = ["m5studio"]\n'
        for value in ("-1", "1.5", '"30"', "true"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as td:
                path = Path(td) / "m5.toml"
                path.write_text(base.replace(
                    marker, marker + f"claim_delay_seconds = {value}\n" + peers))
                with self.assertRaisesRegex(ValueError, "claim_delay_seconds"):
                    fleet.load(path)

    def _ranked_profiles(self, td: str, ranks: dict[str, int | None]) -> Path:
        """Copies of the four shipped profiles with pulp-gate ranked as given."""
        root = Path(td) / "profiles"
        root.mkdir()
        marker = 'id = "pulp-gate"\n'
        for host, profile in HOST_CONFIGS.items():
            body = re.sub(r"^claim_rank = \d+\n", "", profile.read_text(), flags=re.M)
            self.assertEqual(body.count(marker), 1, host)
            rank = ranks.get(host)
            if rank is not None:
                body = body.replace(marker, marker + f"claim_rank = {rank}\n")
            (root / profile.name).write_text(body)
        return root

    def _gate_env(self, profiles: Path, host: str) -> dict:
        name = (f"com.danielraffel.tartci.tart-runner-macos-fleet."
                f"{host}.pulp-gate.plist")
        with mock.patch.object(fleet, "DEFAULT_PROFILES_DIR", profiles):
            data = fleet.load(profiles / HOST_CONFIGS[host].name)
            return plistlib.loads(fleet.rendered_plists(data)[name])["EnvironmentVariables"]

    def test_claim_rank_orders_the_gate_by_host_speed(self) -> None:
        """m5studio, then studio (m3), then m5, then m1 last."""
        ranks = {"m5studio": 0, "studio": 1, "m5": 2, "m1": 3}
        with tempfile.TemporaryDirectory() as td:
            profiles = self._ranked_profiles(td, ranks)
            self.assertEqual(
                fleet.claim_rank_peers("m1", "pulp-gate", 3, profiles),
                ["m5studio", "studio", "m5"])
            fastest = self._gate_env(profiles, "m5studio")
            self.assertNotIn("TARTCI_CLAIM_DELAY_SECONDS", fastest)
            self.assertNotIn("TARTCI_CLAIM_DELAY_PEERS", fastest)
            expected = {"studio": ("30", ["m5studio"]),
                        "m5": ("60", ["m5studio", "studio"]),
                        "m1": ("90", ["m5studio", "studio", "m5"])}
            for host, (delay, peers) in expected.items():
                with self.subTest(host=host):
                    env = self._gate_env(profiles, host)
                    self.assertEqual(env["TARTCI_CLAIM_DELAY_SECONDS"], delay)
                    self.assertEqual(
                        [item.split("=", 1)[0]
                         for item in env["TARTCI_CLAIM_DELAY_PEERS"].split(",")],
                        peers)

    def test_shipped_profiles_rank_only_the_pulp_gate(self) -> None:
        expected = {"m5studio": ("0", None), "studio": ("30", ["m5studio"]),
                    "m5": ("60", ["m5studio", "studio"]),
                    "m1": ("90", ["m5studio", "studio", "m5"])}
        profiles = ROOT / "profiles"
        for host, profile in HOST_CONFIGS.items():
            with self.subTest(host=host):
                data = fleet.load(profile)
                ranked = {lane["id"]: lane.get("claim_rank") for lane in data["lane"]}
                self.assertEqual(
                    {k: v for k, v in ranked.items() if v is not None},
                    {"pulp-gate": {"m5studio": 0, "studio": 1, "m5": 2, "m1": 3}[host]})
                for lane in data["lane"]:
                    with mock.patch.object(fleet, "DEFAULT_PROFILES_DIR", profiles):
                        env = fleet.lane_plist(data, lane)["EnvironmentVariables"]
                    if lane["id"] != "pulp-gate":
                        self.assertNotIn("TARTCI_CLAIM_DELAY_PEERS", env, lane["id"])
                        self.assertNotIn("TARTCI_CLAIM_DELAY_SECONDS", env, lane["id"])
                        continue
                    delay, peers = expected[host]
                    if peers is None:
                        self.assertNotIn("TARTCI_CLAIM_DELAY_PEERS", env)
                        self.assertNotIn("TARTCI_CLAIM_DELAY_SECONDS", env)
                        continue
                    self.assertEqual(env["TARTCI_CLAIM_DELAY_SECONDS"], delay)
                    self.assertEqual(
                        [i.split("=", 1)[0]
                         for i in env["TARTCI_CLAIM_DELAY_PEERS"].split(",")], peers)

    def test_an_unranked_peer_is_never_waited_for(self) -> None:
        # Only m1 ranked: nobody faster is ranked, so m1 renders no delay, which
        # is today's behaviour. Ranking is opt-in per host.
        with tempfile.TemporaryDirectory() as td:
            profiles = self._ranked_profiles(td, {"m1": 3})
            env = self._gate_env(profiles, "m1")
            self.assertNotIn("TARTCI_CLAIM_DELAY_SECONDS", env)
            # Control: rank one faster host and m1 waits for exactly it.
            other = Path(td) / "two"
            other.mkdir()
            profiles = self._ranked_profiles(str(other), {"m1": 3, "m5studio": 0})
            env = self._gate_env(profiles, "m1")
            self.assertEqual(env["TARTCI_CLAIM_DELAY_PEERS"].split("=", 1)[0], "m5studio")

    def test_claim_rank_rejects_invalid_values(self) -> None:
        marker = 'id = "pulp-gate"\n'
        base = re.sub(r"^claim_rank = \d+\n", "", HOST_CONFIGS["m5"].read_text(), flags=re.M)
        for extra in ("claim_rank = 10\n", "claim_rank = -1\n", 'claim_rank = "1"\n',
                      'claim_rank = 2\nclaim_delay_seconds = 30\nclaim_delay_peers = ["m5studio"]\n'):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as td:
                path = Path(td) / "m5.toml"
                path.write_text(base.replace(marker, marker + extra))
                with self.assertRaisesRegex(ValueError, "claim_"):
                    fleet.load(path)

    @unittest.skip("m5 release lane is intentionally disabled")
    def test_claim_delay_needs_peers_and_peers_need_a_delay(self) -> None:
        """A delay with nothing to wait for never sleeps, so it is refused."""
        marker = 'yield_to_workflow = "Build and Test"\n'
        base = re.sub(r"^claim_rank = \d+\n", "", HOST_CONFIGS["m5"].read_text(), flags=re.M)
        cases = (
            ("claim_delay_seconds = 30\n", "claim_delay_peers"),
            ('claim_delay_peers = ["m5studio"]\n', "claim_delay_peers"),
            ('claim_delay_seconds = 30\nclaim_delay_peers = []\n', "claim_delay_peers"),
            ('claim_delay_seconds = 30\nclaim_delay_peers = ["m5"]\n', "claim_delay_peers"),
            ('claim_delay_seconds = 30\nclaim_delay_peers = ["m5studio", "m5studio"]\n',
             "claim_delay_peers"),
            ('claim_delay_seconds = 30\nclaim_delay_peers = ["Bad Host"]\n', "claim_delay_peers"),
        )
        for extra, message in cases:
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as td:
                path = Path(td) / "m5.toml"
                path.write_text(base.replace(marker, marker + extra))
                with self.assertRaisesRegex(ValueError, message):
                    fleet.load(path)
        # Control: the valid pair loads.
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m5.toml"
            path.write_text(base.replace(
                marker, marker + 'claim_delay_seconds = 30\nclaim_delay_peers = ["m5studio"]\n'))
            fleet.load(path)

    @unittest.skip("m5 release lane is intentionally disabled")
    def test_yield_bound_rejects_invalid_values(self) -> None:
        for value in ("-1", "45.5", '"2700"', "true"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as td:
                path = self._m5_with_release_yield_bound(td, value)
                with self.assertRaisesRegex(ValueError, "yield_max_wait_seconds"):
                    fleet.load(path)

    def test_runtime_measurement_is_opt_in_and_uses_host_local_store(self) -> None:
        body = HOST_CONFIGS["m5"].read_text()
        marker = 'id = "spectr-gate"\n'
        self.assertEqual(body.count(marker), 1)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m5.toml"
            path.write_text(body.replace(
                marker, marker + 'runtime_measure = true\nruntime_tags = "pulp"\n'
            ))
            data = fleet.load(path)
            lane = next(row for row in data["lane"] if row["id"] == "spectr-gate")
            env = fleet.lane_plist(data, lane)["EnvironmentVariables"]
            self.assertEqual(env["TARTCI_RUNTIME_MEASURE"], "1")
            self.assertEqual(env["TARTCI_RUNTIME_STORE"], "/Users/danielraffel/.tartci/runtime")
            self.assertEqual(env["TARTCI_RUNTIME_TAGS"], "pulp")

    def test_runtime_enrichment_requires_measurement(self) -> None:
        body = HOST_CONFIGS["m5"].read_text()
        marker = 'id = "spectr-gate"\n'
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m5.toml"
            path.write_text(body.replace(
                marker, marker + 'runtime_gh_enrich = true\n'
            ))
            with self.assertRaisesRegex(ValueError, "runtime_gh_enrich"):
                fleet.load(path)

    def test_yield_bound_requires_a_yield_target(self) -> None:
        body = HOST_CONFIGS["m5"].read_text()
        marker = 'id = "spectr-gate"\n'
        self.assertEqual(body.count(marker), 1)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m5.toml"
            path.write_text(body.replace(
                marker, marker + "yield_max_wait_seconds = 2700\n"
            ))
            with self.assertRaisesRegex(ValueError, "yield_max_wait_seconds"):
                fleet.load(path)

    @unittest.skip("m5 release lane is intentionally disabled")
    def test_m5_generated_release_lane_preserves_exact_contract(self) -> None:
        data = fleet.load(HOST_CONFIGS["m5"])
        release = next(lane for lane in data["lane"] if lane["id"] == "pulp-release")
        self.assertEqual(release["repo"], "Generous-Corp/pulp")
        self.assertEqual(release["runner_group_id"], 1)
        self.assertEqual(release["registration_scope"], "repository")
        self.assertEqual(release["supervisors"], 1)
        self.assertEqual(release["runner_idle_timeout_seconds"], 60)
        self.assertEqual(
            release["labels"],
            ["self-hosted", "macOS", "ARM64", "pulp-build-vm-release"],
        )
        self.assertEqual(
            [
                (tier["label"], tier["workflow"], tier["runner_group_id"])
                for tier in release["tier"]
            ],
            [
                ("pulp-release-tagged", "Release CLI", 1),
                ("pulp-release-tagged", "Sign and Release", 1),
                ("pulp-release-pr-gate", "Release-path PR gate", 1),
            ],
        )
        self.assertEqual(release["yield_to_workflow"], "Build and Test")
        self.assertEqual(
            release["yield_to_labels"],
            [
                "self-hosted", "macOS", "ARM64", "pulp-build",
                "pulp-build-vm", "pulp-gate-fast", "pulp-build-pr-head",
                "pulp-build-merge-group",
            ],
        )
        self.assertEqual(
            release["replaces_launchd_labels"],
            ["com.danielraffel.pulp.tart-runner-macos-release"],
        )
        self.assertNotIn("priority", release)
        rendered = fleet.rendered_plists(data)
        value = plistlib.loads(rendered[
            "com.danielraffel.tartci.tart-runner-macos-fleet.m5.pulp-release.plist"
        ])
        env = value["EnvironmentVariables"]
        self.assertEqual(env["TARTCI_RUNNER_GROUP_ID"], "1")
        self.assertEqual(env["TARTCI_RUNNER_IDLE_TIMEOUT_SECS"], "60")
        self.assertEqual(env["TARTCI_YIELD_TO_WORKFLOW_NAME"], "Build and Test")
        self.assertEqual(
            env["TARTCI_YIELD_TO_LABELS"],
            "self-hosted,macOS,ARM64,pulp-build,pulp-build-vm,pulp-gate-fast,"
            "pulp-build-pr-head,pulp-build-merge-group",
        )
        self.assertEqual(
            env["TARTCI_RUNNER_WORKFLOW_TIERS"],
            "pulp-release-tagged|Release CLI\n"
            "pulp-release-tagged|Sign and Release\n"
            "pulp-release-pr-gate|Release-path PR gate",
        )
        self.assertEqual(
            env["TARTCI_RUNNER_WORKFLOW_TIER_GROUPS"],
            "pulp-release-tagged|1\npulp-release-pr-gate|1",
        )
        provider_env = os.environ.copy()
        provider_env.update(env)
        for tier_index in (0, 1):
            with self.subTest(tier_index=tier_index):
                result = subprocess.run(
                    [
                        "/bin/bash",
                        str(ROOT / "providers" / "tart-macos" / "runner.sh"),
                        "--print-runner-contract",
                        str(tier_index),
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    env=provider_env,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout.strip(),
                    "1\trepos/Generous-Corp/pulp/actions/runners",
                )

        duplicate_env = provider_env.copy()
        duplicate_env["TARTCI_RUNNER_WORKFLOW_TIER_GROUPS"] = (
            "pulp-release-tagged|1\n"
            "pulp-release-tagged|1\n"
            "pulp-release-pr-gate|1"
        )
        duplicate = subprocess.run(
            [
                "/bin/bash",
                str(ROOT / "providers" / "tart-macos" / "runner.sh"),
                "--print-runner-contract",
                "0",
            ],
            check=False,
            capture_output=True,
            text=True,
            env=duplicate_env,
        )
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertIn(
            "workflow-tier runner groups must exactly match workflow tiers in priority order",
            duplicate.stderr,
        )
        self.assertNotIn("TARTCI_VM_LEASE_PRIORITY", env)
        self.assertNotIn("TARTCI_RUNNER_ASSIGNMENT_MODE", env)

    @unittest.skip("m5 release tiers are intentionally disabled")
    def test_workflows_sharing_a_tier_class_reject_conflicting_groups(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "conflicting-tier-groups.toml"
            path.write_text(HOST_CONFIGS["m5"].read_text().replace(
                'label = "pulp-release-tagged"\n'
                'workflow = "Sign and Release"\n'
                'runner_group_id = 1',
                'label = "pulp-release-tagged"\n'
                'workflow = "Sign and Release"\n'
                'runner_group_id = 3',
                1,
            ))
            with self.assertRaisesRegex(
                ValueError,
                "workflows sharing tier class label pulp-release-tagged must use "
                "the same runner_group_id",
            ):
                fleet.load(path)

    @unittest.skip("m5 release lane is intentionally disabled")
    def test_m5_release_lane_rejects_org_scope_and_auxiliary_authority(self) -> None:
        base = re.sub(r"^claim_rank = \d+\n", "", HOST_CONFIGS["m5"].read_text(), flags=re.M)
        fixtures = {
            "group-3": base.replace(
                'id = "pulp-release"\nrepo = "Generous-Corp/pulp"\nrunner_group_id = 1',
                'id = "pulp-release"\nrepo = "Generous-Corp/pulp"\nrunner_group_id = 3',
                1,
            ),
            "organization-scope": base.replace(
                'id = "pulp-release"\nrepo = "Generous-Corp/pulp"\nrunner_group_id = 1\nregistration_scope = "repository"',
                'id = "pulp-release"\nrepo = "Generous-Corp/pulp"\nrunner_group_id = 1\nregistration_scope = "organization"',
                1,
            ),
            "tier-group-3": base.replace(
                'label = "pulp-release-tagged"\nworkflow = "Release CLI"\nrunner_group_id = 1',
                'label = "pulp-release-tagged"\nworkflow = "Release CLI"\nrunner_group_id = 3',
                1,
            ),
            "auxiliary-retirement": base.replace(
                '  "com.danielraffel.pulp.tart-runner-macos-release",\n]',
                '  "com.danielraffel.pulp.tart-runner-macos-release",\n'
                '  "com.danielraffel.pulp.tart-runner",\n]',
                1,
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, body in fixtures.items():
                with self.subTest(name=name):
                    path = Path(td) / f"{name}.toml"
                    path.write_text(body)
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout)
                    self.assertNotIn("Traceback", result.stderr)

    def test_m3_and_m5_profiles_retire_the_exact_live_gate_controllers(self) -> None:
        m3 = tomllib.loads(HOST_CONFIGS["studio"].read_text())
        m5 = tomllib.loads(HOST_CONFIGS["m5"].read_text())
        self.assertEqual(
            [
                "com.danielraffel.pulp.tart-runner",
                "com.danielraffel.pulp.tart-runner-slot2",
            ],
            next(lane for lane in m3["lane"] if lane["id"] == "pulp-gate")
            ["replaces_launchd_labels"],
        )
        self.assertNotIn("pulp-release", {lane["id"] for lane in m5["lane"]})
        self.assertEqual(
            [
                "com.danielraffel.pulp.tart-runner-macos-gate",
                "com.danielraffel.pulp.tart-runner-macos-gate-slot2",
            ],
            next(lane for lane in m5["lane"] if lane["id"] == "pulp-gate")
            ["replaces_launchd_labels"],
        )

    def test_checked_in_config_validates_and_renders_dormant_dynamic_lanes(self) -> None:
        valid = subprocess.run(
            [str(ROOT / "tartci"), "fleet-macos", "validate", str(CONFIG)],
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertIn("lanes=4", valid.stdout)
        with tempfile.TemporaryDirectory() as td:
            rendered = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "render", str(CONFIG), "--output", td],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(rendered.returncode, 0, rendered.stderr)
            files = sorted(Path(td).glob("*.plist"))
            self.assertEqual(len(files), 5)
            values = [plistlib.loads(path.read_bytes()) for path in files]
            self.assertTrue(all(value["RunAtLoad"] for value in values))
            self.assertTrue(all(value["ExitTimeOut"] == 30 for value in values))
            self.assertTrue(all(value["AbandonProcessGroup"] is False for value in values))
            self.assertTrue(all(".tart-runner-" in value["Label"] for value in values))
            self.assertTrue(all("--name" not in value["ProgramArguments"] for value in values))
            self.assertTrue(all(value["EnvironmentVariables"]["TARTCI_GH_CLI"] == "ghapp" for value in values))
            self.assertTrue(all(
                value["EnvironmentVariables"]["SHIPYARD_GH_APP_REPO"]
                == value["EnvironmentVariables"]["TARTCI_RUNNER_REPO"]
                for value in values
            ))
            self.assertTrue(all(
                value["EnvironmentVariables"]["SHIPYARD_GITHUB_APP_ID"] == "3878000"
                and value["EnvironmentVariables"]["SHIPYARD_GITHUB_APP_PRIVATE_KEY_PATH"]
                == "/Users/danielraffel/.config/shipyard/github-apps/shipyard-local.private-key.pem"
                and value["EnvironmentVariables"]["SHIPYARD_GITHUB_APP_CACHE_DIR"]
                == "/Users/danielraffel/.config/shipyard/ghapp-cache"
                for value in values
            ))
            self.assertTrue(all(value["EnvironmentVariables"]["TARTCI_ADMISSION_CLEAN_MODE"] == "required" for value in values))
            pulp_values = [
                value for value in values
                if value["EnvironmentVariables"]["TARTCI_RUNNER_REPO"] == "Generous-Corp/pulp"
            ]
            self.assertTrue(all(
                value["EnvironmentVariables"]["TARTCI_ASSIGNMENT_SCAN_TIMEOUT_SECS"] == "180"
                for value in pulp_values
            ))
            self.assertTrue(all(
                value["EnvironmentVariables"]["TARTCI_ASSIGNMENT_SCAN_MAX_WORKERS"] == "4"
                for value in pulp_values
            ))
            self.assertTrue(all(
                "TARTCI_ASSIGNMENT_SCAN_TIMEOUT_SECS" not in value["EnvironmentVariables"]
                for value in values if value not in pulp_values
            ))
            self.assertTrue(all(value["EnvironmentVariables"]["TART_HOME"] == "/Users/danielraffel/VMs" for value in values))
            self.assertTrue(all(Path(value["StandardOutPath"]).parent == Path("/Users/danielraffel/Library/Logs/tartci") for value in values))
            repos = {value["EnvironmentVariables"]["TARTCI_RUNNER_REPO"] for value in values}
            self.assertEqual(
                repos,
                {
                    "Generous-Corp/pulp",
                    "danielraffel/spectr",
                    "Generous-Corp/forge",
                    "Generous-Corp/vellum",
                },
            )
            self.assertEqual(
                {
                    value["EnvironmentVariables"]["TARTCI_RUNNER_REPO"]:
                    value["EnvironmentVariables"]["TARTCI_RUNNER_GROUP_ID"]
                    for value in values
                },
                {repo: str(group_id) for repo, group_id in RUNNER_GROUP_IDS.items()},
            )
            pulp = next(value for value in values if value["EnvironmentVariables"]["TARTCI_RUNNER_REPO"].endswith("/pulp"))
            self.assertEqual(pulp["EnvironmentVariables"]["TARTCI_RUNNER_IDLE_TIMEOUT_SECS"], "120")
            pulp_slot2 = next(
                value for value in values
                if value["EnvironmentVariables"].get("TARTCI_RUNNER_REPO", "").endswith("/pulp")
                and value["EnvironmentVariables"].get("TARTCI_RUNNER_SLOT") == "2"
            )
            self.assertEqual(pulp_slot2["EnvironmentVariables"]["TARTCI_RUNNER_IDLE_TIMEOUT_SECS"], "120")
            spectr = next(value for value in values if value["EnvironmentVariables"]["TARTCI_RUNNER_REPO"].endswith("/spectr"))
            self.assertEqual(spectr["EnvironmentVariables"]["TARTCI_RUNNER_IDLE_TIMEOUT_SECS"], "120")
            self.assertNotIn("pulp-gate-fast", pulp["EnvironmentVariables"]["TARTCI_RUNNER_LABELS"])
            self.assertNotIn("TARTCI_VM_LEASE_PRIORITY", pulp["EnvironmentVariables"])
            self.assertNotIn("TARTCI_MACOS_VM_CORES", pulp["EnvironmentVariables"])
            # CONFIG is m1, which serves PR-head only (no merge-group).
            self.assertTrue(pulp["EnvironmentVariables"]["TARTCI_RUNNER_WORKFLOW_TIERS"].startswith("pulp-build-pr-head|"))
            self.assertNotIn("pulp-build-merge-group",
                             pulp["EnvironmentVariables"]["TARTCI_RUNNER_WORKFLOW_TIERS"])
            self.assertIn("pulp-build-pr-head", pulp["EnvironmentVariables"]["TARTCI_RUNNER_WORKFLOW_TIERS"])
            self.assertEqual(pulp["EnvironmentVariables"]["TARTCI_RUNNER_ASSIGNMENT_MODE"], "event-class-v2")
            self.assertEqual(
                pulp["EnvironmentVariables"]["TARTCI_RUNNER_WORKFLOW_TIER_GROUPS"],
                "pulp-build-pr-head|1\n"
                "pulp-release-tagged|1\npulp-release-pr-gate|1",
            )
            self.assertEqual(
                ["com.danielraffel.pulp.tart-runner-macos-gate"],
                next(lane for lane in tomllib.loads(CONFIG.read_text())["lane"] if lane["id"] == "pulp-gate")["replaces_launchd_labels"],
            )
            self.assertEqual(
                ["com.danielraffel.forge.tart-runner-macos"],
                next(lane for lane in tomllib.loads(CONFIG.read_text())["lane"] if lane["id"] == "forge-gate")["replaces_launchd_labels"],
            )
            forge = next(value for value in values if value["EnvironmentVariables"]["TARTCI_RUNNER_REPO"].endswith("/forge"))
            self.assertEqual(
                forge["EnvironmentVariables"]["TARTCI_RUNNER_CHROME_APP_DIR"],
                "/Applications/Google Chrome.app",
            )
            self.assertNotIn("TARTCI_JIT_GH_CLI", forge["EnvironmentVariables"])
            self.assertNotIn("TARTCI_JIT_GH_CLI", pulp["EnvironmentVariables"])
            self.assertEqual(
                ["com.danielraffel.vellum.tart-runner-macos"],
                next(lane for lane in tomllib.loads(CONFIG.read_text())["lane"] if lane["id"] == "vellum-gate")["replaces_launchd_labels"],
            )

    def test_receipt_counts_enabled_linux_lane_plists(self) -> None:
        # m5studio 2026-12-06: enabling a [[linux_lane]] rendered a linux-fleet
        # plist that write-receipt did not count as installed, so every install
        # failed at write-receipt, after the drain and the launcher swap.
        lane_block = re.search(r"^\[\[linux_lane\]\]\n(?:(?!^\[).*\n)*",
                               (ROOT / "profiles/m5studio-macos-fleet.toml").read_text(),
                               re.MULTILINE)
        self.assertIsNotNone(lane_block)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            agents = root / "agents"
            agents.mkdir()
            config = root / "fleet.toml"
            base = re.sub(r"^\[\[linux_lane\]\]\n(?:(?!^\[).*\n)*", "",
                          CONFIG.read_text(), flags=re.MULTILINE)
            config.write_text(base.replace("/Users/danielraffel", str(home))
                              + "\n" + lane_block.group(0))
            render = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "render", str(config), "--output", str(agents)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(render.returncode, 0, render.stderr)
            self.assertTrue(list(agents.glob("com.danielraffel.tartci.tart-runner-linux-fleet.*.plist")))
            receipt = root / "receipt.json"
            support_root = root / "support"
            copy_support_cohort(support_root)
            manifest = support_root / support_manifest.MANIFEST_NAME
            write_support_manifest(support_root, manifest)
            launch = support_root / support_manifest.LAUNCH_NAME
            launch.write_bytes(support_manifest.canonical_wrapper_bytes(support_root))
            launch.chmod(0o555)
            launch = launch.resolve()
            freeze_support_cohort(support_root, manifest)
            for plist_path in agents.glob("*.plist"):
                value = plistlib.loads(plist_path.read_bytes())
                value["ProgramArguments"][1] = str(launch)
                plist_path.write_bytes(plistlib.dumps(value, sort_keys=False))
            entrypoint = home / ".local/bin/tartci"
            support_manifest.write_wrapper(entrypoint, support_root)
            write = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "write-receipt", str(config),
                 "--agents-dir", str(agents), "--output", str(receipt),
                 "--support-root", str(support_root), "--support-manifest", str(manifest),
                 "--entrypoint", str(entrypoint),
                 "--entrypoint-source", str(entrypoint),
                 "--launch-entrypoint", str(launch),
                 "--source-authority-commit", "a" * 40],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(write.returncode, 0, write.stderr)
            self.assertTrue(any("linux-fleet" in name
                                for name in json.loads(receipt.read_text())["plists"]))
            verify = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "verify-installed", str(receipt),
                 "--config", str(config), "--agents-dir", str(agents),
                 "--support-root", str(support_root)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(verify.returncode, 0, verify.stderr)
            self.assertEqual([], fleet.unmanaged_rendered_names([p.name for p in agents.glob("*.plist")]))
            # A missing linux plist is still a mismatch, not ignored.
            next(agents.glob("com.danielraffel.tartci.tart-runner-linux-fleet.*.plist")).unlink()
            missing = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "verify-installed", str(receipt),
                 "--config", str(config), "--agents-dir", str(agents),
                 "--support-root", str(support_root)],
                text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(missing.returncode, 0)

    def test_receipt_verifies_exact_plists_and_rejects_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            agents = root / "agents"
            agents.mkdir()
            config = root / "fleet.toml"
            config.write_text(CONFIG.read_text().replace("/Users/danielraffel", str(home)))
            render = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "render", str(config), "--output", str(agents)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(render.returncode, 0, render.stderr)
            receipt = root / "receipt.json"
            support_root = root / "support"
            copy_support_cohort(support_root)
            manifest = support_root / support_manifest.MANIFEST_NAME
            write_support_manifest(support_root, manifest)
            launch = support_root / support_manifest.LAUNCH_NAME
            launch.write_bytes(support_manifest.canonical_wrapper_bytes(support_root))
            launch.chmod(0o555)
            launch = launch.resolve()
            freeze_support_cohort(support_root, manifest)
            for plist_path in agents.glob("*.plist"):
                value = plistlib.loads(plist_path.read_bytes())
                value["ProgramArguments"][1] = str(launch)
                plist_path.write_bytes(plistlib.dumps(value, sort_keys=False))
            entrypoint = home / ".local/bin/tartci"
            support_manifest.write_wrapper(entrypoint, support_root)
            write = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "write-receipt", str(config),
                 "--agents-dir", str(agents), "--output", str(receipt),
                 "--support-root", str(support_root), "--support-manifest", str(manifest),
                 "--entrypoint", str(entrypoint),
                 "--entrypoint-source", str(entrypoint),
                 "--launch-entrypoint", str(launch),
                 "--source-authority-commit", "a" * 40],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(write.returncode, 0, write.stderr)
            self.assertEqual(json.loads(receipt.read_text())["schema"], 3)
            verify = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "verify-installed", str(receipt),
                 "--config", str(config), "--agents-dir", str(agents),
                 "--support-root", str(support_root)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(verify.returncode, 0, verify.stderr)
            legacy_receipt = json.loads(receipt.read_text())
            legacy_receipt["schema"] = 2
            legacy_receipt.pop("launch_helper", None)
            receipt.write_text(json.dumps(legacy_receipt))
            verify_legacy = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "verify-installed", str(receipt),
                 "--config", str(config), "--agents-dir", str(agents),
                 "--support-root", str(support_root)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(verify_legacy.returncode, 0, verify_legacy.stderr)
            legacy_receipt["schema"] = 1
            receipt.write_text(json.dumps(legacy_receipt))
            verify_obsolete = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "verify-installed", str(receipt),
                 "--config", str(config), "--agents-dir", str(agents),
                 "--support-root", str(support_root)],
                text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(verify_obsolete.returncode, 0)
            self.assertIn("schema must be 2 or 3", verify_obsolete.stderr)
            legacy_receipt["schema"] = 3
            legacy_receipt["launch_helper"] = None
            receipt.write_text(json.dumps(legacy_receipt))
            target = next(agents.glob("*.plist"))
            base_value = plistlib.loads(target.read_bytes())
            profile = config.parent / "custom/network-profile.toml"
            profile.parent.mkdir()
            profile.write_text(
                "schema_version = 1\n[http_connect_relay]\n"
                "enabled = true\nrelay_hosts = [\"relay-a\", \"relay-b\"]\n"
                "github_cli = \"ghapp\"\n"
                "github_probe_repo = \"Generous-Corp/pulp\"\n"
                "probe_timeout_seconds = 15\n"
            )
            participation = config.parent / "participation"
            participation.write_text("0\n")
            with (
                mock.patch.object(network, "_loaded_path", return_value=None),
                mock.patch.object(network, "_reload", return_value=True),
                mock.patch.object(network, "authenticated_probe", return_value=(True, "authenticated")),
                mock.patch.object(network, "_any_tart_vm_running", return_value=False),
                mock.patch.object(network.Path, "home", return_value=home),
                mock.patch.dict(os.environ, {
                    "TARTCI_POOL_TRANSITION_LOCK": str(config.parent / "pool.lock")
                }),
            ):
                reconciled = network.reconcile(
                    profile, agents, participation_path=participation
                )
            self.assertTrue(reconciled["ok"], reconciled)
            overlay_value = plistlib.loads(target.read_bytes())
            label = overlay_value["Label"]
            network_receipt_path = network.applied_receipt_path(profile)
            verify_env = {**os.environ, "TARTCI_NETWORK_PROFILE": str(profile)}
            composed = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "verify-installed", str(receipt),
                 "--config", str(config), "--agents-dir", str(agents),
                 "--support-root", str(support_root)],
                text=True, capture_output=True, check=False, env=verify_env,
            )
            self.assertEqual(composed.returncode, 0, composed.stderr)
            stale_default = config.parent / "network-profile.applied.json"
            stale_default.write_bytes(network_receipt_path.read_bytes())
            absent_profile_env = {
                **os.environ,
                "TARTCI_NETWORK_PROFILE": str(config.parent / "absent-profile.toml"),
            }
            stale_refused = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "verify-installed", str(receipt),
                 "--config", str(config), "--agents-dir", str(agents),
                 "--support-root", str(support_root)],
                text=True, capture_output=True, check=False, env=absent_profile_env,
            )
            self.assertEqual(stale_refused.returncode, 2)
            self.assertIn("failed receipt verification", stale_refused.stderr)
            symlink_target = config.parent / "overlay-target.plist"
            symlink_target.write_bytes(target.read_bytes())
            target.unlink()
            target.symlink_to(symlink_target)
            symlinked = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "verify-installed", str(receipt),
                 "--config", str(config), "--agents-dir", str(agents),
                 "--support-root", str(support_root)],
                text=True, capture_output=True, check=False, env=verify_env,
            )
            self.assertEqual(symlinked.returncode, 2)
            self.assertIn("failed receipt verification", symlinked.stderr)
            target.unlink()
            target.write_bytes(symlink_target.read_bytes())
            overlay_value["EnvironmentVariables"]["FOREIGN_PROXY_DRIFT"] = "1"
            target.write_bytes(plistlib.dumps(overlay_value, sort_keys=False))
            network_receipt = json.loads(network_receipt_path.read_text())
            network_receipt["agents"][label]["digest"] = network._plist_digest(
                overlay_value
            )
            network_receipt_path.write_text(json.dumps(network_receipt))
            overlay_drift = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "verify-installed", str(receipt),
                 "--config", str(config), "--agents-dir", str(agents),
                 "--support-root", str(support_root)],
                text=True, capture_output=True, check=False, env=verify_env,
            )
            self.assertEqual(overlay_drift.returncode, 2)
            self.assertIn("failed receipt verification", overlay_drift.stderr)
            target.write_bytes(plistlib.dumps(base_value, sort_keys=False))
            network_receipt_path.unlink()
            stale = agents / "com.danielraffel.tartci.tart-runner-macos-fleet.m1.removed.plist"
            stale.write_bytes(next(agents.glob("*.plist")).read_bytes())
            extra = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "verify-installed", str(receipt),
                 "--config", str(config), "--agents-dir", str(agents),
                 "--support-root", str(support_root)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(extra.returncode, 2)
            self.assertIn("does not exactly match", extra.stderr)
            stale.unlink()
            target = next(agents.glob("*.plist"))
            target.write_bytes(target.read_bytes() + b"\n")
            rejected = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "verify-installed", str(receipt),
                 "--config", str(config), "--agents-dir", str(agents),
                 "--support-root", str(support_root)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(rejected.returncode, 2)
            self.assertIn("failed receipt verification", rejected.stderr)
            thaw_support_cohort(support_root)

    def test_invalid_config_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.toml"
            bad.write_text('schema=1\n[host]\nid="m1"\nhome="/x"\ntart_home="relative"\ncache_root="/c"\nlog_root="/l"\n')
            result = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("absolute path", result.stderr)

    def test_github_app_references_are_complete_and_host_local(self) -> None:
        base = CONFIG.read_text()
        fixtures = {
            "partial": base.replace(
                'cache_dir = "/Users/danielraffel/.config/shipyard/ghapp-cache"\n',
                "",
                1,
            ),
            "bad-id": base.replace('id = "3878000"', 'id = "not-an-id"', 1),
            "key-outside-root": base.replace(
                'private_key_path = "/Users/danielraffel/.config/shipyard/github-apps/shipyard-local.private-key.pem"',
                'private_key_path = "/tmp/github-app.pem"',
                1,
            ),
            "cache-traversal": base.replace(
                'cache_dir = "/Users/danielraffel/.config/shipyard/ghapp-cache"',
                'cache_dir = "/Users/danielraffel/.config/shipyard/nested/../ghapp-cache"',
                1,
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, body in fixtures.items():
                with self.subTest(name=name):
                    path = Path(td) / f"{name}.toml"
                    path.write_text(body)
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("github_app", result.stderr)

    def test_assignment_scan_timeout_is_bounded_and_v2_only(self) -> None:
        base = CONFIG.read_text()
        fixtures = {
            "too-small": base.replace(
                "assignment_scan_timeout_seconds = 180",
                "assignment_scan_timeout_seconds = 59",
                1,
            ),
            "wrong-type": base.replace(
                "assignment_scan_timeout_seconds = 180",
                'assignment_scan_timeout_seconds = "180"',
                1,
            ),
            "non-v2": base.replace(
                "min_queued_age_seconds = 0",
                "min_queued_age_seconds = 0\nassignment_scan_timeout_seconds = 180",
                1,
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, body in fixtures.items():
                with self.subTest(name=name):
                    path = Path(td) / f"{name}.toml"
                    path.write_text(body)
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("assignment_scan_timeout_seconds", result.stderr)

    def test_host_agent_floor_is_validated(self) -> None:
        base = CONFIG.read_text()
        knob = "github_api_timeout_seconds = 30"
        self.assertIn(knob, base)
        cases = {
            "valid": (f"{knob}\nagent_floor_cores = 6\nagent_floor_pool_cores = 6", 0),
            "pool-below-floor": (
                f"{knob}\nagent_floor_cores = 6\nagent_floor_pool_cores = 4", 2
            ),
            "wrong-type": (f'{knob}\nagent_floor_cores = "6"', 2),
            "negative": (f"{knob}\nagent_floor_cores = -1", 2),
            "qos-utility": (f'{knob}\nagent_floor_qos = "utility"', 0),
            "qos-unknown": (f'{knob}\nagent_floor_qos = "maintenance"', 2),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, (replacement, expected) in cases.items():
                with self.subTest(name=name):
                    path = Path(td) / f"{name}.toml"
                    path.write_text(base.replace(knob, replacement, 1))
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                    if expected:
                        self.assertIn("host.agent_floor", result.stderr)

    def test_host_github_api_timeout_is_bounded(self) -> None:
        base = CONFIG.read_text()
        fixtures = {
            "too-small": base.replace(
                "github_api_timeout_seconds = 30",
                "github_api_timeout_seconds = 4",
                1,
            ),
            "too-large": base.replace(
                "github_api_timeout_seconds = 30",
                "github_api_timeout_seconds = 61",
                1,
            ),
            "wrong-type": base.replace(
                "github_api_timeout_seconds = 30",
                'github_api_timeout_seconds = "30"',
                1,
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, body in fixtures.items():
                with self.subTest(name=name):
                    path = Path(td) / f"{name}.toml"
                    path.write_text(body)
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("host.github_api_timeout_seconds", result.stderr)

    def test_current_job_observation_budgets_are_bounded(self) -> None:
        base = CONFIG.read_text()
        pin = "github_api_timeout_seconds = 30"
        fixtures = {
            "attempt-too-small": (
                f"{pin}\ncurrent_job_attempt_timeout_seconds = 29",
                "host.current_job_attempt_timeout_seconds",
            ),
            "attempt-too-large": (
                f"{pin}\ncurrent_job_attempt_timeout_seconds = 601",
                "host.current_job_attempt_timeout_seconds",
            ),
            "attempt-wrong-type": (
                f'{pin}\ncurrent_job_attempt_timeout_seconds = "120"',
                "host.current_job_attempt_timeout_seconds",
            ),
            "budget-too-small": (
                f"{pin}\ncurrent_job_lifecycle_budget_seconds = 59",
                "host.current_job_lifecycle_budget_seconds",
            ),
            "budget-too-large": (
                f"{pin}\ncurrent_job_lifecycle_budget_seconds = 1801",
                "host.current_job_lifecycle_budget_seconds",
            ),
            # An attempt is lowered to whatever the budget has left, so a
            # budget under the attempt silently shortens every observation.
            "budget-under-attempt": (
                f"{pin}\ncurrent_job_attempt_timeout_seconds = 120"
                "\ncurrent_job_lifecycle_budget_seconds = 119",
                "at least",
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, (block, expected) in fixtures.items():
                with self.subTest(name=name):
                    path = Path(td) / f"{name}.toml"
                    path.write_text(base.replace(pin, block, 1))
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(
                        result.returncode, 2, result.stdout + result.stderr
                    )
                    self.assertIn(expected, result.stderr)

    def test_current_job_observation_budget_renders_or_falls_back(self) -> None:
        """A declared budget reaches the lane; an omitted one leaves the default."""
        base = CONFIG.read_text()
        pin = "github_api_timeout_seconds = 30"
        declared = base.replace(
            pin,
            f"{pin}\ncurrent_job_attempt_timeout_seconds = 150"
            "\ncurrent_job_lifecycle_budget_seconds = 450",
            1,
        )
        attempt_key = "TARTCI_CAPTURE_CURRENT_JOB_ATTEMPT_TIMEOUT_SECS"
        budget_key = "TARTCI_CAPTURE_CURRENT_JOB_LIFECYCLE_BUDGET_SECS"
        with tempfile.TemporaryDirectory() as td:
            for name, body, expected in (
                ("declared", declared, ("150", "450")),
                ("omitted", base, (None, None)),
            ):
                with self.subTest(name=name):
                    config = Path(td) / f"{name}.toml"
                    config.write_text(body)
                    out = Path(td) / f"{name}-out"
                    rendered = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "render", str(config),
                         "--output", str(out)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(rendered.returncode, 0, rendered.stderr)
                    plists = [
                        plistlib.loads(path.read_bytes())
                        for path in out.glob("*.plist")
                    ]
                    self.assertTrue(plists, "render produced no lane plists")
                    self.assertEqual(
                        {
                            (
                                value["EnvironmentVariables"].get(attempt_key),
                                value["EnvironmentVariables"].get(budget_key),
                            )
                            for value in plists
                        },
                        {expected},
                    )
        # An omitted key leaves the provider default in force, so the default is
        # the value an unpinned host actually observes with.
        runner = (ROOT / "providers" / "tart-macos" / "runner.sh").read_text()
        self.assertIn(f"${{{attempt_key}-120}}", runner)
        self.assertIn(f"${{{budget_key}-360}}", runner)

    def test_assignment_scan_workers_are_bounded_and_v2_only(self) -> None:
        base = CONFIG.read_text()
        fixtures = {
            "zero": base.replace(
                "assignment_scan_max_workers = 4",
                "assignment_scan_max_workers = 0",
                1,
            ),
            "too-many": base.replace(
                "assignment_scan_max_workers = 4",
                "assignment_scan_max_workers = 5",
                1,
            ),
            "wrong-type": base.replace(
                "assignment_scan_max_workers = 4",
                'assignment_scan_max_workers = "4"',
                1,
            ),
            "non-v2": base.replace(
                "min_queued_age_seconds = 0",
                "min_queued_age_seconds = 0\nassignment_scan_max_workers = 4",
                1,
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, body in fixtures.items():
                with self.subTest(name=name):
                    path = Path(td) / f"{name}.toml"
                    path.write_text(body)
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("assignment_scan_max_workers", result.stderr)

    def test_top_tier_receipt_age_is_bounded_and_v2_only(self) -> None:
        base = CONFIG.read_text()
        key = "assignment_top_tier_receipt_max_age_seconds"
        fixtures = {
            "negative": base.replace(f"{key} = 180", f"{key} = -1", 1),
            "too-large": base.replace(f"{key} = 180", f"{key} = 301", 1),
            "wrong-type": base.replace(f"{key} = 180", f'{key} = "180"', 1),
            "non-v2": base.replace(
                "min_queued_age_seconds = 0",
                f"min_queued_age_seconds = 0\n{key} = 180",
                1,
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, body in fixtures.items():
                with self.subTest(name=name):
                    path = Path(td) / f"{name}.toml"
                    path.write_text(body)
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn(key, result.stderr)

    def test_pre_clone_check_is_a_v2_boolean(self) -> None:
        key = "assignment_pre_clone_demand_check"
        # The shipped m1 profile enables it; fixtures inject their own value.
        base, count = re.subn(rf"^{key} = true\n", "", CONFIG.read_text(), flags=re.M)
        self.assertEqual(count, 1)
        self.assertNotIn(key, base)
        anchor = "assignment_feed_rescue = true"
        self.assertEqual(base.count(anchor), 1)
        fixtures = {
            "wrong-type": base.replace(anchor, f'{anchor}\n{key} = "true"', 1),
            "int": base.replace(anchor, f"{anchor}\n{key} = 1", 1),
            "non-v2": base.replace('priority = "vm"', f'priority = "vm"\n{key} = true', 1),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, body in fixtures.items():
                with self.subTest(name=name):
                    path = Path(td) / f"{name}.toml"
                    path.write_text(body)
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn(key, result.stderr)
            for value, expected in (("true", "1"), ("false", None)):
                with self.subTest(accepted=value):
                    path = Path(td) / f"ok-{value}.toml"
                    path.write_text(base.replace(anchor, f"{anchor}\n{key} = {value}", 1))
                    rendered = fleet.rendered_plists(fleet.load(path))
                    pulp_slots = 0
                    for body in rendered.values():
                        env = plistlib.loads(body)["EnvironmentVariables"]
                        if env["TARTCI_QUEUE_LANE_ID"].startswith("m1-pulp-gate"):
                            pulp_slots += 1
                            self.assertEqual(env.get("TARTCI_ASSIGNMENT_V2_PRE_CLONE_CHECK"), expected)
                        else:
                            self.assertNotIn("TARTCI_ASSIGNMENT_V2_PRE_CLONE_CHECK", env)
                    self.assertEqual(pulp_slots, 2)

    def test_pre_clone_check_is_on_every_pulp_gate_slot_only(self) -> None:
        """The two pulp-gate slots of m1, m3, m5 and m5studio, and no other lane."""
        env_key = "TARTCI_ASSIGNMENT_V2_PRE_CLONE_CHECK"
        profiles = sorted((ROOT / "profiles").glob("*-macos-fleet.toml"))
        self.assertGreaterEqual(len(profiles), 4)
        enabled = []
        for profile in profiles:
            with self.subTest(profile=profile.name):
                cfg = fleet.load(profile)
                for body in fleet.rendered_plists(cfg).values():
                    env = plistlib.loads(body)["EnvironmentVariables"]
                    if env_key in env:
                        enabled.append((profile.name, env["TARTCI_QUEUE_LANE_ID"]))
                        self.assertEqual(env[env_key], "1")
                        self.assertEqual(env["TARTCI_RUNNER_ASSIGNMENT_MODE"], "event-class-v2")
        self.assertEqual(sorted(enabled), [
            ("m1-macos-fleet.toml", "m1-pulp-gate"),
            ("m1-macos-fleet.toml", "m1-pulp-gate-slot2"),
            ("m3-macos-fleet.toml", "studio-pulp-gate"),
            ("m3-macos-fleet.toml", "studio-pulp-gate-slot2"),
            ("m5-macos-fleet.toml", "m5-pulp-gate"),
            ("m5-macos-fleet.toml", "m5-pulp-gate-slot2"),
            ("m5studio-macos-fleet.toml", "m5studio-pulp-gate"),
            ("m5studio-macos-fleet.toml", "m5studio-pulp-gate-slot2"),
        ])

    def test_fleet_claim_peers_is_a_lane_boolean_wired_to_the_env(self) -> None:
        key = "assignment_fleet_claim_peers"
        base = CONFIG.read_text()
        # Shipped only on the vellum-gate lane (see the test below).
        self.assertEqual(len(re.findall(rf"^{key}\s*=", base, re.M)), 1)
        anchor = "assignment_feed_rescue = true"
        self.assertEqual(base.count(anchor), 1)
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.toml"
            bad.write_text(base.replace(anchor, f'{anchor}\n{key} = "yes"', 1))
            result = subprocess.run([str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                                    text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn(key, result.stderr)
            ok = Path(td) / "ok.toml"
            ok.write_text(base.replace(anchor, f"{anchor}\n{key} = true", 1))
            envs = [plistlib.loads(b)["EnvironmentVariables"]
                    for b in fleet.rendered_plists(fleet.load(ok)).values()]
            wired = [e["TARTCI_QUEUE_LANE_ID"] for e in envs if e.get("TARTCI_JOB_CLAIM_FLEET_PEERS") == "1"]
            self.assertEqual(sorted(wired), ["m1-pulp-gate", "m1-pulp-gate-slot2", "m1-vellum-gate"])

    def test_only_the_vellum_lane_reads_peers(self) -> None:
        # Vellum's single-job demand booted a VM on every free host (31 of 65
        # boots got no job, 2026-11-01..04), so its lane reads peers' claims on
        # every host. Every other lane stays off until its own canary.
        profiles = sorted((ROOT / "profiles").glob("*-macos-fleet.toml"))
        self.assertGreaterEqual(len(profiles), 4)
        vellum_keys: dict[str, str] = {}
        for profile in profiles:
            for body in fleet.rendered_plists(fleet.load(profile)).values():
                env = plistlib.loads(body)["EnvironmentVariables"]
                lane = env.get("TARTCI_QUEUE_LANE_ID")
                is_vellum = env.get("TARTCI_RUNNER_REPO") == "Generous-Corp/vellum"
                with self.subTest(profile=profile.name, lane=lane):
                    if not is_vellum:
                        self.assertNotIn("TARTCI_JOB_CLAIM_FLEET_PEERS", env)
                        self.assertNotIn("TARTCI_JOB_CLAIM_LABELS", env)
                        continue
                    self.assertEqual(env.get("TARTCI_JOB_CLAIM_FLEET_PEERS"), "1")
                    claim_labels = env["TARTCI_JOB_CLAIM_LABELS"]
                    # The claim labels are what every Vellum job requests and
                    # what every host's runner advertises.
                    self.assertTrue(set(claim_labels.split(",")) <= set(
                        env["TARTCI_RUNNER_LABELS"].split(",")))
                    vellum_keys[lane] = job_claim.claim_key(env["TARTCI_RUNNER_REPO"], claim_labels)
        # Peers' claims only count when the keys match: one key on every host.
        # Keyed by the lane's own labels, each host's per-host pin would give
        # four different keys and the setting would do nothing.
        self.assertGreaterEqual(len(vellum_keys), len(profiles))
        self.assertEqual(len(set(vellum_keys.values())), 1, vellum_keys)

    def test_job_claim_labels_must_be_shared_advertised_labels(self) -> None:
        base = CONFIG.read_text()
        good = 'job_claim_labels = ["self-hosted", "macOS", "ARM64"]'
        self.assertEqual(base.count(good), 1)
        with tempfile.TemporaryDirectory() as td:
            for value in ('["self-hosted", "not-advertised"]', "[]", '"self-hosted"',
                          '["self-hosted", "self-hosted"]', '["a,b"]'):
                with self.subTest(value=value):
                    bad = Path(td) / "bad.toml"
                    bad.write_text(base.replace(good, f"job_claim_labels = {value}", 1))
                    result = subprocess.run([str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                                            text=True, capture_output=True, check=False)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("job_claim_labels", result.stderr)

    def test_job_claim_max_age_is_bounded_and_m1_declares_the_ttl(self) -> None:
        base = CONFIG.read_text()
        self.assertIn("job_claim_max_age_seconds = 1800", base)
        with tempfile.TemporaryDirectory() as td:
            for value in ("59", "1801", '"900"', "true"):
                with self.subTest(value=value):
                    bad = Path(td) / "bad.toml"
                    bad.write_text(base.replace("job_claim_max_age_seconds = 1800",
                                                f"job_claim_max_age_seconds = {value}", 1))
                    result = subprocess.run([str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                                            text=True, capture_output=True, check=False)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("job_claim_max_age_seconds", result.stderr)

    @staticmethod
    def _profile_without_idle_retarget() -> str:
        """The m1 profile with its canary knob removed, so fixtures can inject
        their own value without a duplicate TOML key."""
        base, count = re.subn(
            r"^assignment_idle_retarget_seconds = \d+\n", "", CONFIG.read_text(), flags=re.M
        )
        assert count <= 1, count
        return base

    def test_idle_retarget_is_bounded_and_v2_only(self) -> None:
        base = self._profile_without_idle_retarget()
        key = "assignment_idle_retarget_seconds"
        anchor = "assignment_feed_rescue = true"
        self.assertEqual(base.count(anchor), 1)
        fixtures = {
            "negative": base.replace(anchor, f"{anchor}\n{key} = -1", 1),
            "below-floor": base.replace(anchor, f"{anchor}\n{key} = 59", 1),
            "too-large": base.replace(anchor, f"{anchor}\n{key} = 3601", 1),
            "wrong-type": base.replace(anchor, f'{anchor}\n{key} = "120"', 1),
            "bool": base.replace(anchor, f"{anchor}\n{key} = true", 1),
            # The spectr lane is not event-class-v2; the knob is meaningless there.
            "non-v2": base.replace('priority = "vm"', f'priority = "vm"\n{key} = 120', 1),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, body in fixtures.items():
                with self.subTest(name=name):
                    path = Path(td) / f"{name}.toml"
                    path.write_text(body)
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn(key, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
            for value in (0, 60, 120, 3600):
                with self.subTest(accepted=value):
                    path = Path(td) / f"ok-{value}.toml"
                    path.write_text(base.replace(anchor, f"{anchor}\n{key} = {value}", 1))
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_idle_retarget_renders_only_when_a_profile_opts_in(self) -> None:
        """Only the trial hosts' profiles declare the retarget, and only on
        their pulp-gate slots; every other shipped host and lane is unaffected."""
        env_key = "TARTCI_ASSIGNMENT_V2_IDLE_RETARGET_SECS"
        canary = {"m1": "120", "studio": "120", "m5": "120", "m5studio": "120"}
        for host_id, config in HOST_CONFIGS.items():
            with self.subTest(shipped=host_id):
                rendered = fleet.rendered_plists(fleet.load(config))
                self.assertGreater(len(rendered), 0)
                for body in rendered.values():
                    env = plistlib.loads(body)["EnvironmentVariables"]
                    on_pulp_gate = env["TARTCI_QUEUE_LANE_ID"].startswith(f"{host_id}-pulp-gate")
                    if host_id in canary and on_pulp_gate:
                        self.assertEqual(env.get(env_key), canary[host_id])
                    else:
                        self.assertNotIn(env_key, env)
                    # Control: the V2 mode itself IS rendered on the pulp slots,
                    # so an absent retarget key is a real absence.
                    if env["TARTCI_QUEUE_LANE_ID"].startswith(f"{host_id}-pulp-gate"):
                        self.assertEqual(env["TARTCI_RUNNER_ASSIGNMENT_MODE"], "event-class-v2")
        base = self._profile_without_idle_retarget()
        anchor = "assignment_feed_rescue = true"
        with tempfile.TemporaryDirectory() as td:
            for value, expected in ((120, "120"), (0, None)):
                with self.subTest(value=value):
                    path = Path(td) / f"m1-{value}.toml"
                    path.write_text(
                        base.replace(anchor, f"{anchor}\nassignment_idle_retarget_seconds = {value}", 1)
                    )
                    rendered = fleet.rendered_plists(fleet.load(path))
                    pulp_slots = 0
                    for body in rendered.values():
                        env = plistlib.loads(body)["EnvironmentVariables"]
                        if env["TARTCI_QUEUE_LANE_ID"].startswith("m1-pulp-gate"):
                            pulp_slots += 1
                            self.assertEqual(env.get("TARTCI_ASSIGNMENT_V2_IDLE_RETARGET_SECS"), expected)
                        else:
                            self.assertNotIn(env_key, env)
                    self.assertEqual(pulp_slots, 2)

    # The exact per-slot class order every pulp-gate slot renders. Each host
    # has exactly one release-first slot; the other slot keeps merge-group
    # ahead of PR-head to protect merge order.
    RELEASE_FIRST_ORDER = ("pulp-release-tagged,pulp-release-pr-gate,"
                           "pulp-build-merge-group,pulp-build-pr-head")
    SHIPPED_SLOT_ORDERS = {
        ".m1.pulp-gate.plist": "pulp-build-pr-head,pulp-release-tagged,pulp-release-pr-gate",
        ".m1.pulp-gate.slot2.plist": "pulp-release-tagged,pulp-release-pr-gate,pulp-build-pr-head",
        ".studio.pulp-gate.plist": RELEASE_FIRST_ORDER,
        ".studio.pulp-gate.slot2.plist": ("pulp-build-merge-group,pulp-build-pr-head,"
                                          "pulp-release-tagged,pulp-release-pr-gate"),
        ".m5.pulp-gate.plist": None,
        ".m5.pulp-gate.slot2.plist": None,
        ".m5studio.pulp-gate.plist": RELEASE_FIRST_ORDER,
        # Release-first canary: tagged releases first, then this slot's gate order.
        ".m5studio.pulp-gate.slot2.plist": ("pulp-release-tagged,pulp-build-merge-group,"
                                             "pulp-build-pr-head,pulp-release-pr-gate"),
    }

    def test_m5studio_slot2_prefers_merge_group_before_pr_head(self) -> None:
        rendered = fleet.rendered_plists(fleet.load(ROOT / "profiles" / "m5studio-macos-fleet.toml"))
        slot2 = [
            plistlib.loads(body)["EnvironmentVariables"]
            for name, body in rendered.items()
            if name.endswith(".m5studio.pulp-gate.slot2.plist")
        ]
        self.assertEqual(len(slot2), 1)
        self.assertEqual(
            slot2[0]["TARTCI_ASSIGNMENT_V2_TIER_ORDER"],
            "pulp-release-tagged,pulp-build-merge-group,pulp-build-pr-head,pulp-release-pr-gate",
        )

    def test_slot_tier_orders_are_pinned_exactly_on_every_pulp_gate_slot(self) -> None:
        """Every pulp-gate slot's rendered order is pinned, so neither m3's
        merge-group preference on slot 2 nor any host's release-first slot can be
        dropped or swapped by accident; no other lane renders an order."""
        env_key = "TARTCI_ASSIGNMENT_V2_TIER_ORDER"
        seen = set()
        for host_id, config in HOST_CONFIGS.items():
            rendered = fleet.rendered_plists(fleet.load(config))
            for name, body in rendered.items():
                env = plistlib.loads(body)["EnvironmentVariables"]
                suffix = next((s for s in self.SHIPPED_SLOT_ORDERS if name.endswith(s)), None)
                with self.subTest(plist=name):
                    if suffix is None:
                        self.assertNotIn(env_key, env)
                        continue
                    seen.add(suffix)
                    self.assertEqual(env.get(env_key), self.SHIPPED_SLOT_ORDERS[suffix])
                    # The slot still registers every class in configured
                    # order, so runner groups and tier numbers are unchanged.
                    self.assertEqual(
                        env["TARTCI_RUNNER_WORKFLOW_TIERS"].splitlines()[0],
                        f"{gate_classes(host_id)[0]}|Build and Test",
                    )
        self.assertEqual(seen, set(self.SHIPPED_SLOT_ORDERS))

    def test_slot_tier_order_is_a_complete_permutation_on_a_real_slot(self) -> None:
        base = HOST_CONFIGS["studio"].read_text()
        key = "assignment_slot_tier_order"
        # Locate the shipped line by pattern, not exact text, and prove each
        # rewrite below actually replaced it.
        pattern = re.compile(rf"(?m)^{key} = .*$")
        self.assertEqual(len(pattern.findall(base)), 1)
        mg, pr = '"pulp-build-merge-group"', '"pulp-build-pr-head"'
        tagged, pr_gate = '"pulp-release-tagged"', '"pulp-release-pr-gate"'
        full = f"[{pr}, {mg}, {tagged}, {pr_gate}]"
        rejected = {
            "missing-release-classes": f"{key} = {{ 2 = [{pr}, {mg}] }}",
            "missing-class": f"{key} = {{ 2 = [{pr}, {mg}, {tagged}] }}",
            "duplicate": f"{key} = {{ 2 = [{pr}, {pr}, {tagged}, {pr_gate}] }}",
            "unknown-class": f'{key} = {{ 2 = [{pr}, {mg}, {tagged}, "pulp-other"] }}',
            "no-such-slot": f"{key} = {{ 3 = {full} }}",
            "zero-slot": f"{key} = {{ 0 = {full} }}",
            "padded-slot": f"{key} = {{ 02 = {full} }}",
            "not-a-table": f"{key} = {full}",
            "wrong-type": f"{key} = {{ 2 = {pr} }}",
        }

        def rewrite(replacement: str) -> str:
            body, count = pattern.subn(replacement, base, count=1)
            self.assertEqual(count, 1)
            self.assertIn(replacement, body)
            return body

        with tempfile.TemporaryDirectory() as td:
            for name, replacement in rejected.items():
                with self.subTest(name=name):
                    path = Path(td) / f"{name}.toml"
                    path.write_text(rewrite(replacement))
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn(key, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
            # A non-V2 lane (spectr) cannot carry a preference order.
            line = pattern.search(base).group(0)
            non_v2 = base.replace(line + "\n", "", 1).replace(
                'repo = "danielraffel/spectr"',
                'repo = "danielraffel/spectr"\n' + line, 1,
            )
            self.assertNotEqual(non_v2, base)
            path = Path(td) / "non-v2.toml"
            path.write_text(non_v2)
            result = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn(key, result.stderr)
            # Control: the shipped line and the configured order both validate.
            for name, replacement in {
                "shipped": line,
                "configured": f"{key} = {{ 1 = [{mg}, {pr}, {tagged}, {pr_gate}] }}",
            }.items():
                with self.subTest(accepted=name):
                    path = Path(td) / f"ok-{name}.toml"
                    path.write_text(rewrite(replacement))
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_process_type_accepts_only_documented_launchd_values(self) -> None:
        base = CONFIG.read_text()
        self.assertIn('process_type = "Standard"', base)
        rejected = {
            "unknown": 'process_type = "Fast"',
            "lowercase": 'process_type = "adaptive"',
            "wrong-type": "process_type = 1",
            "empty": 'process_type = ""',
        }
        with tempfile.TemporaryDirectory() as td:
            for name, replacement in rejected.items():
                with self.subTest(name=name):
                    path = Path(td) / f"{name}.toml"
                    path.write_text(
                        base.replace('process_type = "Standard"', replacement, 1)
                    )
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(
                        result.returncode, 2, result.stdout + result.stderr
                    )
                    self.assertIn("process_type", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
            for value in fleet.SUPERVISOR_PROCESS_TYPES:
                with self.subTest(accepted=value):
                    path = Path(td) / f"ok-{value}.toml"
                    path.write_text(
                        base.replace(
                            'process_type = "Standard"',
                            f'process_type = "{value}"',
                            1,
                        )
                    )
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_background_band_process_types_are_refused(self) -> None:
        # Background always, and Adaptive whenever launchd sees no XPC
        # transaction, run the supervisor in the darwinbg band while it holds
        # the host-global observation lock. That starved every lane on a host.
        base = CONFIG.read_text()
        with tempfile.TemporaryDirectory() as td:
            for value in ("Background", "Adaptive"):
                with self.subTest(refused=value):
                    path = Path(td) / f"band-{value}.toml"
                    path.write_text(
                        base.replace(
                            'process_type = "Standard"',
                            f'process_type = "{value}"',
                            1,
                        )
                    )
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("darwinbg", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

    def test_an_undeclared_lane_renders_the_standard_default(self) -> None:
        body = CONFIG.read_text().replace('process_type = "Standard"\n', "", 1)
        self.assertNotIn("process_type", body)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "no-process-type.toml"
            path.write_text(body)
            output = Path(td) / "rendered"
            rendered = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "render",
                 str(path), "--output", str(output)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(rendered.returncode, 0, rendered.stderr)
            values = [
                plistlib.loads(plist.read_bytes())
                for plist in sorted(output.glob("*.plist"))
            ]
            self.assertTrue(values)
            self.assertEqual(
                {value["ProcessType"] for value in values}, {"Standard"}
            )

    def test_no_shipped_supervisor_renders_in_the_background_band(self) -> None:
        for host_id, config in HOST_CONFIGS.items():
            with self.subTest(host=host_id):
                with tempfile.TemporaryDirectory() as td:
                    rendered = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "render",
                         str(config), "--output", td],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(rendered.returncode, 0, rendered.stderr)
                    by_label = {
                        value["Label"]: value["ProcessType"]
                        for value in (
                            plistlib.loads(plist.read_bytes())
                            for plist in sorted(Path(td).glob("*.plist"))
                        )
                    }
                self.assertTrue(by_label)
                # Every supervisor shares the host observation lock, so none
                # may hold it from the darwinbg band.
                # Spelled out rather than read from the module, so loosening
                # the module's allow-list cannot also loosen this guard.
                in_band = {
                    label: kind for label, kind in by_label.items()
                    if kind in {"Background", "Adaptive"}
                }
                self.assertEqual(in_band, {})

    def test_supervisor_count_wrong_type_fails_without_traceback(self) -> None:
        body = CONFIG.read_text().replace("supervisors = 2", 'supervisors = "2"', 1)
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad-supervisors.toml"
            bad.write_text(body)
            result = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                text=True, capture_output=True, check=False,
            )
        self.assertEqual(result.returncode, 2)
        self.assertIn("supervisors must be 1 or 2", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def _trusted_release(self, **overrides) -> tuple[dict, list[dict]]:
        host = {"home": "/Users/x", "cache_root": "/Users/x/.cache/pulp-ci"}
        lane = {
            "id": "pulp-release", "repo": "Generous-Corp/pulp", "runner_group_id": 12,
            "cache_root": "/Users/x/.cache/pulp-ci-trusted",
            "tier": [{"label": "pulp-release-tagged", "runner_group_id": 12}],
        }
        lane.update(overrides)
        return host, [{"id": "pulp-gate", "repo": "Generous-Corp/pulp",
                       "runner_group_id": 1}, lane]

    def test_lane_cache_root_accepts_a_trusted_runner_group(self) -> None:
        host, lanes = self._trusted_release()
        fleet.validate_lane_cache_roots(host, lanes)
        twin = dict(lanes[1], id="pulp-release-2")
        fleet.validate_lane_cache_roots(host, lanes + [twin])

    def test_lane_cache_root_refuses_what_an_untrusted_job_could_write(self) -> None:
        cases = {
            "repository group": (
                {"runner_group_id": 1,
                 "tier": [{"label": "pulp-release-tagged", "runner_group_id": 1}]},
                "repository-wide group 1"),
            "repository scope": ({"registration_scope": "repository"},
                                 "repository-wide group 1"),
            "tier leaves the group": (
                {"tier": [{"label": "pulp-release-pr-gate", "runner_group_id": 1}]},
                "leaves runner group"),
            "the host root": ({"cache_root": "/Users/x/.cache/pulp-ci"}, "host.cache_root"),
            "inside the host root": (
                {"cache_root": "/Users/x/.cache/pulp-ci/trusted"}, "host.cache_root"),
            "containing the host root": ({"cache_root": "/Users/x/.cache"}, "host.cache_root"),
            "relative": ({"cache_root": "cache/trusted"}, "normalized absolute"),
            "unnormalized": ({"cache_root": "/Users/x/./trusted"}, "normalized absolute"),
            "tart --dir separator": ({"cache_root": "/Users/x/a:b"}, "normalized absolute"),
            "not a string": ({"cache_root": 7}, "absolute path"),
            "outside home and /Volumes": ({"cache_root": "/opt/pulp-trusted"}, "below host.home"),
            "shared world-writable dir": ({"cache_root": "/Users/Shared/pulp-trusted"},
                                          "below host.home"),
            "the home itself": ({"cache_root": "/Users/x"}, "below host.home"),
            "a volume mount point": ({"cache_root": "/Volumes/Workshop"}, "below host.home"),
        }
        for name, (overrides, message) in cases.items():
            with self.subTest(name=name):
                host, lanes = self._trusted_release(**overrides)
                with self.assertRaisesRegex(ValueError, message):
                    fleet.validate_lane_cache_roots(host, lanes)

    def test_lane_cache_root_on_a_volume_is_accepted(self) -> None:
        host, lanes = self._trusted_release(cache_root="/Volumes/NoSuchVolume/ci/trusted")
        fleet.validate_lane_cache_roots(host, lanes)

    def test_disk_probe_requires_cache_volume_to_match_vm_store(self) -> None:
        host = {
            "home": "/Users/x",
            "tart_home": "/Volumes/Atelier/VMs",
            "cache_root": "/Users/x/.cache/pulp-ci",
        }
        with self.assertRaisesRegex(ValueError, "disk probe paths.*cache_root"):
            fleet.validate_disk_probe_volumes(host, [{"id": "pulp-gate"}])

    def test_disk_probe_volume_allowlist_is_explicit(self) -> None:
        host = {
            "home": "/Users/x",
            "tart_home": "/Volumes/Atelier/VMs",
            "cache_root": "/Users/x/.cache/pulp-ci",
        }
        fleet.validate_disk_probe_volumes(host, [{
            "id": "pulp-gate",
            "disk_probe_allow_volumes": ["/"],
        }])

    def test_disk_denial_details_ignore_a_non_object_receipt(self) -> None:
        blocked = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        with tempfile.TemporaryDirectory() as raw:
            for body in ("[]", '"x"', "7", "null"):
                (Path(raw) / "r1.disk-admission.json").write_text(body)
                self.assertEqual(fleet.disk_denial_details(raw, "r1", blocked), {})

    def test_disk_probe_allowlist_accepts_a_volumes_mount_path(self) -> None:
        host = {
            "home": "/Users/x",
            "tart_home": "/Volumes/Atelier/VMs",
            "cache_root": "/Volumes/Other/cache",
        }
        fleet.validate_disk_probe_volumes(host, [{
            "id": "pulp-gate",
            "disk_probe_allow_volumes": ["/Volumes/Other"],
        }])

    def test_lane_cache_root_through_a_symlink_is_refused(self) -> None:
        # A lane root reached through a link would mount the link's target,
        # e.g. the host-wide root every PR gate VM writes.
        with tempfile.TemporaryDirectory() as td:
            home = Path(os.path.realpath(td))
            shared = home / ".cache" / "pulp-ci"
            (shared / "ccache").mkdir(parents=True)
            for link, root in (("trusted", "trusted"), ("caches", "caches/trusted")):
                with self.subTest(link=link):
                    (home / link).symlink_to(shared)
                    host = {"home": str(home), "cache_root": str(shared)}
                    _, lanes = self._trusted_release(cache_root=str(home / root))
                    with self.assertRaisesRegex(ValueError, "is a symlink"):
                        fleet.validate_lane_cache_roots(host, lanes)
            real = home / "real-trusted"
            real.mkdir()
            _, lanes = self._trusted_release(cache_root=str(real))
            fleet.validate_lane_cache_roots({"home": str(home), "cache_root": str(shared)}, lanes)

    def test_lane_cache_root_is_owned_by_one_group(self) -> None:
        host, lanes = self._trusted_release()
        other_group = dict(lanes[1], id="other", runner_group_id=13,
                           tier=[{"label": "x", "runner_group_id": 13}])
        with self.assertRaisesRegex(ValueError, "another repository or runner group"):
            fleet.validate_lane_cache_roots(host, lanes + [other_group])
        nested = dict(lanes[1], id="nested", cache_root="/Users/x/.cache/pulp-ci-trusted/n")
        with self.assertRaisesRegex(ValueError, "nest"):
            fleet.validate_lane_cache_roots(host, lanes + [nested])

    @unittest.skip("m5 release lane is intentionally disabled")
    def test_lane_cache_root_renders_only_into_its_own_lane(self) -> None:
        data = fleet.load(HOST_CONFIGS["m5"])
        release = next(lane for lane in data["lane"] if lane["id"] == "pulp-release")
        trusted = data["host"]["home"] + "/.cache/pulp-ci-trusted"
        release["cache_root"] = trusted
        envs = {
            name: plistlib.loads(body)["EnvironmentVariables"]
            for name, body in fleet.rendered_plists(data).items()
        }
        release_env = envs[
            "com.danielraffel.tartci.tart-runner-macos-fleet.m5.pulp-release.plist"]
        self.assertEqual(release_env["TARTCI_CI_CACHE"], trusted)
        self.assertEqual(release_env["TARTCI_HOST_CI_CACHE"], data["host"]["cache_root"])
        others = {name: env for name, env in envs.items()
                  if ".pulp-release." not in name and not name.endswith(".pulp-release.plist")}
        self.assertEqual({env["TARTCI_CI_CACHE"] for env in others.values()},
                         {data["host"]["cache_root"]})
        self.assertFalse(any("TARTCI_HOST_CI_CACHE" in env for env in others.values()))

    def test_every_writable_vm_mount_lives_under_the_lane_cache_root(self) -> None:
        # A lane cache_root isolates only what runner.sh mounts from
        # $CACHE_ROOT. ccache AND configure-checks are both writable, and the
        # configure-check cache holds CMake that Pulp include()s, so neither
        # may come from anywhere else. Read-only mounts may.
        body = (ROOT / "providers" / "tart-macos" / "runner.sh").read_text(encoding="utf-8")
        mounts = re.findall(r'--dir="([^"]+)"', body)
        self.assertIn("ccache:$CACHE_ROOT/ccache", mounts)
        self.assertIn("configure-checks:$CACHE_ROOT/configure-checks", mounts)
        writable = [m for m in mounts if not m.endswith(":ro") and m not in ("$CHROME_MOUNT_ARG", "$CFT_MOUNT_ARG")]
        self.assertEqual(
            [m for m in writable if not m.split(":", 1)[1].startswith("$CACHE_ROOT/")], [],
            "a writable VM mount outside $CACHE_ROOT escapes a lane-owned cache_root")
        chrome = (ROOT / "providers" / "tart-macos" / "chrome-mount.lib.sh").read_text(encoding="utf-8")
        self.assertIn('CHROME_MOUNT_ARG="google-chrome:$CHROME_APP_DIR:ro"', chrome)

    @unittest.skip("m5 release lane is intentionally disabled")
    def test_shipped_release_lane_cannot_take_a_cache_root_in_group_1(self) -> None:
        body = HOST_CONFIGS["m5"].read_text()
        home = tomllib.loads(body)["host"]["home"]
        anchor = 'id = "pulp-release"\n'
        self.assertIn(anchor, body)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "m5.toml"
            path.write_text(body.replace(
                anchor, anchor + f'cache_root = "{home}/.cache/pulp-ci-trusted"\n', 1))
            result = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                text=True, capture_output=True, check=False,
            )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("repository-wide group 1", result.stderr)

    def test_chrome_mount_is_forge_only_and_path_normalized(self) -> None:
        base = CONFIG.read_text()
        fixtures = {
            "relative": base.replace(
                'chrome_app_dir = "/Applications/Google Chrome.app"',
                'chrome_app_dir = "Google Chrome.app"',
                1,
            ),
            "wrong-app": base.replace(
                'chrome_app_dir = "/Applications/Google Chrome.app"',
                'chrome_app_dir = "/Applications/Chromium.app"',
                1,
            ),
            "non-forge": base.replace(
                'golden = "pulp-build-runner:latest"',
                'golden = "pulp-build-runner:latest"\nchrome_app_dir = "/Applications/Google Chrome.app"',
                1,
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, body in fixtures.items():
                with self.subTest(name=name):
                    self.assertNotEqual(body, base)
                    path = Path(td) / f"{name}.toml"
                    path.write_text(body)
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("chrome_app_dir", result.stderr)

    def test_chrome_for_testing_is_vellum_only_and_fully_specified(self) -> None:
        base = CONFIG.read_text()
        sha = "a" * 64
        block = (
            'chrome_for_testing_dir = "/opt/cft/151.0.7922.47"\n'
            'chrome_for_testing_version = "151.0.7922.47"\n'
            f'chrome_for_testing_sha256 = "{sha}"\n'
        )
        anchor = 'id = "vellum-gate"\nrepo = "Generous-Corp/vellum"\n'
        if anchor not in base:
            self.skipTest("config has no vellum-gate lane")
        ok = base.replace(anchor, anchor + block, 1)
        fixtures = {
            "non-vellum": base.replace(
                'golden = "pulp-build-runner:latest"',
                'golden = "pulp-build-runner:latest"\n' + block, 1),
            "missing-digest": ok.replace(f'chrome_for_testing_sha256 = "{sha}"\n', ""),
            "short-digest": ok.replace(sha, "abc"),
            "relative-dir": ok.replace("/opt/cft/151", "opt/cft/151"),
            "bad-version": ok.replace('= "151.0.7922.47"\nchrome_for_testing_sha', '= "latest"\nchrome_for_testing_sha'),
        }
        with tempfile.TemporaryDirectory() as td:
            good = Path(td) / "ok.toml"
            good.write_text(ok)
            result = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "validate", str(good)],
                text=True, capture_output=True, check=False)
            self.assertNotIn("chrome_for_testing", result.stderr, result.stderr)
            for name, body in fixtures.items():
                with self.subTest(name=name):
                    self.assertNotEqual(body, base)
                    path = Path(td) / f"{name}.toml"
                    path.write_text(body)
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
                        text=True, capture_output=True, check=False)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("chrome_for_testing", result.stderr)

    def test_stacked_images_cannot_activate_before_graduation(self) -> None:
        body = CONFIG.read_text().replace("enabled = false", "enabled = true", 1)
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "premature-stacked.toml"
            bad.write_text(body)
            result = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("before provider support and benchmark graduation", result.stderr)

    def test_stacked_image_secret_paths_reject_noncanonical_traversal(self) -> None:
        token = "/Users/danielraffel/.config/pulp/secrets/ghcr-stackbench-token"
        fixtures = {
            "terminal-parent": token.replace("ghcr-stackbench-token", ".."),
            "terminal-current": token.replace("ghcr-stackbench-token", "."),
            "nested-parent": token.replace("ghcr-stackbench-token", "nested/../token"),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, path in fixtures.items():
                with self.subTest(name=name):
                    bad = Path(td) / f"stacked-secret-{name}.toml"
                    bad.write_text(CONFIG.read_text().replace(token, path, 1))
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout)
                    self.assertIn("absolute host-local Pulp secret path", result.stderr)

    def test_stacked_image_secret_paths_must_be_distinct(self) -> None:
        username = "/Users/danielraffel/.config/pulp/secrets/ghcr-stackbench-username"
        token = "/Users/danielraffel/.config/pulp/secrets/ghcr-stackbench-token"
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "stacked-secret-identical.toml"
            bad.write_text(CONFIG.read_text().replace(token, username, 1))
            result = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertIn("username and token paths must be distinct", result.stderr)

    def test_scalar_workflow_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.toml"
            bad.write_text('''schema=1
[host]
id="m1"
home="/h"
tart_home="/v"
cache_root="/c"
log_root="/l"
[[lane]]
id="forge"
repo="Generous-Corp/forge"
runner_group_id=11
golden="g"
labels=["self-hosted","macOS","ARM64"]
workflows="Build"
''')
            result = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("string array", result.stderr)

    def test_protected_runner_group_id_is_required_and_non_default(self) -> None:
        base = '''schema=1
[host]
id="m1"
home="/h"
tart_home="/v"
cache_root="/c"
log_root="/l"
[[lane]]
id="forge"
repo="Generous-Corp/forge"
runner_group_id=GROUP
golden="g"
labels=["self-hosted","macOS","ARM64"]
workflows=["Build"]
'''
        fixtures = {
            "missing": base.replace("runner_group_id=GROUP\n", ""),
            "default": base.replace("GROUP", "1"),
            "zero": base.replace("GROUP", "0"),
            "negative": base.replace("GROUP", "-1"),
            "boolean": base.replace("GROUP", "true"),
            "string": base.replace("GROUP", '"11"'),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, body in fixtures.items():
                with self.subTest(name=name):
                    bad = Path(td) / f"runner-group-{name}.toml"
                    bad.write_text(body)
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout)
                    self.assertIn("runner_group_id", result.stderr)

    def test_repository_scoped_lane_requires_explicit_scope(self) -> None:
        base = '''schema=1
[host]
id="m5"
home="/h"
tart_home="/v"
cache_root="/c"
log_root="/l"
[[lane]]
id="product"
repo="owner/product"
runner_group_id=1
registration_scope="repository"
golden="g"
labels=["self-hosted","macOS","ARM64"]
workflows=["Product acceptance"]
'''
        fixtures = {
            "missing-scope": base.replace('registration_scope="repository"\n', ""),
            "wrong-scope": base.replace('registration_scope="repository"', 'registration_scope="organization"'),
            "scope-on-org-group": base.replace("runner_group_id=1", "runner_group_id=11"),
        }
        with tempfile.TemporaryDirectory() as td:
            good = Path(td) / "repository-scope.toml"
            good.write_text(base)
            result = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "validate", str(good)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            for name, body in fixtures.items():
                with self.subTest(name=name):
                    bad = Path(td) / f"{name}.toml"
                    bad.write_text(body)
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout)
                    self.assertTrue(
                        "runner_group_id" in result.stderr
                        or "registration_scope" in result.stderr,
                        result.stderr,
                    )

    @unittest.skip("m5 now declares the PR-head class explicitly")
    def test_pulp_pr_head_contract_cannot_omit_class_or_repository_scope(self) -> None:
        # m5 serves both gate classes; m1 (CONFIG) serves PR-head only.
        base = re.sub(r"^claim_rank = \d+\n", "", HOST_CONFIGS["m5"].read_text(), flags=re.M)
        fixtures = {
            "missing-pr-head": base.replace(
                '\n[[lane.tier]]\nlabel = "pulp-build-pr-head"\nworkflow = "Build and Test"\nrunner_group_id = 1\n',
                "",
                1,
            ),
            "org-scoped-pr-head": base.replace(
                'label = "pulp-build-pr-head"\nworkflow = "Build and Test"\nrunner_group_id = 1',
                'label = "pulp-build-pr-head"\nworkflow = "Build and Test"\nrunner_group_id = 3',
                1,
            ),
            "org-scoped-merge-group": base.replace(
                'label = "pulp-build-merge-group"\nworkflow = "Build and Test"\nrunner_group_id = 1',
                'label = "pulp-build-merge-group"\nworkflow = "Build and Test"\nrunner_group_id = 3',
                1,
            ),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, body in fixtures.items():
                with self.subTest(name=name):
                    bad = Path(td) / f"{name}.toml"
                    bad.write_text(body)
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout)
                    self.assertIn("event-class-v2", result.stderr)

    def test_event_class_v2_rejects_explicit_lease_priority(self) -> None:
        base = CONFIG.read_text()
        body = base.replace(
            'golden = "pulp-build-runner:latest"',
            'golden = "pulp-build-runner:latest"\npriority = "gate"',
            1,
        )
        self.assertNotEqual(body, base)
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "v2-explicit-priority.toml"
            bad.write_text(body)
            result = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                text=True,
                capture_output=True,
                check=False,
            )
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("event-class-v2 must derive lease priority", result.stderr)

    def test_unconfigured_non_v2_priority_delegates_to_provider_labels(self) -> None:
        base = CONFIG.read_text()
        body = base.replace(
            'chrome_app_dir = "/Applications/Google Chrome.app"\npriority = "gate"',
            'chrome_app_dir = "/Applications/Google Chrome.app"',
            1,
        )
        self.assertNotEqual(body, base)
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "non-v2-derived-priority.toml"
            config.write_text(body)
            rendered = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "render", str(config),
                 "--output", td],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(rendered.returncode, 0, rendered.stderr)
            forge = next(
                plistlib.loads(path.read_bytes())
                for path in Path(td).glob("*.plist")
                if "forge-gate" in path.name
            )
        self.assertNotIn(
            "TARTCI_VM_LEASE_PRIORITY", forge["EnvironmentVariables"]
        )

    def test_vm_cores_must_be_a_positive_integer(self) -> None:
        base = CONFIG.read_text()
        fixtures = {
            "zero": "0",
            "negative": "-1",
            "boolean": "true",
            "string": '"12"',
        }
        with tempfile.TemporaryDirectory() as td:
            for name, value in fixtures.items():
                with self.subTest(name=name):
                    body = base.replace(
                        'golden = "pulp-build-runner:latest"',
                        f'golden = "pulp-build-runner:latest"\nvm_cores = {value}',
                        1,
                    )
                    self.assertNotEqual(body, base)
                    bad = Path(td) / f"vm-cores-{name}.toml"
                    bad.write_text(body)
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout)
                    self.assertIn("vm_cores must be a positive integer", result.stderr)

    def test_vm_cores_from_names_one_rule_and_excludes_vm_cores(self) -> None:
        base = CONFIG.read_text()
        fixtures = {
            "unknown-rule": ('vm_cores_from = "pool"', 'vm_cores_from must be "gate-reserve"'),
            "not-a-string": ("vm_cores_from = 4", 'vm_cores_from must be "gate-reserve"'),
            "both": ('vm_cores_from = "gate-reserve"\nvm_cores = 4',
                     "set vm_cores or vm_cores_from, not both"),
        }
        with tempfile.TemporaryDirectory() as td:
            for name, (lines, message) in fixtures.items():
                with self.subTest(name=name):
                    body = base.replace(
                        'golden = "pulp-build-runner:latest"',
                        f'golden = "pulp-build-runner:latest"\n{lines}',
                        1,
                    )
                    self.assertNotEqual(body, base)
                    bad = Path(td) / f"vm-cores-from-{name}.toml"
                    bad.write_text(body)
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout)
                    self.assertIn(message, result.stderr)

    def test_scalar_types_fail_closed_without_traceback(self) -> None:
        fixtures = [
            'schema=1\nhost="m1"\n',
            '''schema=1
[host]
id="m1"
home="/h"
tart_home="/v"
cache_root="/c"
log_root="/l"
[[lane]]
id="x"
repo="Generous-Corp/pulp"
runner_group_id=3
golden=true
labels=["self-hosted","macOS","ARM64"]
workflows=["Build"]
''',
            '''schema=1
[host]
id="m1"
home="/h"
tart_home="/v"
cache_root="/c"
log_root="/l"
[[lane]]
id="x"
repo="Generous-Corp/pulp"
runner_group_id=3
golden="g"
min_queued_age_seconds=true
labels=["self-hosted","macOS","ARM64"]
workflows=["Build"]
''',
        ]
        with tempfile.TemporaryDirectory() as td:
            for index, body in enumerate(fixtures):
                bad = Path(td) / f"bad-{index}.toml"
                bad.write_text(body)
                result = subprocess.run(
                    [str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                    text=True, capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("Traceback", result.stderr)

    def test_unknown_keys_and_routing_delimiters_are_rejected(self) -> None:
        base = '''schema=1
[host]
id="m1"
home="/h"
tart_home="/v"
cache_root="/c"
log_root="/l"
[[lane]]
id="x"
repo="Generous-Corp/pulp"
runner_group_id=3
golden="g"
labels=["self-hosted","macOS","ARM64"]
workflows=["Build"]
'''
        fixtures = [
            base + 'min_queue_age_seconds=600\n',
            base.replace('id="x"', 'id=1'),
            base.replace('workflows=["Build"]', 'workflows=["Build\\nOther"]'),
            base.replace('"ARM64"', '"ARM64,extra"'),
            base.replace('workflows=["Build"]', 'priority=[]\nworkflows=["Build"]'),
        ]
        with tempfile.TemporaryDirectory() as td:
            for index, body in enumerate(fixtures):
                bad = Path(td) / f"routing-{index}.toml"
                bad.write_text(body)
                result = subprocess.run(
                    [str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                    text=True, capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, 2, body)

    def test_replacement_cannot_name_a_rendered_fleet_agent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "self-replacing.toml"
            bad.write_text('''schema=1
name="self-replacing"
[host]
id="m1"
home="/h"
tart_home="/v"
cache_root="/c"
log_root="/l"
[[lane]]
id="forge"
repo="Generous-Corp/forge"
runner_group_id=11
golden="g"
labels=["self-hosted","macOS","ARM64"]
workflows=["Build"]
replaces_launchd_labels=["com.danielraffel.tartci.tart-runner-macos-fleet.m1.forge"]
''')
            result = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "validate", str(bad)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("may not name rendered", result.stderr)

    def test_only_the_exact_legacy_pulp_base_label_is_allowed_without_a_suffix(self) -> None:
        base = '''schema=1
name="replacement-check"
[host]
id="m1"
home="/h"
tart_home="/v"
cache_root="/c"
log_root="/l"
[[lane]]
id="forge"
repo="Generous-Corp/forge"
runner_group_id=11
golden="g"
labels=["self-hosted","macOS","ARM64"]
workflows=["Build"]
replaces_launchd_labels=["REPLACEMENT"]
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allowed = root / "allowed.toml"
            allowed.write_text(base.replace("REPLACEMENT", "com.danielraffel.pulp.tart-runner"))
            accepted = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "validate", str(allowed)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            rejected = root / "rejected.toml"
            rejected.write_text(base.replace("REPLACEMENT", "com.danielraffel.forge.tart-runner"))
            denied = subprocess.run(
                [str(ROOT / "tartci"), "fleet-macos", "validate", str(rejected)],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(denied.returncode, 2)
            self.assertIn("replaces_launchd_labels", denied.stderr)

    def test_supplied_replacement_labels_must_be_an_array_even_when_falsy(self) -> None:
        base = '''schema=1
name="replacement-type-check"
[host]
id="m1"
home="/h"
tart_home="/v"
cache_root="/c"
log_root="/l"
[[lane]]
id="forge"
repo="Generous-Corp/forge"
runner_group_id=11
golden="g"
labels=["self-hosted","macOS","ARM64"]
workflows=["Build"]
replaces_launchd_labels=REPLACEMENT
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name, replacement in (("empty-string", '""'), ("empty-table", "{}")):
                with self.subTest(name=name):
                    profile = root / f"{name}.toml"
                    profile.write_text(base.replace("REPLACEMENT", replacement))
                    result = subprocess.run(
                        [str(ROOT / "tartci"), "fleet-macos", "validate", str(profile)],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("replaces_launchd_labels", result.stderr)


    # The m5 pulp-gate lane with the Pulp release classes declared after the two
    # gate tiers and slot 2 preferring the release classes. This is the enable
    # change, applied to the shipped m5 profile in memory only.
    RELEASE_TIERS = (
        '\n[[lane.tier]]\nlabel = "pulp-release-tagged"\nworkflow = "Release CLI"\nrunner_group_id = 1\n'
        '\n[[lane.tier]]\nlabel = "pulp-release-tagged"\nworkflow = "Sign and Release"\nrunner_group_id = 1\n'
        '\n[[lane.tier]]\nlabel = "pulp-release-pr-gate"\nworkflow = "Release-path PR gate"\nrunner_group_id = 1\n'
    )
    RELEASE_FIRST = (
        'assignment_slot_tier_order = { 2 = ["pulp-release-tagged", '
        '"pulp-release-pr-gate", "pulp-build-merge-group", "pulp-build-pr-head"] }'
    )
    M5_PR_HEAD_TIER = (
        '\n[[lane.tier]]\nlabel = "pulp-build-pr-head"\nworkflow = "Build and Test"\nrunner_group_id = 1\n'
    )

    def _m5_release_enabled(self, tiers: str | None = None, order: str | None = None) -> str:
        base = re.sub(r"^claim_rank = \d+\n", "", HOST_CONFIGS["m5"].read_text(), flags=re.M)
        # The shipped m5 profile declares the classes; start from its gate-only
        # form so each fixture states its own release declaration.
        # The legacy pulp-release lane repeats the same tier rows; pulp-gate's
        # copy is the first one, ahead of that lane.
        self.assertEqual(base.count(self.RELEASE_TIERS), 2)
        self.assertLess(base.index(self.RELEASE_TIERS), base.index('id = "pulp-release"'))
        # Drop the slot order with its comment block, which ends on that line.
        order_block = re.compile(
            r"(?m)^# Release-first slot.*\n(?:#.*\n)*" + re.escape(self.RELEASE_FIRST) + r"\n")
        self.assertEqual(len(order_block.findall(base)), 1)
        base = order_block.sub("", base.replace(self.RELEASE_TIERS, "", 1), count=1)
        # The first pr-head tier in m5 is the pulp-gate lane's; the release
        # tiers ride directly after it, ahead of the legacy pulp-release lane.
        self.assertEqual(base.index(self.M5_PR_HEAD_TIER),
                         base.find(self.M5_PR_HEAD_TIER))
        body = base.replace(
            self.M5_PR_HEAD_TIER,
            self.M5_PR_HEAD_TIER + (self.RELEASE_TIERS if tiers is None else tiers),
            1,
        )
        anchor = 'process_type = "Standard"\n\n[[lane.tier]]\nlabel = "pulp-build-merge-group"'
        self.assertEqual(body.count(anchor), 1)
        return body.replace(
            anchor,
            anchor.replace(
                'process_type = "Standard"\n',
                'process_type = "Standard"\n'
                + (self.RELEASE_FIRST if order is None else order) + "\n",
                1,
            ),
            1,
        )

    def _validate_text(self, td: str, name: str, body: str) -> subprocess.CompletedProcess[str]:
        path = Path(td) / f"{name}.toml"
        path.write_text(body)
        return subprocess.run(
            [str(ROOT / "tartci"), "fleet-macos", "validate", str(path)],
            text=True, capture_output=True, check=False,
        )

    @unittest.skip("m5 release classes are intentionally disabled")
    def test_release_classes_are_declared_on_every_host_pulp_gate(self) -> None:
        """Every host's pulp-gate slots render the four classes, each host has
        exactly one release-first slot, and its other slot orders both gate
        classes ahead of both release classes. No other lane but m5's legacy
        pulp-release controller scans for or registers a release class."""
        release = {"pulp-release-tagged", "pulp-release-pr-gate"}
        seen = 0
        for host_id, config in HOST_CONFIGS.items():
            gate = set(gate_classes(host_id))
            four = ",".join([*gate_classes(host_id), "pulp-release-tagged",
                             "pulp-release-pr-gate"])
            orders = {}
            for name, body in fleet.rendered_plists(fleet.load(config)).items():
                env = plistlib.loads(body)["EnvironmentVariables"]
                with self.subTest(plist=name):
                    if f".{host_id}.pulp-gate." in name:
                        seen += 1
                        self.assertEqual(env["TARTCI_RUNNER_ASSIGNMENT_MODE"], "event-class-v2")
                        self.assertEqual(env["TARTCI_ASSIGNMENT_V2_CLASS_LABELS"], four)
                        orders[env["TARTCI_RUNNER_SLOT"]] = env.get(
                            "TARTCI_ASSIGNMENT_V2_TIER_ORDER", four).split(",")
                    elif f".{host_id}.pulp-release." in name:
                        self.assertEqual(host_id, "m5")
                    else:
                        self.assertNotIn("pulp-release",
                                         env.get("TARTCI_RUNNER_WORKFLOW_TIERS", ""))
                        self.assertNotIn("pulp-release",
                                         env.get("TARTCI_ASSIGNMENT_V2_CLASS_LABELS", ""))
            with self.subTest(host=host_id):
                self.assertEqual(sorted(orders), ["1", "2"])
                release_first = [slot for slot, order in orders.items()
                                 if set(order[:2]) == release]
                self.assertEqual(len(release_first), 1)
                for slot, order in orders.items():
                    if slot in release_first:
                        continue
                    if host_id == "m5studio":
                        # Release-first canary: every slot consults
                        # pulp-release-tagged first, then the gate classes.
                        self.assertEqual(order[0], "pulp-release-tagged")
                        self.assertEqual(set(order[1:1 + len(gate)]), gate)
                        self.assertEqual(order[1 + len(gate):], ["pulp-release-pr-gate"])
                    else:
                        self.assertEqual(set(order[:len(gate)]), gate)
                        self.assertEqual(set(order[len(gate):]), release)
        self.assertEqual(seen, 2 * len(HOST_CONFIGS))
        # Publication is an operational flag.  Use published copies of the
        # profile fixtures so this declaration test always covers every host,
        # including one temporarily withdrawn from production.
        with tempfile.TemporaryDirectory() as td:
            publication_paths = []
            for config in HOST_CONFIGS.values():
                body = config.read_text().replace(
                    "published = false", "published = true", 1)
                path = Path(td) / config.name
                path.write_text(body)
                publication_paths.append(path)
            published_profiles = {
                fleet.load(path)["name"] for path in publication_paths
            }
            release_rows = {
                (row["profile"], row["lane"], row["class_label"])
                for row in fleet.advertised_labels_snapshot(
                    publication_paths, None)["registrations"]
                if (row["class_label"] or "").startswith("pulp-release-")
            }
        self.assertEqual(release_rows, {
            (f"{host}-macos-fleet", "pulp-gate", cls)
            for host in (profile.removesuffix("-macos-fleet")
                         for profile in published_profiles)
            for cls in ("pulp-release-tagged", "pulp-release-pr-gate")
        } | {
            ("m5-macos-fleet", "pulp-release", cls)
            for cls in ("pulp-release-tagged", "pulp-release-pr-gate")
        })

    @unittest.skip("m5 release classes are intentionally disabled")
    def test_v2_lane_accepts_declared_release_classes(self) -> None:
        body = self._m5_release_enabled()
        with tempfile.TemporaryDirectory() as td:
            result = self._validate_text(td, "enabled", body)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            path = Path(td) / "enabled.toml"
            rendered = fleet.rendered_plists(fleet.load(path))
            slot1 = plistlib.loads(
                rendered["com.danielraffel.tartci.tart-runner-macos-fleet.m5.pulp-gate.plist"]
            )["EnvironmentVariables"]
            slot2 = plistlib.loads(
                rendered["com.danielraffel.tartci.tart-runner-macos-fleet.m5.pulp-gate.slot2.plist"]
            )["EnvironmentVariables"]
            classes = ("pulp-build-merge-group,pulp-build-pr-head,"
                       "pulp-release-tagged,pulp-release-pr-gate")
            for env in (slot1, slot2):
                self.assertEqual(env["TARTCI_ASSIGNMENT_V2_CLASS_LABELS"], classes)
                self.assertEqual(env["TARTCI_RUNNER_WORKFLOW_TIER_GROUPS"].splitlines(), [
                    "pulp-build-merge-group|1", "pulp-build-pr-head|1",
                    "pulp-release-tagged|1", "pulp-release-pr-gate|1",
                ])
            self.assertNotIn("TARTCI_ASSIGNMENT_V2_TIER_ORDER", slot1)
            self.assertEqual(
                slot2["TARTCI_ASSIGNMENT_V2_TIER_ORDER"],
                "pulp-release-tagged,pulp-release-pr-gate,"
                "pulp-build-merge-group,pulp-build-pr-head",
            )
            regs = [
                row for row in fleet.advertised_labels_snapshot([path], None)["registrations"]
                if row["lane"] == "pulp-gate"
            ]
            self.assertEqual(
                [(row["class_label"], row["workflows"]) for row in regs],
                [
                    ("pulp-build-merge-group", ["Build and Test"]),
                    ("pulp-build-pr-head", ["Build and Test"]),
                    ("pulp-release-tagged", ["Release CLI", "Sign and Release"]),
                    ("pulp-release-pr-gate", ["Release-path PR gate"]),
                ],
            )
            for row in regs:
                # One class per registration: a release runner cannot take a
                # gate job and a gate runner cannot take a release job.
                self.assertEqual(
                    row["labels"],
                    ["self-hosted", "macOS", "ARM64", "pulp-build", "pulp-build-vm",
                     row["class_label"]],
                )
            # Either extra class alone is also a valid declaration.
            only_pr_gate = self._m5_release_enabled(
                tiers='\n[[lane.tier]]\nlabel = "pulp-release-pr-gate"\n'
                      'workflow = "Release-path PR gate"\nrunner_group_id = 1\n',
                order="",
            )
            result = self._validate_text(td, "only-pr-gate", only_pr_gate)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skip("m5 release classes are intentionally disabled")
    def test_v2_lane_rejects_malformed_release_classes(self) -> None:
        tagged_cli = ('\n[[lane.tier]]\nlabel = "pulp-release-tagged"\n'
                      'workflow = "Release CLI"\nrunner_group_id = 1\n')
        tagged_sign = ('\n[[lane.tier]]\nlabel = "pulp-release-tagged"\n'
                       'workflow = "Sign and Release"\nrunner_group_id = 1\n')
        pr_gate = ('\n[[lane.tier]]\nlabel = "pulp-release-pr-gate"\n'
                   'workflow = "Release-path PR gate"\nrunner_group_id = 1\n')
        fixtures = {
            "unknown-class": self._m5_release_enabled(
                tiers=self.RELEASE_TIERS + '\n[[lane.tier]]\nlabel = "pulp-release-nightly"\n'
                      'workflow = "Nightly"\nrunner_group_id = 1\n',
                order=""),
            "duplicate-class": self._m5_release_enabled(
                tiers=self.RELEASE_TIERS + pr_gate, order=""),
            "non-contiguous-class": self._m5_release_enabled(
                tiers=tagged_cli + pr_gate + tagged_sign, order=""),
            "partial-workflows": self._m5_release_enabled(tiers=tagged_cli, order=""),
            "wrong-workflow": self._m5_release_enabled(
                tiers=pr_gate.replace("Release-path PR gate", "Build and Test"), order=""),
            "gate-class-repeated": self._m5_release_enabled(
                tiers=self.M5_PR_HEAD_TIER, order=""),
            "org-scoped-release": self._m5_release_enabled(
                tiers=self.RELEASE_TIERS.replace(
                    'workflow = "Release-path PR gate"\nrunner_group_id = 1',
                    'workflow = "Release-path PR gate"\nrunner_group_id = 3'),
                order=""),
            "order-omits-release-class": self._m5_release_enabled(
                order='assignment_slot_tier_order = { 2 = ["pulp-release-tagged", '
                      '"pulp-build-merge-group", "pulp-build-pr-head"] }'),
        }
        # Each fixture must fail for its own reason, not an incidental one.
        reasons = {
            "unknown-class": "unknown event-class-v2 class pulp-release-nightly",
            "duplicate-class": "pulp-release-pr-gate must declare exactly",
            "non-contiguous-class": "must be contiguous and unique",
            "partial-workflows": "pulp-release-tagged must declare exactly",
            "wrong-workflow": "pulp-release-pr-gate must declare exactly",
            "gate-class-repeated": "merge-group then PR-head",
            "org-scoped-release": "repository-scoped registration for every event class",
            "order-omits-release-class": "must name every tier class exactly once",
        }
        self.assertEqual(set(reasons), set(fixtures))
        with tempfile.TemporaryDirectory() as td:
            for name, body in fixtures.items():
                with self.subTest(name=name):
                    result = self._validate_text(td, name, body)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn(reasons[name], result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
            # Release rows ahead of the gate tiers break the gate-first contract.
            base = re.sub(r"^claim_rank = \d+\n", "", HOST_CONFIGS["m5"].read_text(), flags=re.M)
            first_gate = ('\n[[lane.tier]]\nlabel = "pulp-build-merge-group"\n'
                          'workflow = "Build and Test"\nrunner_group_id = 1\n')
            self.assertEqual(base.count(first_gate), 1)
            leading = base.replace(first_gate, pr_gate + first_gate, 1)
            result = self._validate_text(td, "release-before-gate", leading)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("merge-group then PR-head", result.stderr)
            # Control: the enabled form itself validates on the same base.
            result = self._validate_text(td, "control", self._m5_release_enabled())
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


    def test_m3_serves_native_tone3000_gate(self) -> None:
        data = fleet.load(HOST_CONFIGS["studio"])
        lane = next(row for row in data["lane"] if row["id"] == "tone3000-native-gate")
        self.assertEqual(lane["repo"], "Generous-Corp/tone3000-on-pulp-native")
        self.assertEqual(lane["registration_scope"], "repository")
        self.assertEqual(lane["vm_cores"], 7)
        self.assertEqual(lane["workflows"], ["TONE3000 Native macOS Acceptance"])
        self.assertIn("tone3000-native-gate", lane["labels"])

    def test_m5_serves_gate_classes_and_no_release_lane(self) -> None:
        data = fleet.load(HOST_CONFIGS["m5"])
        lanes = {lane["id"]: lane for lane in data["lane"]}
        self.assertNotIn("pulp-release", lanes)
        self.assertNotIn("v2_gate_classes", lanes["pulp-gate"])
        self.assertEqual([tier["label"] for tier in lanes["pulp-gate"]["tier"]],
                         ["pulp-build-merge-group", "pulp-build-pr-head"])
        self.assertEqual(
            [tier["label"] for tier in lanes["vellum-gate"]["tier"]],
            ["vellum-build-macos-release", "vellum-sterile-consumer",
             "vellum-build-macos-merge-group", "vellum-build-macos"],
        )
        self.assertEqual(lanes["spectr-gate"]["workflows"], ["Spectr M5 Product Acceptance", "Spectr Release"])
        self.assertEqual(lanes["forge-gate"]["workflows"], ["build", "protected macOS build"])
        for name, body in fleet.rendered_plists(data).items():
            env = plistlib.loads(body)["EnvironmentVariables"]
            if ".pulp-gate." in name:
                self.assertEqual(env["TARTCI_ASSIGNMENT_V2_CLASS_LABELS"],
                                 "pulp-build-merge-group,pulp-build-pr-head")
                self.assertIn("pulp-build-merge-group|Build and Test", env["TARTCI_RUNNER_WORKFLOW_TIERS"])
                self.assertNotIn("pulp-release", env["TARTCI_RUNNER_WORKFLOW_TIERS"])
            if ".vellum-gate." in name:
                self.assertIn("vellum-build-macos-merge-group|Locked macOS GPU proof",
                              env["TARTCI_RUNNER_WORKFLOW_TIERS"])

class ServingBlockedTests(unittest.TestCase):
    """A fresh heartbeat proves a supervisor is alive, never that it serves.

    A lane that keeps taking queued work and failing before assignment
    heartbeats on a normal cadence forever, so the age-only test cannot see it.
    These pin the separation in every direction: a short block is ordinary
    contention, a lane with no demand at all is the designed resting state of
    an ephemeral fleet, and only a long run of work entries that served nothing
    is a fault.
    """

    def setUp(self) -> None:
        _ignore_host_disk(self)

    def _readiness(self, extra_state: dict, disk_receipt: dict | None = None,
                   **kwargs) -> dict:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            receipts = root / "disk-admission"
            receipts.mkdir()
            if disk_receipt is not None:
                (receipts / "one-runner.disk-admission.json").write_text(
                    json.dumps(disk_receipt))
            agents = root / "agents"
            agents.mkdir()
            receipt = {"plists": {"one.plist": "a"}, "retired_launchd_labels": []}
            start = "Mon Sep  1 00:00:00 2026"
            state_dir = root / "one-state"
            state_dir.mkdir()
            state = {
                "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
                "supervisor_pid": "101",
                "supervisor_pid_started_at": start,
                "runner": "one-runner",
            }
            state.update(extra_state)
            (state_dir / "one.state.json").write_text(json.dumps(state))
            (agents / "one.plist").write_bytes(plistlib.dumps({
                "EnvironmentVariables": {
                    "HOME": str(root), "TARTCI_STATE_DIR": str(state_dir),
                    "TARTCI_DISK_DENIAL_RECEIPT_DIR": str(receipts),
                },
            }))
            running = subprocess.CompletedProcess(
                [], 0, "state = running\npid = 101\n", ""
            )
            domain = subprocess.CompletedProcess([], 0, "", "")
            process_table = subprocess.CompletedProcess(
                [], 0,
                f"101 1 {start} bash {root}/.local/share/tartci-generations/"
                "current/providers/tart-macos/runner.sh --loop\n",
                "",
            )
            args = (Path("receipt"), Path("config"), agents, Path("support"))
            with mock.patch.object(fleet, "verify_receipt", return_value=receipt), \
                 mock.patch.object(
                     fleet.subprocess, "run",
                     side_effect=[running, process_table, domain],
                 ), \
                 mock.patch.object(fleet, "verify_loaded_snapshot", return_value={}):
                return fleet.fleet_readiness(
                    *args, participating=True, pool_state="on", **kwargs
                )

    @staticmethod
    def _ago(seconds: int) -> str:
        moment = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=seconds)
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _blocked(self, value: dict) -> bool:
        return value["serving"]["blocked"]

    # -- the fault itself ----------------------------------------------------

    def test_a_long_serve_less_streak_reports_the_lane_blocked(self) -> None:
        """The measured outage: three hours of taking work and serving none."""
        value = self._readiness({
            "serving_blocked_since": self._ago(10800),
            "serving_blocked_streak": 143,
            "serving_blocked_last_phase": "admission-error",
        })
        self.assertTrue(self._blocked(value))
        lanes = value["serving"]["blocked_lanes"]
        self.assertEqual([lane["label"] for lane in lanes], ["one"])
        self.assertEqual(lanes[0]["streak"], 143)
        self.assertEqual(lanes[0]["last_phase"], "admission-error")
        self.assertGreaterEqual(lanes[0]["blocked_seconds"], 10800)

    # -- a full disk is blocked at once, not after the transience window ------

    def _disk_denied(self, seconds_ago: int, status: str = "denied") -> dict:
        return {"status": status, "reason": "disk_capacity_insufficient",
                "observed_at": self._ago(seconds_ago)}

    def test_a_disk_denial_inside_the_streak_is_blocked_immediately(self) -> None:
        """m3, 2026-09-27: the Workshop volume filled and every lease was
        refused for disk, yet the host read "serving: ok" because the streak
        was younger than the 90-minute transience gate."""
        value = self._readiness({
            "serving_blocked_since": self._ago(1200),
            "serving_blocked_streak": 3,
            "serving_blocked_last_phase": "vm-lease-denied",
        }, disk_receipt=self._disk_denied(30))
        self.assertTrue(self._blocked(value))
        lane = value["serving"]["blocked_lanes"][0]
        self.assertEqual((lane["cause"], lane["reason"]),
                         ("disk", "disk_capacity_insufficient"))
        self.assertEqual(value["verified_running_supervisors"], 1)

    def test_a_lane_held_back_by_a_disk_refused_dhcp_probe_is_disk_blocked(self) -> None:
        """m1, 2026-11-08: the idle slot never attempted a lease of its own (the
        DHCP verification held it back), so it has no disk receipt; its
        supervisor names the cause, and readiness must say disk, not DHCP."""
        value = self._readiness({
            "serving_blocked_since": self._ago(60),
            "serving_blocked_streak": 1,
            "serving_blocked_last_phase": "vm-lease-denied",
            "serving_blocked_cause": "disk",
        })
        self.assertTrue(self._blocked(value))
        lane = value["serving"]["blocked_lanes"][0]
        self.assertEqual((lane["cause"], lane["reason"]),
                         ("disk", "disk_capacity_insufficient"))

    def test_a_resolved_disk_receipt_does_not_block(self) -> None:
        value = self._readiness({
            "serving_blocked_since": self._ago(1200),
            "serving_blocked_streak": 3,
        }, disk_receipt=self._disk_denied(30, status="resolved"))
        self.assertFalse(self._blocked(value))

    def test_a_disk_denial_from_before_the_streak_does_not_block(self) -> None:
        value = self._readiness({
            "serving_blocked_since": self._ago(600),
            "serving_blocked_streak": 2,
        }, disk_receipt=self._disk_denied(3600))
        self.assertFalse(self._blocked(value))

    def test_a_disk_denial_with_no_open_streak_does_not_block(self) -> None:
        """A lane that has since served or gone idle cleared its streak."""
        value = self._readiness({
            "serving_blocked_since": "", "serving_blocked_streak": 0,
        }, disk_receipt=self._disk_denied(30))
        self.assertFalse(self._blocked(value))

    def test_a_long_unserved_streak_is_labelled_unserved(self) -> None:
        value = self._readiness({
            "serving_blocked_since": self._ago(10800),
            "serving_blocked_streak": 143,
        })
        self.assertEqual(value["serving"]["blocked_lanes"][0]["cause"], "unserved")

    def test_a_blocked_lane_is_not_a_fleet_readiness_problem(self) -> None:
        """The design decision, stated as an assertion.

        The dominant cause of a blocked lane is upstream and hits every lane on
        every host at once, so folding it into `fleet_ready` would let one
        upstream refusal fail the gate that decides whether hosts stay in the
        fleet -- converting a serving outage into a control-plane outage, and
        destroying the warm supervisors that are the recovery path. The
        supervisor really is installed, loaded and running; that claim stays
        true and the contradicting fact gets its own name.
        """
        value = self._readiness({
            "serving_blocked_since": self._ago(10800),
            "serving_blocked_streak": 143,
        })
        self.assertTrue(self._blocked(value))
        self.assertNotIn(
            "serving_blocked", {item["code"] for item in value["problems"]}
        )
        self.assertEqual(value["verified_running_supervisors"], 1)
        self.assertTrue(value["fleet_ready"])

    def test_repeated_admission_failure_names_cause_and_clears_fleet_ready(self) -> None:
        value = self._readiness({
            "serving_blocked_since": self._ago(600),
            "serving_blocked_streak": 6,
            "serving_blocked_last_phase": "admission-precheck-error",
            "serving_blocked_cause": "admission failing",
        })
        lane = value["serving"]["blocked_lanes"][0]
        self.assertFalse(value["fleet_ready"])
        self.assertEqual(lane["cause"], "admission failing")
        self.assertEqual(lane["reason"], "admission failing")

    def test_open_dhcp_breaker_is_immediately_not_serving(self) -> None:
        value = self._readiness({
            "serving_blocked_since": self._ago(10),
            "serving_blocked_streak": 1,
            "serving_blocked_last_phase": "vm-dhcp-breaker-open",
            "serving_blocked_cause": "dhcp_breaker",
        })
        lane = value["serving"]["blocked_lanes"][0]
        self.assertFalse(value["fleet_ready"])
        self.assertEqual(lane["cause"], "dhcp_breaker")
        self.assertEqual(lane["reason"], "DHCP breaker open")

    def test_a_host_set_to_sleep_is_a_host_condition_not_a_readiness_problem(self) -> None:
        # m5 (AC sleep 1) rolled back every self-update once its idle sleep
        # was a readiness problem: verification requires fleet_ready.
        sleeps = {"code": "host_idle_sleep_enabled", "detail": "sleeps after 1 min idle on AC"}
        with mock.patch.object(fleet, "idle_sleep_problem", return_value=sleeps):
            value = self._readiness({})
        self.assertTrue(value["fleet_ready"], value["problems"])
        self.assertEqual(value["host_conditions"], [sleeps])
        self.assertNotIn("host_idle_sleep_enabled", {p["code"] for p in value["problems"]})

    # -- the false positives -------------------------------------------------

    def test_an_idle_lane_with_no_demand_is_not_blocked(self) -> None:
        """The critical false positive.

        Zero VMs at rest is the DESIGNED state of an ephemeral on-demand fleet,
        not a symptom. A lane polling an empty queue clears the streak on every
        pass, so it must read exactly like a lane that just finished a job.
        """
        value = self._readiness({
            "phase": "waiting",
            "vm": "",
            "serving_blocked_since": "",
            "serving_blocked_streak": 0,
        })
        self.assertFalse(self._blocked(value))
        self.assertEqual(value["serving"]["blocked_lanes"], [])
        self.assertEqual(value["verified_running_supervisors"], 1)
        self.assertTrue(value["fleet_ready"])

    def test_ordinary_contention_stays_verified(self) -> None:
        """A lane blocked for a minute is waiting its turn behind a live build,
        and flagging that would manufacture alarms on a healthy fleet."""
        value = self._readiness({
            "serving_blocked_since": self._ago(60),
            "serving_blocked_streak": 1,
        })
        self.assertFalse(self._blocked(value))
        self.assertEqual(value["verified_running_supervisors"], 1)
        self.assertTrue(value["fleet_ready"])

    def test_a_fast_retry_burst_below_the_duration_floor_is_not_blocked(self) -> None:
        """The transience gate. An upstream blip can drive the streak past the
        threshold in minutes; raising a fleet-wide alarm on that would be its
        own outage."""
        value = self._readiness({
            "serving_blocked_since": self._ago(120),
            "serving_blocked_streak": 200,
        })
        self.assertFalse(self._blocked(value))

    def test_a_long_block_below_the_streak_floor_is_not_blocked(self) -> None:
        """The shape gate. Duration alone cannot tell a lane that is failing
        from one that is merely slow, which is why the threshold is a streak
        and not an elapsed time or an error count."""
        value = self._readiness({
            "serving_blocked_since": self._ago(10800),
            "serving_blocked_streak": 2,
        })
        self.assertFalse(self._blocked(value))

    def test_healthy_and_failing_cadences_land_on_opposite_sides(self) -> None:
        """The threshold against the real numbers.

        Healthy: ~1.6 work entries/hour at job-per-mint ~1.00, so the streak is
        reset by nearly every entry and three hours of it reaches ~1. Failing:
        ~35 entries/hour at job-per-mint 0.00, so three hours reaches ~105. The
        threshold of 6 sits between them with an order of magnitude of margin
        on the failing side and 3.75 hours of consecutive total failure needed
        to reach it on the healthy side.
        """
        hours = 3
        healthy_streak = 1
        failing_streak = int(35 * hours)
        self.assertLess(healthy_streak, 6)
        self.assertGreater(failing_streak, 6 * 10)
        healthy = self._readiness({
            "serving_blocked_since": self._ago(3600 * hours),
            "serving_blocked_streak": healthy_streak,
        })
        failing = self._readiness({
            "serving_blocked_since": self._ago(3600 * hours),
            "serving_blocked_streak": failing_streak,
        })
        self.assertFalse(self._blocked(healthy))
        self.assertTrue(self._blocked(failing))

    # -- blindness is not health --------------------------------------------

    def test_a_generation_predating_the_streak_is_reported_unmeasurable(self) -> None:
        """Hosts run whatever generation was last installed. An older runner
        never writes the counter, and its absence is ignorance, not health."""
        value = self._readiness({})
        self.assertEqual(value["serving"]["unmeasurable_lanes"], ["one"])
        self.assertFalse(self._blocked(value))
        self.assertEqual(value["verified_running_supervisors"], 1)

    def test_a_generation_predating_the_streak_keeps_the_duration_only_test(self) -> None:
        """Do not regress the lease-denial path on a host that has not been
        redeployed: without a counter to read, the elapsed-time test is the
        only evidence there is, and it still fires."""
        value = self._readiness({"serving_blocked_since": self._ago(7200)})
        self.assertTrue(self._blocked(value))
        self.assertIsNone(value["serving"]["blocked_lanes"][0]["streak"])

    def test_an_unreadable_marker_is_reported_rather_than_skipped(self) -> None:
        value = self._readiness({"serving_blocked_since": "not-a-timestamp"})
        self.assertIn(
            "serving_blocked_invalid",
            {item["code"] for item in value["problems"]},
        )
        self.assertEqual(value["verified_running_supervisors"], 0)

    def test_an_unreadable_streak_is_reported_rather_than_skipped(self) -> None:
        value = self._readiness({
            "serving_blocked_since": self._ago(10800),
            "serving_blocked_streak": "many",
        })
        self.assertIn(
            "serving_blocked_streak_invalid",
            {item["code"] for item in value["problems"]},
        )
        self.assertFalse(self._blocked(value))

    def test_the_thresholds_are_configurable(self) -> None:
        value = self._readiness(
            {"serving_blocked_since": self._ago(600), "serving_blocked_streak": 3},
            blocked_serving_seconds=300, blocked_serving_streak=2,
        )
        self.assertTrue(self._blocked(value))


class ExecutedGenerationTests(unittest.TestCase):
    """The installed generation must be the one a LaunchAgent actually runs."""

    LANE = "com.danielraffel.tartci.tart-runner-macos-fleet.studio.pulp-gate.plist"
    COMMIT = "b" * 40
    MANIFEST = "c" * 64

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.agents = self.root / "LaunchAgents"
        self.agents.mkdir()
        self.generation = self.root / f"generations/{self.COMMIT}-{self.MANIFEST[:16]}"
        self.generation.mkdir(parents=True)
        self.launch = self.generation / support_manifest.LAUNCH_NAME
        self.launch.write_text("#!/bin/bash\nexit 0\n")
        self.launch.chmod(0o555)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write_plist(self, arguments: list[str]) -> None:
        (self.agents / self.LANE).write_bytes(plistlib.dumps({
            "Label": self.LANE.removesuffix(".plist"),
            "ProgramArguments": arguments,
            "RunAtLoad": True,
        }, sort_keys=False))

    def seal_bundle(self, *, commit: str, manifest_sha256: str) -> Path:
        """Materialize a launcher bundle around a frozen copy of some cohort."""
        bundle = self.root / "libexec/TartCILauncher.app"
        executable = bundle / "Contents/MacOS/tartci-launcher"
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/bin/bash\nexit 0\n")
        executable.chmod(0o755)
        sealed = bundle / fleet.SEALED_SUPPORT
        sealed.mkdir(parents=True)
        sealed_launch = sealed / support_manifest.LAUNCH_NAME
        sealed_launch.write_text("#!/bin/bash\nexit 0\n")
        sealed_launch.chmod(0o555)
        (bundle / fleet.SEALED_METADATA).write_text(json.dumps({
            "schema": 1,
            "source_commit": commit,
            "support_manifest_sha256": manifest_sha256,
            "profile_policy_sha256": "d" * 64,
            "tart_home": "/Volumes/Workshop/VMs",
        }, sort_keys=True))
        self.write_plist([str(executable), "--lane", "studio-pulp-gate"])
        return sealed_launch

    def assert_executed(self) -> dict:
        return fleet.assert_executed_generation(
            self.agents, [self.LANE],
            launch_entrypoint=self.launch,
            source_commit=self.COMMIT,
            manifest_sha256=self.MANIFEST,
        )

    def test_sealed_launcher_around_a_stale_cohort_fails_the_install(self) -> None:
        sealed_launch = self.seal_bundle(commit="a" * 40, manifest_sha256="e" * 64)
        with self.assertRaises(ValueError) as caught:
            self.assert_executed()
        message = str(caught.exception)
        self.assertIn("install_ineffective", message)
        self.assertIn(str(sealed_launch), message)
        self.assertIn(str(self.launch.resolve()), message)
        self.assertIn(f"{'a' * 40}/{'e' * 64}", message)
        self.assertIn(f"{self.COMMIT}/{self.MANIFEST}", message)

    def test_sealed_launcher_around_the_installed_cohort_succeeds(self) -> None:
        sealed_launch = self.seal_bundle(
            commit=self.COMMIT, manifest_sha256=self.MANIFEST
        )
        self.assertEqual(self.assert_executed(), {self.LANE: {
            "kind": "sealed-bundle", "executes": str(sealed_launch),
        }})

    def test_launch_agent_running_the_generation_directly_succeeds(self) -> None:
        self.write_plist(["/bin/bash", str(self.launch), "serve", "macos", "--loop"])
        self.assertEqual(self.assert_executed(), {self.LANE: {
            "kind": "generation", "executes": str(self.launch.resolve()),
        }})

    def test_launch_agent_running_a_foreign_program_fails_the_install(self) -> None:
        self.write_plist(["/usr/bin/true", "--lane", "studio-pulp-gate"])
        with self.assertRaisesRegex(ValueError, "install_ineffective"):
            self.assert_executed()

    def test_sealed_cohort_without_a_launch_entrypoint_fails_the_install(self) -> None:
        sealed_launch = self.seal_bundle(
            commit=self.COMMIT, manifest_sha256=self.MANIFEST
        )
        sealed_launch.chmod(0o755)
        sealed_launch.unlink()
        with self.assertRaisesRegex(ValueError, "no launch entrypoint"):
            self.assert_executed()


class ShippedProfileGitHubTimeoutTests(unittest.TestCase):
    """Every production macOS fleet profile must pin the GitHub API timeout.

    The generic default is 15s. Measured 2026-09-21, a single GitHub call
    exceeding that default was the dominant assignment-scan failure on the
    hosts that had not pinned it: m3 184/209 (88%), m5 213/263 (81%). m1,
    which pinned 30, showed the inverse split. The calls are not slow in
    isolation; they exceed 15s under concurrent supervisors. Dropping the key
    silently reverts a host to 15s, so pin it here rather than rely on review.
    """

    def _fleet_profiles(self):
        paths = sorted((ROOT / "profiles").glob("*-macos-fleet.toml"))
        self.assertTrue(paths, "no *-macos-fleet.toml profiles found: the glob is wrong")
        return paths

    def test_every_fleet_profile_pins_the_github_api_timeout(self) -> None:
        missing = []
        for path in self._fleet_profiles():
            with path.open("rb") as handle:
                data = tomllib.load(handle)
            if "github_api_timeout_seconds" not in data.get("host", {}):
                missing.append(path.name)
        self.assertEqual(
            missing, [],
            "these fleet profiles do not pin host.github_api_timeout_seconds and "
            "so silently fall back to the 15s default: " + ", ".join(missing),
        )

    def test_the_pinned_timeout_is_within_the_validated_range(self) -> None:
        for path in self._fleet_profiles():
            with path.open("rb") as handle:
                value = tomllib.load(handle)["host"]["github_api_timeout_seconds"]
            self.assertIsInstance(value, int, f"{path.name}: must be an integer")
            self.assertGreaterEqual(value, 5, f"{path.name}: below the validated floor")
            self.assertLessEqual(value, 60, f"{path.name}: above the validated ceiling")



class PublishedSupplyIsAFileTests(unittest.TestCase):
    def test_a_url_is_refused_without_a_network_read(self) -> None:
        url = "https://example.invalid/fleet/advertised-labels.json"
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("fetched")):
            with self.assertRaisesRegex(ValueError, "from a file, not a URL"):
                fleet.read_published(url)
            self.assertIsNone(fleet.published_commit(url))

    def test_the_default_is_the_selected_source(self) -> None:
        self.assertFalse(hasattr(fleet, "PUBLISHED_SUPPLY_URL"))
        published = fleet.read_published(fleet.PUBLISHED_SUPPLY)
        self.assertEqual("tartci.advertised-labels/v1", published["schema"])


class VerifyReceiptFleetSourceTests(unittest.TestCase):
    """verify_receipt takes its fleet source from the receipt, never the
    process environment. Standalone self-update verification on m1 ran with no
    source environment and failed every configured receipt (receipt_mismatch)."""

    ENV = ("TARTCI_FLEET_SOURCE_ROOT", "TARTCI_FLEET_SOURCE_COMMIT",
           "TARTCI_FLEET_SOURCE_REPOSITORY")

    def setUp(self) -> None:
        import test_fleet_source  # noqa: PLC0415 - shared valid-source builder
        self.configured_source = test_fleet_source.configured_source
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name).resolve()
        saved = {name: os.environ.pop(name, None) for name in self.ENV}
        self.addCleanup(lambda: [os.environ.pop(n, None) for n in self.ENV]
                        + [os.environ.__setitem__(n, v) for n, v in saved.items() if v is not None])
        self.config = self.root / "fleet.toml"
        shutil.copy(CONFIG, self.config)
        self.agents = self.root / "agents"
        self.agents.mkdir()
        # A public support generation carries the checkout's profiles and
        # published supply, which a public source's digests are taken from.
        self.support = self.root / "support"
        shutil.copytree(ROOT / "profiles", self.support / "profiles")
        (self.support / "fleet").mkdir()
        shutil.copy(ROOT / "fleet" / "advertised-labels.json",
                    self.support / "fleet" / "advertised-labels.json")
        data = fleet.load(self.config)
        self.schema = (4 if data["host"].get("persistent_runner_labels")
                       else 3 if data.get("launch_helper") is not None else 2)

    @staticmethod
    def recorded(source: "fleet.fleet_source.FleetSource") -> dict:
        return {
            "root": str(source.root), "configured": source.configured,
            "commit": source.source_commit, "repository": source.repository,
            "tree_sha256": source.tree_sha256,
            "published_supply_sha256": source.published_supply_sha256,
            "profiles_dir": str(source.profiles_dir),
            "published_supply": str(source.published_supply),
        }

    def private_source(self, name: str) -> tuple[dict, dict]:
        """A valid configured source and its receipt record, built with its env."""
        env = self.configured_source(self.root / name)
        # The commit and repository are read while the source environment is
        # set, as the installer does when it writes the receipt.
        with mock.patch.dict(os.environ, env):
            source = fleet.fleet_source.resolve(fleet.TARTCI_ROOT)
            record = self.recorded(source)
        self.assertTrue(source.configured)
        self.assertEqual(record["commit"], env["TARTCI_FLEET_SOURCE_COMMIT"])
        return env, record

    def verify(self, fleet_source_record: dict | None) -> tuple[str, list]:
        """Run verify_receipt; return the error and every root resolve() returned.

        The receipt names nothing past the fleet source, so a source that
        verifies stops at the support cohort check."""
        receipt = {"schema": self.schema, "config_path": str(self.config),
                   "agents_dir": str(self.agents)}
        if fleet_source_record is not None:
            receipt["fleet_source"] = fleet_source_record
        path = self.root / "receipt.json"
        path.write_text(json.dumps(receipt))
        roots = []
        real_resolve = fleet.fleet_source.resolve

        def spy(*args, **kwargs):
            source = real_resolve(*args, **kwargs)
            roots.append(source.root)
            return source
        with mock.patch.object(fleet.fleet_source, "resolve", side_effect=spy):
            with self.assertRaises(ValueError) as caught:
                fleet.verify_receipt(path, self.config, self.agents, self.support)
        return str(caught.exception), roots

    def assert_source_verified(self, error: str) -> None:
        self.assertNotIn("fleet source", error)
        self.assertIn("support cohort is missing or malformed", error)

    def test_a_configured_receipt_verifies_with_no_source_environment(self) -> None:
        _, record = self.private_source("private")
        for name in self.ENV:
            self.assertNotIn(name, os.environ)
        error, _ = self.verify(record)
        self.assert_source_verified(error)

    def test_a_configured_receipt_verifies_against_its_own_source_not_the_environment(
        self,
    ) -> None:
        _, record = self.private_source("private")
        other_env, other_record = self.private_source("other")
        self.assertNotEqual(record["root"], other_record["root"])
        with mock.patch.dict(os.environ, other_env):
            error, _ = self.verify(record)
        self.assert_source_verified(error)

    def test_public_and_legacy_receipts_verify_against_the_support_root(self) -> None:
        env, _ = self.private_source("private")
        public = self.recorded(
            fleet.fleet_source.resolve(self.support, allow_environment=False))
        self.assertFalse(public["configured"])
        with mock.patch.dict(os.environ, env):
            for label, record in (("public", public), ("legacy", None)):
                with self.subTest(receipt=label):
                    error, roots = self.verify(record)
                    self.assert_source_verified(error)
                    self.assertTrue(roots, "verify_receipt resolved no source")
                    self.assertEqual(roots[-1], self.support.resolve())


class FleetHandbookLaneRedundancyTests(unittest.TestCase):
    """fleet-handbook CI is served from more than one host, so one host leaving
    the pool (drain, self-update, disk pressure) does not stop it."""

    LABELS = ["self-hosted", "Linux", "ARM64", "fleet-handbook-ci"]
    PLIST_MARK = ".tart-runner-linux-fleet."

    @staticmethod
    def lane(data: dict) -> dict:
        return next(lane for lane in data["linux_lane"] if lane["id"] == "fleet-handbook-ci")

    def fh_plists(self, data: dict) -> list[str]:
        return sorted(name for name in fleet.rendered_plists(data)
                      if self.PLIST_MARK in name and ".fleet-handbook-ci" in name)

    def test_two_hosts_serve_the_same_label_and_runner_group(self) -> None:
        enabled = {}
        for host in ("m5", "m5studio"):
            lane = self.lane(fleet.load(HOST_CONFIGS[host]))
            self.assertEqual(lane["labels"], self.LABELS, host)
            self.assertTrue(lane["enabled"], host)
            enabled[host] = lane["runner_group_id"]
        self.assertEqual(len(set(enabled.values())), 1, "both hosts register in one runner group")

    def test_a_host_that_stops_serving_the_lane_leaves_the_other_rendering_it(self) -> None:
        m5 = fleet.load(HOST_CONFIGS["m5"])
        studio = fleet.load(HOST_CONFIGS["m5studio"])
        # Control: with both serving, each renders its own plist.
        self.assertEqual(len(self.fh_plists(m5)), 1)
        self.assertGreaterEqual(len(self.fh_plists(studio)), 1)
        # One host out: it renders no fleet-handbook plist, the other is untouched.
        self.lane(studio)["enabled"] = False
        self.assertEqual(self.fh_plists(studio), [])
        self.assertEqual(len(self.fh_plists(m5)), 1)
        self.lane(m5)["enabled"] = False
        self.assertEqual(self.fh_plists(m5), [])


if __name__ == "__main__":
    unittest.main()


class OverflowHostTests(unittest.TestCase):
    """`[host] overflow = true`: a travelling or remote host takes only work
    that has already waited, so it never competes with healthy hosts."""

    def profile(self, extra: str) -> dict:
        text = HOST_CONFIGS["m5"].read_text(encoding="utf-8")
        text = text.replace('[host]\nid = "m5"\n', '[host]\nid = "m5"\n' + extra, 1)
        self.assertIn(extra, text)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        path = tmp / "m5-macos-fleet.toml"
        path.write_text(text, encoding="utf-8")
        return fleet.load(path)

    @staticmethod
    def envs(data: dict) -> dict:
        return {name: plistlib.loads(body)["EnvironmentVariables"]
                for name, body in fleet.rendered_plists(data).items()
                if ".tart-runner-linux-fleet." not in name}

    def test_default_hosts_are_unchanged(self) -> None:
        data = fleet.load(HOST_CONFIGS["m5"])
        lanes = {lane["id"]: lane for lane in data["lane"]}
        for name, env in self.envs(data).items():
            lane_id = name.split(".")[5]
            with self.subTest(plist=name):
                self.assertEqual(env["TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS"],
                                 str(lanes[lane_id].get("min_queued_age_seconds", 0)))
                self.assertNotIn("TARTCI_HOST_OVERFLOW", env)
                self.assertNotIn("TARTCI_RUNNER_BREAKER", env, "the breaker is on by default")
        vellum = [env for name, env in self.envs(data).items() if ".vellum-gate." in name
                  or name.endswith(".vellum-gate.plist")]
        self.assertTrue(vellum)
        self.assertEqual(vellum[0].get("TARTCI_REFRESH_AFTER_EVERY_SERVE"), "1")

    def test_one_key_makes_every_lane_wait_twenty_minutes(self) -> None:
        envs = self.envs(self.profile("overflow = true\n"))
        self.assertTrue(envs)
        for name, env in envs.items():
            with self.subTest(plist=name):
                self.assertGreaterEqual(int(env["TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS"]), 1200)
                self.assertEqual(env["TARTCI_HOST_OVERFLOW"], "1")
                # A post-serve refresh or a merge-group hold is pure cost when
                # a just-queued job cannot count.
                self.assertNotIn("TARTCI_REFRESH_AFTER_EVERY_SERVE", env)
                self.assertNotIn("TARTCI_PR_CLASS_YIELD", env)

    def test_the_overflow_age_can_be_set_and_a_longer_lane_age_wins(self) -> None:
        self.assertEqual(fleet.effective_min_queued_age(
            {"overflow": True, "overflow_min_queued_age_seconds": 300}, {}), 300)
        self.assertEqual(fleet.effective_min_queued_age(
            {"overflow": True}, {"min_queued_age_seconds": 3600}), 3600)
        self.assertEqual(fleet.effective_min_queued_age({}, {"min_queued_age_seconds": 0}), 0)
        envs = self.envs(self.profile("overflow = true\noverflow_min_queued_age_seconds = 600\n"))
        self.assertEqual({env["TARTCI_RUNNER_MIN_QUEUED_AGE_SECONDS"] for env in envs.values()},
                         {"600"})

    def test_an_overflow_age_without_overflow_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "overflow_min_queued_age_seconds"):
            self.profile("overflow_min_queued_age_seconds = 600\n")
        with self.assertRaisesRegex(ValueError, "host.overflow must be a boolean"):
            self.profile('overflow = "yes"\n')

    def test_the_runner_breaker_can_be_turned_off_per_host(self) -> None:
        envs = self.envs(self.profile("runner_breaker = false\n"))
        self.assertEqual({env.get("TARTCI_RUNNER_BREAKER") for env in envs.values()}, {"0"})

    def test_lead_relay_command_renders_into_every_lane_plist_when_set(self) -> None:
        for name, env in self.envs(fleet.load(HOST_CONFIGS["m5"])).items():
            with self.subTest(plist=name):
                self.assertNotIn("TARTCI_LEAD_RELAY_COMMAND", env, "unset by default")
        envs = self.envs(self.profile('lead_relay_command = "lead-relay --to lead"\n'))
        self.assertTrue(envs)
        for name, env in envs.items():
            with self.subTest(plist=name):
                self.assertEqual(env["TARTCI_LEAD_RELAY_COMMAND"], "lead-relay --to lead")
        with self.assertRaisesRegex(ValueError, "host.lead_relay_command"):
            self.profile('lead_relay_command = ""\n')
        with self.assertRaisesRegex(ValueError, "host.lead_relay_command"):
            self.profile("lead_relay_command = 3\n")

    def test_mobile_is_a_boolean_that_renders_nothing(self) -> None:
        envs = self.envs(self.profile("mobile = true\n"))
        for env in envs.values():
            self.assertNotIn("TARTCI_HOST_OVERFLOW", env)
        with self.assertRaisesRegex(ValueError, "host.mobile must be a boolean"):
            self.profile('mobile = "yes"\n')


class RemovedLaneTests(unittest.TestCase):
    """A profile that drops an installed lane must say so (m5, 2026-12-06:
    fleet-ssh e2f8adb0 dropped `pulp-release`; pool on left it out, the update
    rolled back three times and the host halted for 6.1 days)."""

    def profile(self, *, drop: str = "", declare: str = "", drop_linux: str = "") -> dict:
        text = HOST_CONFIGS["m5"].read_text(encoding="utf-8")
        if drop_linux:
            head, _, rest = text.partition(f'[[linux_lane]]\nid = "{drop_linux}"\n')
            self.assertTrue(rest, f"no linux_lane {drop_linux}")
            tail = rest.split("[[linux_lane]]\n", 1)
            text = head + ("[[linux_lane]]\n" + tail[1] if len(tail) == 2 else "")
        if declare:
            text = text.replace('[host]\nid = "m5"\n', f'[host]\nid = "m5"\nremoved_lanes = ["{declare}"]\n', 1)
        if drop:
            head, _, rest = text.partition(f'[[lane]]\nid = "{drop}"\n')
            self.assertTrue(rest, f"no lane {drop}")
            tail = rest.split("[[lane]]\n", 1)
            text = head + ("[[lane]]\n" + tail[1] if len(tail) == 2 else "")
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        path = tmp / "m5-macos-fleet.toml"
        path.write_text(text, encoding="utf-8")
        return fleet.load(path)

    def test_a_dropped_lane_is_reported(self) -> None:
        installed = self.profile()
        target = self.profile(drop="spectr-gate")
        self.assertEqual(fleet.undeclared_lane_removals(installed, target), ["spectr-gate"])

    def test_a_declared_removal_is_not(self) -> None:
        installed = self.profile()
        target = self.profile(drop="spectr-gate", declare="spectr-gate")
        self.assertEqual(fleet.undeclared_lane_removals(installed, target), [])

    def test_no_change_and_added_lanes_are_not_removals(self) -> None:
        installed = self.profile()
        self.assertEqual(fleet.undeclared_lane_removals(installed, installed), [])
        self.assertEqual(fleet.undeclared_lane_removals(self.profile(drop="spectr-gate"), installed), [])

    def test_declaring_a_lane_the_profile_still_defines_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "still defines"):
            self.profile(declare="spectr-gate")

    def test_a_dropped_enabled_linux_lane_is_reported_and_can_be_declared(self) -> None:
        installed = self.profile()
        self.assertIn("fleet-handbook-ci", fleet.defined_lane_ids(installed))
        target = self.profile(drop_linux="fleet-handbook-ci")
        self.assertEqual(fleet.undeclared_lane_removals(installed, target), ["fleet-handbook-ci"])
        declared = self.profile(drop_linux="fleet-handbook-ci", declare="fleet-handbook-ci")
        self.assertEqual(fleet.undeclared_lane_removals(installed, declared), [])

    def test_declaring_a_linux_lane_the_profile_still_defines_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "still defines"):
            self.profile(declare="fleet-handbook-ci")

    def test_a_malformed_declaration_is_refused(self) -> None:
        text = HOST_CONFIGS["m5"].read_text(encoding="utf-8").replace(
            '[host]\nid = "m5"\n', '[host]\nid = "m5"\nremoved_lanes = "spectr-gate"\n', 1)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        path = tmp / "m5-macos-fleet.toml"
        path.write_text(text, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "removed_lanes"):
            fleet.load(path)
