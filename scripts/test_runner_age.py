#!/usr/bin/env python3
"""Hermetic tests for the golden runner age check. No network, no VMs."""

from __future__ import annotations

import testing_support  # noqa: E402,F401
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import runner_age as ra  # noqa: E402
import runner_version as rv  # noqa: E402
import tool_freshness as tf  # noqa: E402

NOW = 1790000000.0
REFUSAL = ("√ Connected to GitHub\n"
           "An error occurred: Runner version v2.336.0 is deprecated and cannot receive messages.\n")


class PolicyTests(unittest.TestCase):
    def test_current_version_is_ok(self):
        self.assertEqual(ra.classify("2.338.2", "2.338.2")["verdict"], "ok")

    def test_one_minor_behind_is_ok(self):
        self.assertEqual(ra.classify("2.337.0", "2.338.2")["verdict"], "ok")

    def test_two_minor_behind_is_warn(self):
        row = ra.classify("2.336.0", "2.338.2")
        self.assertEqual((row["verdict"], row["installed"], row["latest"]),
                         ("warn", "2.336.0", "2.338.2"))

    def test_refusal_of_the_installed_version_is_fail(self):
        row = ra.classify("2.336.0", "2.338.2", refused={"2.336.0"})
        self.assertEqual(row["verdict"], "fail")
        self.assertIn("refuses runner v2.336.0", row["reason"])

    def test_refusal_fails_even_when_the_version_is_unrecorded(self):
        self.assertEqual(ra.classify(None, None, refused={"2.336.0"})["verdict"], "fail")

    def test_installed_refusal_wins_among_several(self):
        row = ra.classify("2.336.0", "2.338.2", refused={"2.330.0", "2.336.0"})
        self.assertIn("v2.336.0", row["reason"])
        row = ra.classify(None, None, refused={"2.330.0", "2.336.0"})
        self.assertIn("v2.336.0", row["reason"])

    def test_any_live_refusal_fails_and_names_the_installed_version_first(self):
        row = ra.classify("2.338.2", "2.338.2", refused={"2.336.0"})
        self.assertEqual(row["verdict"], "fail")
        self.assertIn("v2.336.0", row["reason"])

    def test_unrecorded_version_is_unknown(self):
        self.assertEqual(ra.classify(None, "2.338.2")["verdict"], "unknown")

    def test_unreadable_latest_is_unknown(self):
        self.assertEqual(ra.classify("2.336.0", None)["verdict"], "unknown")

    def test_lag_is_shown_but_is_not_a_problem(self):
        row = dict(ra.classify("2.330.0", "2.338.2"), golden="g")
        self.assertEqual(row["verdict"], "warn")
        self.assertEqual(ra.problems([row]), [])

    def test_refusal_problem_text_names_only_the_refused_version(self):
        before = ra.problems([dict(ra.classify("2.336.0", "2.338.2", {"2.336.0"}), golden="g")])
        after = ra.problems([dict(ra.classify("2.336.0", "2.341.0", {"2.336.0"}), golden="g")])
        self.assertEqual(before, after)
        self.assertEqual(before, ["g: FAIL: GitHub refuses runner v2.336.0 as deprecated"])

    def test_agrees_with_the_pin_rule(self):
        names = {"problem": "fail", "warn": "warn", "ok": "ok", "unknown": "unknown"}
        for installed, latest in (("2.338.2", "2.338.2"), ("2.337.0", "2.338.2"),
                                  ("2.336.0", "2.338.2"), ("2.330.0", "2.338.2"),
                                  ("2.336.0", None), ("2.336.0", "3.0.0")):
            with self.subTest(installed=installed, latest=latest):
                self.assertEqual(ra.classify(installed, latest)["verdict"],
                                 names[rv.evaluate(installed, latest, [])[0]])
        hit = [{"version": "2.336.0", "log": "x"}]
        self.assertEqual(ra.classify("2.336.0", "2.338.2", refused={"2.336.0"})["verdict"],
                         names[rv.evaluate("2.336.0", "2.338.2", hit)[0]])


class ProblemTests(unittest.TestCase):
    def test_healthy_host_has_no_problem(self):
        rows = ra.collect(("pulp-build-runner", "pulp-linux-build"), NOW, latest="2.338.2",
                          present=lambda: {"pulp-build-runner", "pulp-linux-build"},
                          read=lambda g: "2.338.2",
                          pin=lambda: "2.338.2", refusal=lambda g, v: set())
        self.assertEqual([r["verdict"] for r in rows], ["ok", "ok"])
        self.assertEqual(ra.problems(rows), [])

    def test_unknown_is_not_a_problem(self):
        rows = ra.collect(("pulp-build-runner", "pulp-linux-build"), NOW, latest=None,
                          present=lambda: {"pulp-build-runner", "pulp-linux-build"},
                          read=lambda g: None, pin=lambda: None, refusal=lambda g, v: set())
        self.assertEqual([r["verdict"] for r in rows], ["unknown", "unknown"])
        self.assertEqual(ra.problems(rows), [])

    def test_only_the_refusal_is_a_problem(self):
        rows = [dict(ra.classify("2.336.0", "2.338.2"), golden="a"),
                dict(ra.classify(None, None, refused={"2.336.0"}), golden="b")]
        self.assertEqual(ra.problems(rows),
                         ["b: FAIL: GitHub refuses runner v2.336.0 as deprecated"])


class CollectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        env = {"TARTCI_HOME": str(self.home / ".tartci"),
               "TARTCI_LINUX_LOGS": str(self.home / "linux-logs"),
               "TARTCI_STATE_DIR": str(self.home / "macos-state")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_log(self, path: Path, text: str, age: float = 60.0) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        os.utime(path, (NOW - age, NOW - age))

    def test_reads_the_record_and_skips_absent_goldens(self):
        ra.record("pulp-linux-build:latest", "2.336.0", now=NOW)
        rows = ra.collect(("pulp-build-runner", "pulp-linux-build"), NOW, latest="2.338.2",
                          present=lambda: {"pulp-linux-build"})
        self.assertEqual([(r["golden"], r["verdict"], r["source"]) for r in rows],
                         [("pulp-linux-build", "warn", "record")])

    def test_no_record_is_unknown(self):
        rows = ra.collect(("pulp-linux-build",), NOW, latest="2.338.2",
                          present=lambda: {"pulp-linux-build"})
        self.assertEqual(rows[0]["verdict"], "unknown")

    def test_linux_refusal_log_line_is_fail(self):
        self.write_log(self.home / "linux-logs" / "linux-ephr-1-1" / "runner-output.log", REFUSAL)
        rows = ra.collect(("pulp-linux-build",), NOW, latest="2.338.2",
                          present=lambda: {"pulp-linux-build"})
        self.assertEqual(rows[0]["verdict"], "fail")
        self.assertEqual(ra.problems(rows),
                         ["pulp-linux-build: FAIL: GitHub refuses runner v2.336.0 as deprecated"])

    def test_macos_refusal_log_line_is_fail(self):
        self.write_log(self.home / "macos-state" / "vm-1.actions-runner.log", REFUSAL)
        rows = ra.collect(("pulp-build-runner",), NOW, latest="2.338.2",
                          present=lambda: {"pulp-build-runner"}, pin=lambda: "2.336.0")
        self.assertEqual(rows[0]["verdict"], "fail")

    def test_refusal_outlives_its_log(self):
        # The watchdog pass sees the refusal and remembers it. A day later the
        # log is old and the lane has not run, and the host is still broken.
        log = self.home / "linux-logs" / "linux-ephr-1-1" / "runner-output.log"
        self.write_log(log, REFUSAL)
        kw = dict(latest="2.338.2", present=lambda: {"pulp-linux-build"})
        self.assertEqual(ra.collect(("pulp-linux-build",), NOW, persist=True, **kw)[0]["verdict"],
                         "fail")
        later = NOW + 3 * ra.LOG_SCAN_WINDOW_SECS
        self.assertEqual(ra.collect(("pulp-linux-build",), later, **kw)[0]["verdict"], "fail")
        log.unlink()
        self.assertEqual(ra.collect(("pulp-linux-build",), later, **kw)[0]["verdict"], "fail")

    def test_doctor_read_does_not_remember(self):
        self.write_log(self.home / "linux-logs" / "linux-ephr-1-1" / "runner-output.log", REFUSAL)
        ra.collect(("pulp-linux-build",), NOW, latest="2.338.2",
                   present=lambda: {"pulp-linux-build"})
        self.assertEqual(ra.read_refused("pulp-linux-build"), {})

    def test_old_log_alone_is_not_opened(self):
        self.write_log(self.home / "linux-logs" / "linux-ephr-1-1" / "runner-output.log",
                       REFUSAL, age=ra.LOG_SCAN_WINDOW_SECS + 60)
        rows = ra.collect(("pulp-linux-build",), NOW, latest="2.338.2",
                          present=lambda: {"pulp-linux-build"})
        self.assertEqual(rows[0]["verdict"], "unknown")

    def test_refusal_clears_once_a_newer_version_is_recorded(self):
        self.write_log(self.home / "linux-logs" / "linux-ephr-1-1" / "runner-output.log", REFUSAL)
        kw = dict(latest="2.338.2", present=lambda: {"pulp-linux-build"}, persist=True)
        self.assertEqual(ra.collect(("pulp-linux-build",), NOW, **kw)[0]["verdict"], "fail")
        ra.record("pulp-linux-build", "2.338.2", now=NOW, source="operator")
        self.assertEqual(ra.collect(("pulp-linux-build",), NOW, **kw)[0]["verdict"], "ok")
        self.assertEqual(ra.read_refused("pulp-linux-build"), {})

    def test_macos_golden_is_judged_by_the_pin_not_a_record(self):
        ra.record("pulp-build-runner", "2.336.0", now=NOW)
        rows = ra.collect(("pulp-build-runner",), NOW, latest="2.338.2",
                          present=lambda: {"pulp-build-runner"}, pin=lambda: "2.338.2")
        self.assertEqual((rows[0]["verdict"], rows[0]["installed"], rows[0]["source"]),
                         ("ok", "2.338.2", "pin"))

    def test_macos_pin_is_read_from_the_supervisor(self):
        self.assertRegex(ra.macos_pin() or "", r"^\d+\.\d+\.\d+$")
        self.assertIsNone(ra.macos_pin(Path("/nonexistent/runner.sh")))

    def test_unlistable_images_judge_nothing(self):
        # Without the image list this host may not hold the golden at all, so a
        # stale pin or record must not alert for it.
        rows = ra.collect(("pulp-build-runner", "pulp-linux-build"), NOW, latest="2.338.2",
                          present=lambda: None, read=lambda g: "2.330.0",
                          pin=lambda: "2.330.0", refusal=lambda g, v: {"2.330.0"})
        self.assertEqual([r["verdict"] for r in rows], ["unknown", "unknown"])
        self.assertEqual(ra.problems(rows), [])

    def test_macos_refusal_is_found_in_a_fleet_lane_state_dir(self):
        # Fleet lanes keep their runner logs under state/macos-fleet/<lane>/.
        with mock.patch.dict(os.environ):
            os.environ.pop("TARTCI_STATE_DIR")
            self.write_log(self.home / ".tartci" / "state" / "macos-fleet" / "pulp-gate"
                           / "vm-1.actions-runner.log", REFUSAL)
            rows = ra.collect(("pulp-build-runner",), NOW, latest="2.338.2",
                              present=lambda: {"pulp-build-runner"}, pin=lambda: "2.336.0")
        self.assertEqual(rows[0]["verdict"], "fail")

    def test_macos_refusal_of_an_older_pin_does_not_apply(self):
        self.write_log(self.home / "macos-state" / "vm-1.actions-runner.log", REFUSAL)
        rows = ra.collect(("pulp-build-runner",), NOW, latest="2.338.2",
                          present=lambda: {"pulp-build-runner"}, pin=lambda: "2.338.2")
        self.assertEqual(rows[0]["verdict"], "ok")

    def test_refusal_logged_after_the_record_fails_whatever_it_names(self):
        # The record says 2.338.2 but the lane is still being refused as
        # 2.336.0: the record is wrong about what the golden carries.
        record = ra.record("pulp-linux-build", "2.338.2", source="operator")
        after = os.path.getmtime(record) + 600
        log = self.home / "linux-logs" / "linux-ephr-1-2" / "runner-output.log"
        self.write_log(log, REFUSAL)
        os.utime(log, (after, after))
        rows = ra.collect(("pulp-linux-build",), after + 60, latest="2.338.2",
                          present=lambda: {"pulp-linux-build"})
        self.assertEqual(rows[0]["verdict"], "fail")

    def test_remembered_refusal_is_reported_when_images_cannot_be_listed(self):
        self.write_log(self.home / "linux-logs" / "linux-ephr-1-1" / "runner-output.log", REFUSAL)
        ra.collect(("pulp-linux-build",), NOW, latest="2.338.2", persist=True,
                   present=lambda: {"pulp-linux-build"})
        rows = ra.collect(("pulp-linux-build",), NOW, latest="2.338.2", present=lambda: None)
        self.assertEqual(rows[0]["verdict"], "fail")

    def test_refusal_past_the_log_head_is_not_read(self):
        self.write_log(self.home / "linux-logs" / "linux-ephr-1-1" / "runner-output.log",
                       "x" * (ra.LOG_HEAD_BYTES + 10) + REFUSAL)
        self.assertEqual(ra.scan_refusals("pulp-linux-build", NOW), {})

    def test_present_goldens_parses_names_and_tags(self):
        done = mock.Mock(returncode=0, stdout="pulp-linux-build:latest\nm5-gate-01\n\n")
        with mock.patch.object(ra.subprocess, "run", return_value=done):
            self.assertEqual(ra.present_goldens(), {"pulp-linux-build", "m5-gate-01"})
        with mock.patch.object(ra.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="")):
            self.assertIsNone(ra.present_goldens())
        with mock.patch.object(ra.subprocess, "run", side_effect=OSError("no tart")):
            self.assertIsNone(ra.present_goldens())

    def test_record_with_a_non_string_version_is_unknown(self):
        path = ra.record("pulp-linux-build", "2.338.2", now=NOW)
        path.write_text(json.dumps({"version": 2338}))
        self.assertIsNone(ra.read_record("pulp-linux-build"))

    def test_render_tolerates_a_truncated_row(self):
        self.assertEqual(ra.render({"golden": "x"}), "x: UNKNOWN: ")

    def test_record_refuses_garbage_and_accepts_listener_output(self):
        with self.assertRaises(ValueError):
            ra.record("pulp-linux-build", "not-a-version")
        ra.record("pulp-linux-build", "2.338.2\n", now=NOW)
        self.assertEqual(ra.read_record("pulp-linux-build"), "2.338.2")


class SurfaceTests(unittest.TestCase):
    """The doctor CLI (human and --json) and the alert path through tool freshness."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        env = {"TARTCI_HOME": str(self.home / ".tartci"),
               "TARTCI_LINUX_LOGS": str(self.home / "linux-logs"),
               "TARTCI_STATE_DIR": str(self.home / "macos-state")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *args, refused=None):
        out = []
        with mock.patch.object(ra, "latest_release", lambda home=None: "2.338.2"), \
                mock.patch.object(ra, "present_goldens", lambda: {"pulp-linux-build"}), \
                mock.patch.object(ra, "scan_refusals",
                                  lambda g, now, home=None: {refused: now} if refused else {}), \
                mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            code = ra.main(["check", *args])
        return code, "\n".join(out)

    def test_json_names_the_refused_golden_and_exits_1(self):
        code, text = self.run_cli("--json", "--golden", "pulp-linux-build", refused="2.336.0")
        row = json.loads(text)["goldens"][0]
        self.assertEqual((code, row["golden"], row["verdict"]), (1, "pulp-linux-build", "fail"))

    def test_behind_is_shown_and_exits_0(self):
        ra.record("pulp-linux-build", "2.336.0", now=NOW)
        code, text = self.run_cli("--golden", "pulp-linux-build")
        self.assertEqual(code, 0)
        self.assertIn("pulp-linux-build: WARN: runner v2.336.0 is 2 minor versions behind", text)

    def test_unknown_is_shown_and_exits_0(self):
        code, text = self.run_cli("--golden", "pulp-linux-build")
        self.assertEqual(code, 0)
        self.assertIn("pulp-linux-build: UNKNOWN: runner version is not recorded", text)

    def summary_after_refresh(self, latest, refused=None, recorded=None):
        if recorded:
            ra.record("pulp-linux-build", recorded, now=NOW)
        settings = {"stale_hours": 12.0, "tools": {},
                    "runner_age": {"goldens": ["pulp-linux-build"]}}
        with mock.patch.object(ra, "present_goldens", lambda: {"pulp-linux-build"}), \
                mock.patch.object(ra, "latest_release", lambda home=None: latest), \
                mock.patch.object(ra, "scan_refusals",
                                  lambda g, now, home=None: {refused: now} if refused else {}):
            tf.refresh(self.home, NOW, settings=settings, feed=lambda repo: "")
        import state_age
        with mock.patch.object(state_age, "clock", lambda: NOW + 60):
            return tf.summary(self.home)

    def test_tool_freshness_healthy_host_has_no_problem(self):
        summary = self.summary_after_refresh("2.338.2", recorded="2.338.2")
        self.assertIsNone(summary["problem"])
        self.assertIn("runner age pulp-linux-build: OK", "\n".join(summary["lines"]))

    def test_tool_freshness_unknown_is_shown_but_not_a_problem(self):
        summary = self.summary_after_refresh(None)
        self.assertIsNone(summary["problem"])
        self.assertIn("runner age pulp-linux-build: UNKNOWN", "\n".join(summary["lines"]))

    def test_tool_freshness_refusal_is_a_problem(self):
        summary = self.summary_after_refresh("2.338.2", refused="2.336.0")
        self.assertIn("runner age pulp-linux-build: FAIL: GitHub refuses runner v2.336.0",
                      summary["problem"])

    def test_tool_freshness_behind_is_shown_but_not_a_problem(self):
        summary = self.summary_after_refresh("2.338.2", recorded="2.336.0")
        self.assertIsNone(summary["problem"])
        self.assertIn("runner age pulp-linux-build: WARN", "\n".join(summary["lines"]))

    def test_measure_failure_is_unknown_not_a_problem(self):
        with mock.patch.object(ra, "collect", side_effect=OSError("boom")):
            rows = tf.measure_runner_age({"goldens": ["x"]}, self.home, NOW)
        self.assertEqual(rows[0]["verdict"], "unknown")
        self.assertEqual(ra.problems(rows), [])

    def test_the_documented_remedy_commands_run(self):
        # Run the record command exactly as fleet_reasons.json prints it, from
        # the checkout root, and check it clears a remembered refusal.
        remedy = json.loads((HERE / "fleet_reasons.json").read_text())[
            "reasons"]["tool_freshness_stale"]["remedy"]
        match = re.search(r"`(python3 scripts/runner_age\.py record [^`]+)`", remedy)
        self.assertIsNotNone(match, remedy)
        command = match.group(1).replace("<name>", "pulp-linux-build").replace(
            "<version>", "2.338.2")
        self.assertNotIn("<", command)
        ra.remember_refused("pulp-linux-build", {"2.336.0": NOW - 3600})
        done = subprocess.run(command, shell=True, cwd=str(HERE.parent),
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(ra.read_record("pulp-linux-build"), "2.338.2")
        rows = ra.collect(("pulp-linux-build",), NOW, latest="2.338.2", persist=True,
                          present=lambda: {"pulp-linux-build"})
        self.assertEqual(rows[0]["verdict"], "ok")
        self.assertIn("`tartci fleet-macos tool-freshness --refresh`", remedy)
        dispatcher = (HERE.parent / "tartci").read_text()
        self.assertIn("tool-freshness", dispatcher)
        self.assertIn("providers/common/actions-runner-pin.lib.sh", remedy)

    def test_runbook_describes_pinned_install_and_linux_breaker_reset(self):
        runbook = (HERE.parent / "docs/runbook.md").read_text()
        section = runbook.split("### Runner agent age in the goldens", 1)[1].split("\n### ", 1)[0]
        self.assertIn("installs the shared pinned release", section)
        self.assertIn("fleet-handbook-linux-build", section)
        self.assertIn("advance `TARTCI_ACTIONS_RUNNER_VERSION`", section)
        self.assertIn("<the lane's golden>", section)
        self.assertIn("TARTCI_RUNNER_BREAKER_DIR=", section)
        self.assertIn("runner_breaker.py operator --action undrain", section)
        override = 'TARTCI_RUNNER_BREAKER=1 TARTCI_RUNNER_BREAKER_DIR="${TARTCI_LINUX_RUNNER_BREAKER_DIR:-$HOME/.tartci/state/linux-runner-breaker}"'
        self.assertIn(override + " python3 scripts/runner_breaker.py status --json", section)
        self.assertIn(override + " python3 scripts/runner_breaker.py operator --action undrain", section)
        self.assertIn("Verify every listed golden passes before the host-wide reset", section)
        self.assertIn("providers/tart-linux/runner.sh --smoke", section)

    def test_runbook_breaker_recovery_matches_the_breaker_code(self):
        runbook = (HERE.parent / "docs/runbook.md").read_text()
        section = runbook.split("### Runner agent age in the goldens", 1)[1].split("\n### ", 1)[0]
        breaker = (HERE / "runner_breaker.py").read_text()
        # A quarantine file is a recovery contract only when the breaker writes one.
        if ".invalid." not in breaker:
            self.assertNotIn("breaker.json.invalid", section)
        self.assertIn("Only isolated lanes can create a block", section)
        normalized = " ".join(section.split())
        self.assertIn("A retirement block covers every lane using that golden.", normalized)
        self.assertIn("A floor block covers lanes with golden checks enabled for the same golden and minimum version.", normalized)
        source = (HERE.parent / "providers/tart-linux/runner.sh").read_text()
        self.assertIn("follow the Linux golden recovery procedure before resetting", source)
        override = 'TARTCI_RUNNER_BREAKER=1 TARTCI_RUNNER_BREAKER_DIR="${TARTCI_LINUX_RUNNER_BREAKER_DIR:-$HOME/.tartci/state/linux-runner-breaker}"'
        # status is lenient, so the reset inventory is gated on the strict validate.
        self.assertLess(section.index(override + " python3 scripts/runner_breaker.py validate"),
                        section.index(override + " python3 scripts/runner_breaker.py status --json"))
        self.assertIn("unless `validate` exits 0", section)
        prepare = (HERE.parent / "docs/prepare.md").read_text()
        self.assertIn("advance\n`TARTCI_ACTIONS_RUNNER_VERSION`", prepare)


class RecoveryCommandTests(unittest.TestCase):
    """Runs the runbook's own Linux recovery commands, as written."""

    def section(self):
        runbook = (HERE.parent / "docs/runbook.md").read_text()
        return runbook.split("### Runner agent age in the goldens", 1)[1].split("\n### ", 1)[0]

    def test_recovery_requires_listener_evidence_to_reset_a_streak(self):
        self.assertIn("`Listening for Jobs` or `Running job:`", self.section())
        self.assertIn("A missing or unreadable log leaves the streak unchanged.", self.section())

    def test_recovery_bakes_under_a_staging_name(self):
        command = re.search(r"`tartci prepare linux --name ([^ `]+)`", self.section())
        self.assertIsNotNone(command)
        self.assertNotEqual(command.group(1), "pulp-linux-build")

    def test_recovery_smokes_the_isolated_stage_before_draining_for_cutover(self):
        section = self.section()
        smoke = 'TARTCI_LINUX_GOLDEN="<the staged golden>" providers/tart-linux/runner.sh --smoke'
        self.assertIn(smoke, section)
        self.assertLess(section.index(smoke), section.index("`tart rename`"))
        self.assertIn("while pool admission is open", " ".join(section.split()))

    def test_recovery_verifies_the_refreshed_pin_after_isolated_smoke(self):
        section = " ".join(self.section().split())
        verification = "Compare the reported version with the refreshed pin."
        smoke = section.index("providers/tart-linux/runner.sh --smoke")
        self.assertIn("TARTCI_GOLDEN_CHECK ok actions runner", section)
        self.assertLess(smoke, section.index(verification))
        self.assertLess(section.index(verification), section.index("`tart rename`"))

    def test_recovery_selects_the_lane_tart_store_before_rename(self):
        section = " ".join(self.section().split())
        self.assertIn("`tart rename` with that same `TART_HOME` exported", section)
        self.assertLess(section.index("TART_HOME=<the lane's tart_home> tart list"),
                        section.index("`tart rename`"))
        self.assertIn("Verify the replacement derivative is installed under the configured name before the raised",
                      section)

    def test_recovery_waits_for_every_breaker_writer_before_inventory(self):
        section = " ".join(self.section().split())
        wait = "Wait for every Linux lane that shares the breaker directory to finish cleanup"
        self.assertIn(wait, section)
        stop = "Run `tartci pool off` without force"
        self.assertIn(stop, section)
        self.assertIn("Linux LaunchAgents outside the pool's ownership and manually started supervisors", section)
        self.assertLess(section.index("Reopen pool admission"),
                        section.index("Restore the independent lanes that were running before the drain"))
        self.assertLess(section.index("`tartci pool drain`"), section.index(wait))
        self.assertLess(section.index(wait), section.index(stop))
        self.assertLess(section.index(stop), section.index("python3 scripts/runner_breaker.py validate"))
        self.assertLess(section.index("python3 scripts/runner_breaker.py operator --action undrain"),
                        section.index("Reopen pool admission"))

    def test_recovery_gives_non_isolated_lanes_a_supported_verification_path(self):
        section = " ".join(self.section().split())
        self.assertRegex(section, r"For a non-isolated lane[^.]*disposable clone")
        reasons = json.loads((HERE / "fleet_reasons.json").read_text())
        remedy = reasons["reasons"]["tool_freshness_stale"]["remedy"]
        self.assertIn("For isolated lanes, run", remedy)
        self.assertIn("`runner age` line marked `FAIL`", remedy)
        self.assertIn("For non-isolated lanes, verify the version in a disposable clone", remedy)

    def test_recovery_diagnostic_bakes_the_base_under_a_staging_name(self):
        reasons = json.loads((HERE / "fleet_reasons.json").read_text())
        remedy = reasons["reasons"]["tool_freshness_stale"]["remedy"]
        command = re.search(r"`tartci prepare linux --name ([^ `]+)`", remedy)
        self.assertIsNotNone(command)
        self.assertNotEqual(command.group(1), "pulp-linux-build")
        self.assertNotIn("`tartci prepare linux`", remedy)

    def test_recovery_calls_three_observations_the_configurable_default(self):
        self.assertIn("`TARTCI_RUNNER_BREAKER_K` defaults to three", self.section())

    def commands(self):
        lines = [line.strip() for line in self.section().splitlines()
                 if "python3 scripts/runner_breaker.py" in line and line.startswith("      ")]
        return {line.split("runner_breaker.py ", 1)[1]: line for line in lines}

    def test_recovery_sequence_works_with_the_breaker_switched_off(self):
        cmds = self.commands()
        self.assertEqual(set(cmds), {"validate", "status --json", "operator --action undrain"})
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "linux-runner-breaker"
            state.mkdir()
            (state / "breaker.json").write_text(json.dumps({
                "state": "closed", "streak": [], "deprecated_streak": [],
                "deprecated_blocks": {"g": {"version": "2.336.0", "at": "2026-12-09T00:00:00Z"}}}))
            env = dict(os.environ, HOME=td, TARTCI_RUNNER_BREAKER="0",
                       TARTCI_LINUX_RUNNER_BREAKER_DIR=str(state))
            env.pop("TARTCI_RUNNER_BREAKER_DIR", None)

            def run(key):
                return subprocess.run(["bash", "-c", cmds[key]], cwd=HERE.parent, env=env,
                                      capture_output=True, text=True)

            self.assertEqual(run("validate").returncode, 0)
            listed = run("status --json")
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertIn("g", json.loads(listed.stdout)["deprecated_blocks"])
            self.assertEqual(run("operator --action undrain").returncode, 0)
            after = json.loads((state / "breaker.json").read_text())
            self.assertEqual(after.get("deprecated_blocks") or {}, {})


class SupervisorTests(unittest.TestCase):
    def complete_fake_vms(self, logs, capped=False, runner_status=0, goldens=None,
                          floor_logs=None, authenticated=True, expected_messages=()):
        root = HERE.parent
        supervisor = (root / "providers/tart-linux/runner.sh").read_text()
        helpers = supervisor[supervisor.index("note(){"):supervisor.index("# shellcheck source=providers/common/vm-lease.lib.sh")]
        cleanup = supervisor[supervisor.index("discard_current_linux_vm(){"):supervisor.index("handle_linux_runner_signal(){")]
        log_setup_start = supervisor.index('  local runner_log_target=')
        log_setup = supervisor[log_setup_start:supervisor.index("  # Write the JIT config", log_setup_start)]
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            for index, text in enumerate(logs):
                logdir = scratch / str(index)
                logdir.mkdir()
                if goldens and goldens[index]:
                    (logdir / "golden").write_text(goldens[index])
                if floor_logs and floor_logs[index]:
                    (logdir / "golden-checks.log").write_text(floor_logs[index])
                if text is not None:
                    (logdir / ("fixture.log" if capped else "runner-output.log")).write_text(text)
            (scratch / "breaker").mkdir()
            initial = '{"state": "closed", "streak": [], "deprecated_blocks": {}, "deprecated_streak": []}'
            (scratch / "breaker/breaker.json").write_text(initial)
            setup = "open_runner_output(){\n" + log_setup + "}\n"
            script = r"""
source "$TARTCI_ROOT/providers/tart-linux/lane-isolation.lib.sh"
tartci_pool_lock_release(){ :; }
tart(){ :; }
for logdir in "$@"; do
    GOLDEN="stale-test-golden"
    if [ -f "$logdir/golden" ]; then GOLDEN="$(cat "$logdir/golden")"; fi
    CURRENT_VM="fake-vm-${logdir##*/}"
    CURRENT_VM_LOGDIR="$logdir"
    CURRENT_VM_OWNED=1
    CURRENT_CLEANED_UP=0 CURRENT_BREAKER_RECORDED=0
    CURRENT_GUEST_AUTHENTICATED="$TEST_AUTHENTICATED"
    CURRENT_RUNNER_PID="" CURRENT_RPID="" CURRENT_LOG_WRITER_PID=""
    CURRENT_LEASE_ACTIVE=0 CURRENT_STATE_DIR="" CURRENT_JIT_REGISTERED=0
    if [ -n "$MAX_LOG_BYTES" ]; then
        open_runner_output
        (cat "$logdir/fixture.log"; exit "$RUNNER_STATUS") >&8 2>&1 8>&- &
        CURRENT_RUNNER_PID=$!
        exec 8>&-
        wait "$CURRENT_RUNNER_PID" || true
    fi
    if [ -f "$logdir/golden-checks.log" ]; then
        vm="$CURRENT_VM"
        if grep -q '^TARTCI_GOLDEN_CHECK RUNNER_BELOW_FLOOR ' "$logdir/golden-checks.log"; then
$FLOOR_BLOCK
        else
$FLOOR_PASS_BLOCK
        fi
    fi
    discard_current_linux_vm
    discard_current_linux_vm
done
"""
            f_start = supervisor.index('      below_floor="$(sed')
            f_end = supervisor.index("\n      fi\n", f_start) + len("\n      fi\n")
            success_log = '    prefix_guest_log "$logdir/golden-checks.log"\n'
            pass_start = supervisor.index(success_log, f_end) + len(success_log)
            pass_end = supervisor.index("\n  fi", pass_start - 1)
            script = script.replace("$FLOOR_PASS_BLOCK", supervisor[pass_start:pass_end] or ":")
            script = script.replace("$FLOOR_BLOCK", supervisor[f_start:f_end])
            done = subprocess.run(
                ["bash", "-euc", helpers + cleanup + setup + script, "fake-supervisor",
                 *(str(scratch / str(index)) for index in range(len(logs)))],
                env={**os.environ, "TARTCI_ROOT": str(root), "GOLDEN": "stale-test-golden",
                     "TARTCI_ACTIONS_RUNNER_VERSION": "2.338.2", "TARTCI_LINUX_MIN_RUNNER_VERSION": "2.338.2", "TARTCI_RUNNER_BREAKER": "1",
                     "TARTCI_RUNNER_BREAKER_K": "3", "TARTCI_HOST_MODE_FILE": str(scratch / "mode"),
                     "LINUX_RUNNER_BREAKER_DIR": str(scratch / "breaker"),
                     "LINUX_RUNNER_BREAKER_SCRIPT": str(HERE / "runner_breaker.py"),
                     "TARTCI_INCIDENTS_FILE": str(scratch / "incidents.jsonl"),
                     "MAX_LOG_BYTES": "4096" if capped else "", "RUNNER_STATUS": str(runner_status),
                     "TEST_AUTHENTICATED": "1" if authenticated else "0"},
                text=True, capture_output=True, timeout=15,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            for message in expected_messages:
                self.assertIn(message, done.stderr)
            if not authenticated:
                self.assertEqual((scratch / "breaker/breaker.json").read_text(), initial)
            state = json.loads((scratch / "breaker/breaker.json").read_text())
            incidents = scratch / "incidents.jsonl"
            return state, [json.loads(line) for line in incidents.read_text().splitlines()] if incidents.exists() else []

    def test_incident_record_stays_one_valid_json_line_for_hostile_values(self):
        # Every interpolated field (kind, detail, lane id) is sanitised, so a
        # quote, backslash, newline or other control byte cannot split or break
        # the JSONL record.
        source = (HERE.parent / "providers/tart-linux/runner.sh").read_text()
        helpers = source[source.index("note(){"):source.index("linux_runner_breaker_call(){")]
        with tempfile.TemporaryDirectory() as tmp:
            incidents = Path(tmp) / "incidents.jsonl"
            done = subprocess.run(
                ["bash", "-euc", helpers + 'tartci_record_incident "$KIND" "$DETAIL"'],
                env={**os.environ, "TARTCI_INCIDENTS_FILE": str(incidents),
                     "KIND": 'k"\\\n', "DETAIL": 'golden="g"\\x\nversion=1\t2\r\x1b[0m\x7f',
                     "TARTCI_QUEUE_LANE_ID": 'lane\n"x"'},
                text=True, capture_output=True, timeout=15)
            self.assertEqual(done.returncode, 0, done.stderr)
            lines = incidents.read_text().splitlines()
            self.assertEqual(len(lines), 1, lines)
            record = json.loads(lines[0])
            self.assertEqual(record["incident"], "k'' ")
            self.assertEqual(record["detail"], "golden='g''x version=1 2  [0m ")
            self.assertEqual(record["runner"], "lane 'x'")
            for value in record.values():
                self.assertFalse(any(ord(c) < 32 or ord(c) == 127 for c in value), value)

    def test_a_refusal_is_recorded_once_across_repeated_cleanup(self):
        # The harness runs discard_current_linux_vm twice per VM, as the EXIT
        # trap does after the normal path: two refusals stay two observations.
        state, incidents = self.complete_fake_vms([REFUSAL] * 2)
        self.assertEqual(len(state["deprecated_streak"]), 2)
        self.assertEqual(state["deprecated_blocks"], {})
        self.assertEqual(incidents, [])

    def test_unauthenticated_retirement_and_floor_leave_state_unchanged(self):
        for floor in (None, ["TARTCI_GOLDEN_CHECK RUNNER_BELOW_FLOOR version=2.336.0\n"] * 3):
            state, incidents = self.complete_fake_vms(
                [REFUSAL] * 3, floor_logs=floor, authenticated=False)
            self.assertEqual(state["deprecated_blocks"], {})
            self.assertEqual([i["incident"] for i in incidents],
                             ["runner_retirement_unauthenticated"] * 3)
        # Execute the actual receipt branch: even a zero-exit wrapper must fail.
        source = (HERE.parent / "providers/tart-linux/runner.sh").read_text()
        start = source.index('  retired_version="$(linux_runner_retired_version')
        end = source.index('  elif [ "$run_status"', start)
        script = ("linux_runner_retired_version(){ echo 2.336.0; }; "
                  "runtime_emit_complete(){ echo receipt:$1:$2:$3; }; "
                  "attempt(){ local logdir=x vm=x;\n" + source[start:end] + "\nfi\n}; attempt")
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("receipt:fail:runner_nonzero:1", proc.stdout)

    def test_per_boot_pin_match_records_but_mismatch_and_next_boot_do_not(self):
        # Transport double only: no sockets, SSH server, real keys or VMs.
        source = (HERE.parent / "providers/tart-linux/runner.sh").read_text()
        helpers = source[source.index("note(){"):source.index("# shellcheck source=providers/common/vm-lease.lib.sh")]
        pin = source[source.index("isolated_pin_guest_host_key(){"):source.index("SMOKE=0")]
        start = source.index('  if [ "${TARTCI_LINUX_ISOLATED_LANE:-0}" = 1 ]; then', source.index("run_one(){"))
        end = source.index('  t_booted="$(now_epoch)"', start)
        boot = source[start:end]
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            for name in ("pin", "peer"):
                subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                                "-f", str(scratch / name)], check=True)
            script = r"""
source "$TARTCI_ROOT/providers/tart-linux/lane-isolation.lib.sh"
SSH_BASE_OPTS=(-F /dev/null) SSH_DENY_OPTS=()
tart(){
    if [ "${3:-}" = cat ]; then cat "$TEST_ROOT/pin.pub"; fi
}
sleep(){ :; }
seq(){ echo 1; }
ssh(){
    # Model host verification using the generated peer key and the exact
    # options constructed by the production pin helper.
    local args="$*" key peer
    [[ "$args" == *"StrictHostKeyChecking=yes"* ]] || return 99
    [[ "$args" == *"UserKnownHostsFile=$TEST_ROOT/known_hosts"* ]] || return 99
    key="$(awk '{print $3}' "$TEST_ROOT/known_hosts")"
    peer="$(awk '{print $2}' "$TEST_ROOT/$PEER.pub")"
    [ "$key" = "$peer" ] || { echo 'Host key verification failed' >&2; return 255; }
}
discard_current_linux_vm(){
    linux_runner_breaker_record_outcome "$vm" 2.336.0 "$GOLDEN" || true
}
runtime_emit_complete(){ echo "receipt:$1:$2:$3"; }
attempt(){
    local vm=fake logdir="$TEST_ROOT" ip=unused i=1
    CURRENT_GUEST_AUTHENTICATED=0
""" + boot + r"""
    linux_runner_breaker_record_outcome "$vm" 2.336.0 "$GOLDEN" || true
}
for i in 1 2 3; do attempt || exit $?; done
"""
            env = {**os.environ, "TARTCI_ROOT": str(HERE.parent), "TEST_ROOT": tmp,
                   "GOLDEN": "g", "TARTCI_LINUX_ISOLATED_LANE": "1",
                   "SSH_KEY_PRIV": str(scratch / "peer"), "VM_USER": "test",
                   "LINUX_RUNNER_BREAKER_SCRIPT": str(HERE / "runner_breaker.py"),
                   "LINUX_RUNNER_BREAKER_DIR": str(scratch / "breaker"),
                   "TARTCI_INCIDENTS_FILE": str(scratch / "incidents"),
                   "TARTCI_RUNNER_BREAKER": "1", "TARTCI_RUNNER_BREAKER_K": "3"}
            matched = subprocess.run(["bash", "-euc", helpers + pin + script],
                                     env={**env, "PEER": "pin"}, capture_output=True, text=True)
            self.assertEqual(matched.returncode, 0, matched.stderr)
            state = scratch / "breaker/breaker.json"
            before = state.read_bytes()
            self.assertIn("g", json.loads(before)["deprecated_blocks"])
            (scratch / "incidents").write_text("")
            mismatch = subprocess.run(["bash", "-euc", helpers + pin + script],
                                      env={**env, "PEER": "peer"}, capture_output=True, text=True)
            self.assertEqual(mismatch.returncode, 1, mismatch.stderr)
            self.assertIn("receipt:fail:ssh_failed:1", mismatch.stdout)
            self.assertEqual(state.read_bytes(), before)
            self.assertIn("guest_identity_unverified", (scratch / "incidents").read_text())
            self.assertIn("runner_retirement_unauthenticated", (scratch / "incidents").read_text())
            # Production resets identity before checking admission on every boot,
            # and during cleanup, so a previous pin cannot authorize the next VM.
            run = source[source.index("run_one(){"):]
            self.assertLess(run.index("CURRENT_GUEST_AUTHENTICATED=0"),
                            run.index("linux_runner_breaker_check"))
            cleanup = source[source.index("discard_current_linux_vm(){"):source.index("handle_linux_runner_signal(){")]
            self.assertIn("CURRENT_GUEST_AUTHENTICATED=0", cleanup)

    def test_unexpected_breaker_process_failure_holds_linux_boot(self):
        source = (HERE.parent / "providers/tart-linux/runner.sh").read_text()
        helpers = source[source.index("linux_runner_floor_key(){"):source.index("linux_runner_retired_version(){")]
        script = "note(){ echo \"$*\" >&2; }; linux_runner_breaker_call(){ return 1; }; GOLDEN=g\n"
        out = subprocess.run(["bash", "-c", script + helpers + "linux_runner_breaker_check"],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 75, out.stderr)
        self.assertIn("lookup failed unexpectedly (rc=1)", out.stderr)

    def linux_admission(self, scratch, *, checks="fleet-ci", next_state=None, fail_replace=False, smoke=False):
        source = (HERE.parent / "providers/tart-linux/runner.sh").read_text()
        helpers = source[source.index("linux_runner_floor_key(){"):source.index("linux_runner_retired_version(){")]
        script = r"""
set -euo pipefail
note(){ echo "$*" >&2; }
GOLDEN=g
TARTCI_LINUX_MIN_RUNNER_VERSION=2.338.2
source "$LANE_CONFIG"
tartci_linux_lane_config_problems self-hosted,Linux "" ""
linux_runner_breaker_call(){
    if [ "$1" = check ] && [ -f "$NEXT_STATE" ]; then
        cp "$NEXT_STATE" "$TARTCI_RUNNER_BREAKER_DIR/breaker.json" || return
    fi
    if [ "$1" = check ] && [ "$FAIL_REPLACE" = 1 ]; then
        "$PYTHON" - "$BREAKER" "$@" <<'PY'
import errno
import runpy
import sys
from unittest import mock

sys.argv.pop(0)
with mock.patch("os.replace", side_effect=OSError(errno.ENOSPC, "fixture disk full")):
    runpy.run_path(sys.argv[0], run_name="__main__")
PY
    else
        "$PYTHON" "$BREAKER" "$@"
    fi
}
"""
        replacement = scratch / "next-state"
        if next_state is not None:
            replacement.write_bytes(next_state)
        env = {
            "HOME": str(scratch), "PATH": os.environ["PATH"], "PYTHON": sys.executable,
            "LANE_CONFIG": str(HERE.parent / "providers/tart-linux/lane-isolation.lib.sh"),
            "TARTCI_RUNNER_BREAKER": "1", "TARTCI_LINUX_GOLDEN_CHECKS": checks,
            "TARTCI_RUNNER_BREAKER_DIR": str(scratch), "LINUX_RUNNER_BREAKER_DIR": str(scratch),
            "BREAKER": str(HERE / "runner_breaker.py"), "NEXT_STATE": str(replacement),
            "FAIL_REPLACE": str(int(fail_replace)), "SMOKE": str(int(smoke)),
        }
        return subprocess.run(["bash", "-c", script + helpers + "linux_runner_breaker_check"],
                              env=env, capture_output=True, text=True)

    def test_a_floor_block_recorded_after_the_read_only_lookup_holds_linux_boot(self):
        blocked = b'{"state":"closed","streak":[],"deprecated_blocks":{"g#floor-2.338.2":{"version":"2.338.2","at":"2026-12-09T00:00:00Z"}}}'
        with tempfile.TemporaryDirectory() as tmp:
            out = self.linux_admission(Path(tmp), next_state=blocked)
            self.assertEqual(out.returncode, 75, out.stderr)
            self.assertIn("breaker is holding the Linux lane", out.stderr)

    def test_locked_write_failure_does_not_let_a_linux_lane_boot(self):
        blocked = b'{"state":"closed","streak":[],"deprecated_blocks":{"g":{"version":"2.338.2","at":"2026-12-09T00:00:00Z"}}}'
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            out = self.linux_admission(scratch, next_state=blocked, fail_replace=True)
            self.assertEqual(out.returncode, 75, out.stderr)
            self.assertIn("did not return a usable decision", out.stderr)
            self.assertEqual((scratch / "breaker.json").read_bytes(), blocked)

    def test_locked_write_failure_holds_an_unblocked_linux_lane(self):
        unblocked = b'{"state":"closed","streak":[],"deprecated_blocks":{}}'
        with tempfile.TemporaryDirectory() as tmp:
            allowed = self.linux_admission(Path(tmp), next_state=unblocked)
            self.assertEqual(allowed.returncode, 0, allowed.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            held = self.linux_admission(scratch, next_state=unblocked, fail_replace=True)
            self.assertEqual(held.returncode, 75, held.stderr)
            self.assertIn("did not return a usable decision", held.stderr)
            self.assertEqual((scratch / "breaker.json").read_bytes(), unblocked)

    def test_locked_parse_failure_holds_linux_and_preserves_invalid_bytes(self):
        nested = b"[" * 2000 + b"0"
        wrong_shapes = (b'{"state":"closed","deprecated_blocks":[]}', b'{"state":"closed","deprecated_blocks":null}',
                        b'{"state":"bogus","deprecated_blocks":{"g":{}}}', b'{"deprecated_blocks":{"g":{}}}',
                        b'["g"]', b'{"state":"closed","streak":{}}',
                        b'{"state":"closed","deprecated_streak":["g"]}')
        for raw in (b"{not json", b"\xff\xfe", nested, b'{"state":"closed","extra":NaN}', *wrong_shapes):
            with self.subTest(raw=raw[:60]), tempfile.TemporaryDirectory() as tmp:
                scratch = Path(tmp)
                out = self.linux_admission(scratch, next_state=raw)
                self.assertEqual(out.returncode, 75, out.stderr)
                self.assertEqual((scratch / "breaker.json").read_bytes(), raw)

    def test_floor_block_applies_only_when_golden_checks_are_configured(self):
        floor = b'{"state":"closed","streak":[],"deprecated_blocks":{"g#floor-2.338.2":{"version":"2.338.2","at":"2026-12-09T00:00:00Z"}}}'
        retired = b'{"state":"closed","streak":[],"deprecated_blocks":{"g":{"version":"2.338.2","at":"2026-12-09T00:00:00Z"}}}'
        # Exercise floor selection in the read-only lookup and under the lock.
        for after_lookup in (False, True):
            for checks, state, expected in (("", floor, 0), ("fleet-ci", floor, 75), ("", retired, 75)):
                with self.subTest(after_lookup=after_lookup, checks=checks, state=state):
                    with tempfile.TemporaryDirectory() as tmp:
                        scratch = Path(tmp)
                        if not after_lookup:
                            (scratch / "breaker.json").write_bytes(state)
                        out = self.linux_admission(scratch, checks=checks,
                                                   next_state=state if after_lookup else None)
                        self.assertEqual(out.returncode, expected, out.stderr)

    def test_linux_smoke_admission_leaves_breaker_state_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            state = scratch / "breaker.json"
            state.write_bytes(b"{not json")
            out = self.linux_admission(scratch, smoke=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(state.read_bytes(), b"{not json")
            self.assertFalse((scratch / "breaker.lock").exists())

    def test_stale_log_removal_failure_stops_even_in_or_list(self):
        provider = HERE.parent / "providers/tart-linux"
        source = (provider / "runner.sh").read_text()
        start = source.index("run_one(){")
        end = source.index('  state_dir="$(tartci_provider_state_dir', start)
        script = """
source "$1" || exit 1
tart(){
  [ "$*" = 'run --help' ] || return 99
  printf '%s\\n' '  --no-graphics' '  --no-audio'
}
note(){ echo "$*" >&2; }
now_epoch(){ echo 1; }
linux_runner_breaker_check(){ return 0; }
tartci_pool_lock_absent(){ return 0; }
tartci_check_disk_floor_observed(){ return 0; }
tartci_prepare_and_check_disk_root_observed(){ return 0; }
rm(){ return 1; }
TART_HOME=x LOGROOT=x CACHE_ROOT=x
""" + source[start:end] + '\necho ALLOCATED\n}\nrun_one 1 || exit $?'
        proc = subprocess.run(["bash", "-c", script, "test", str(provider / "lane-isolation.lib.sh")],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertNotIn("ALLOCATED", proc.stdout)
        self.assertIn("stale listener log could not be cleared", proc.stderr)

    def test_listener_activity_breaks_the_deprecated_streak(self):
        for ordinary in ("Listening for Jobs\nrunner exited with an ordinary failure\n",
                         "Running job: build\n"):
            with self.subTest(ordinary=ordinary):
                state, incidents = self.complete_fake_vms([REFUSAL, REFUSAL, ordinary, REFUSAL])
                self.assertEqual(state["state"], "closed")
                self.assertEqual([row["vm"] for row in state["deprecated_streak"]], ["fake-vm-3"])
                self.assertEqual(incidents, [])
        state, incidents = self.complete_fake_vms([REFUSAL] * 3)
        self.assertIn("stale-test-golden", state["deprecated_blocks"])
        self.assertEqual(len(incidents), 1)

    def test_marker_text_inside_job_output_does_not_clear_the_streak(self):
        # A job can print the listener's words; only the listener's own lines count.
        for forged in ("step output: Listening for Jobs\n",
                       "  echo 'Running job: x' printed by a step\n",
                       "build log says Running job: build\n"):
            with self.subTest(forged=forged):
                state, incidents = self.complete_fake_vms([REFUSAL, REFUSAL, forged, REFUSAL])
                self.assertIn("stale-test-golden", state["deprecated_blocks"])
                self.assertEqual(len(incidents), 1)

    def test_retired_runner_is_a_failed_receipt_and_smoke_never_touches_the_breaker(self):
        text = (HERE.parent / "providers/tart-linux/runner.sh").read_text()
        receipt = text[text.index("retired_version=\"$(linux_runner_retired_version"):]
        self.assertLess(receipt.index("runner_nonzero 1"), receipt.index("runtime_emit_complete pass"))
        self.assertIn('[ "${SMOKE:-0}" = 1 ] && return 0', text)

    def test_blocked_is_read_only_and_distinguishes_unreadable_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "TARTCI_RUNNER_BREAKER_DIR": tmp}
            def rc(*args):
                return subprocess.run(["python3", str(HERE / "runner_breaker.py"), *args],
                                      env=env, capture_output=True, text=True).returncode
            self.assertEqual(rc("blocked", "--golden", "g"), 3)
            for at in range(3):
                rc("record", "--outcome", "runner_version_deprecated", "--lane", "l", "--vm", f"v{at}",
                   "--golden", "g", "--version", "2.336.0")
            os.chmod(tmp, 0o500)  # a state write would now fail
            try:
                self.assertEqual(rc("blocked", "--golden", "g"), 0)
                self.assertEqual(rc("blocked", "--golden", "other"), 3)
            finally:
                os.chmod(tmp, 0o700)
            (Path(tmp) / "breaker.json").write_text("{not json")
            self.assertEqual(rc("blocked", "--golden", "g"), 2)
            (Path(tmp) / "breaker.json").write_text(
                '{"state": "closed", "streak": [], "deprecated_blocks": []}')
            self.assertEqual(rc("blocked", "--golden", "g"), 2)
            (Path(tmp) / "breaker.json").write_bytes(b"\xff\xfe\x00")
            self.assertEqual(rc("blocked", "--golden", "g"), 2)

    def test_a_reused_log_dir_is_cleared_before_the_new_vm(self):
        text = (HERE.parent / "providers/tart-linux/runner.sh").read_text()
        self.assertLess(text.index('rm -f "$logdir/runner-output.log"'),
                        text.index('tart clone "$GOLDEN" "$vm"'))
        self.assertIn("unexpectedly (rc=$rc); holding the Linux lane", text)

    def test_refusal_shaped_job_output_is_not_a_refusal(self):
        job = ("2026-12-08 Running job: build\n" + REFUSAL)
        for _ in range(1):
            state, incidents = self.complete_fake_vms([job] * 4)
        self.assertEqual(state.get("deprecated_blocks"), {})
        self.assertEqual(incidents, [])
        genuine, incidents = self.complete_fake_vms([REFUSAL] * 3)
        self.assertIn("stale-test-golden", genuine["deprecated_blocks"])

    def test_below_floor_golden_trips_the_breaker_without_a_runner_log(self):
        check = "TARTCI_GOLDEN_CHECK FAIL actions runner 2.336.0 is older than 2.338.2\nTARTCI_GOLDEN_CHECK RUNNER_BELOW_FLOOR version=2.336.0\n"
        state, incidents = self.complete_fake_vms(
            [None] * 3, floor_logs=[check] * 3,
            expected_messages=(". Matching Linux boots are blocked.",
                               "See golden-checks.log and the Linux breaker inventory"))
        key = "stale-test-golden#floor-2.338.2"
        self.assertEqual(list(state["deprecated_blocks"]), [key])  # not the golden-wide key
        self.assertEqual(state["deprecated_blocks"][key]["version"], "2.336.0")
        self.assertEqual(incidents[0]["detail"], f"golden={key} version=2.336.0")

    def test_only_a_listening_runner_clears_a_retirement_streak(self):
        for attempt, blocked in ((None, True), ("runner exited with an ordinary failure\n", True),
                                 ("Listening for Jobs\n", False)):
            with self.subTest(attempt=attempt):
                state, _ = self.complete_fake_vms([REFUSAL, REFUSAL, attempt, REFUSAL])
                self.assertEqual("stale-test-golden" in state["deprecated_blocks"], blocked)

    def test_passing_golden_checks_clear_the_floor_streak_without_a_listener(self):
        below = "TARTCI_GOLDEN_CHECK RUNNER_BELOW_FLOOR version=2.336.0\n"
        passed = "TARTCI_GOLDEN_CHECK ok actions runner 2.338.2\n"
        state, _ = self.complete_fake_vms([None] * 5, floor_logs=[below, below, passed, below, below])
        self.assertEqual(state["deprecated_blocks"], {})

    def test_a_healthy_golden_does_not_mask_a_stale_one(self):
        state, incidents = self.complete_fake_vms(
            [REFUSAL, "ok\n", REFUSAL, "ok\n", REFUSAL],
            goldens=["stale", "healthy", "stale", "healthy", "stale"])
        self.assertEqual(list(state["deprecated_blocks"]), ["stale"])

    def test_incident_reports_the_version_carried_by_the_golden(self):
        for runner_status in (0, 1):
            with self.subTest(runner_status=runner_status):
                state, incidents = self.complete_fake_vms([REFUSAL] * 3, capped=True,
                                                          runner_status=runner_status)
                self.assertEqual(state["trips"][-1]["version"], "2.336.0")
                self.assertEqual(incidents[0]["incident"], "runner_version_deprecated")
                self.assertEqual(incidents[0]["detail"], "golden=stale-test-golden version=2.336.0")

    def test_supervisor_wording_matches_the_log_pattern(self):
        self.assertEqual(rv.find_deprecated(REFUSAL), "2.336.0")


if __name__ == "__main__":
    unittest.main()
