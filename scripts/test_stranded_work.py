from __future__ import annotations

import datetime
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import stranded_work as sw


class StrandedWorkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "--bare", str(self.remote)], check=True,
                       capture_output=True)
        seed = self.tmp / "seed"
        self.git("init", str(seed))
        self.git("-C", str(seed), "config", "user.email", "test@example.com")
        self.git("-C", str(seed), "config", "user.name", "Test")
        (seed / "README").write_text("base\n")
        self.git("-C", str(seed), "add", "README")
        self.git("-C", str(seed), "commit", "-m", "base")
        self.git("-C", str(seed), "branch", "-M", "main")
        self.git("-C", str(seed), "remote", "add", "origin", str(self.remote))
        self.git("-C", str(seed), "push", "-u", "origin", "main")
        self.lanes = self.tmp / "lanes"
        self.lanes.mkdir()

    @staticmethod
    def git(*args: str) -> None:
        subprocess.run(["git", *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def clone(self, name: str, branch: str) -> pathlib.Path:
        path = self.lanes / name
        self.git("clone", str(self.remote), str(path))
        self.git("-C", str(path), "config", "user.email", "test@example.com")
        self.git("-C", str(path), "config", "user.name", "Test")
        self.git("-C", str(path), "switch", "-c", branch)
        (path / f"{name}.txt").write_text("change\n")
        self.git("-C", str(path), "add", ".")
        self.git("-C", str(path), "commit", "-m", branch)
        return path

    def test_classes_and_missing_pr_client(self) -> None:
        unpushed = self.clone("unpushed", "feature/unpushed")
        pushed = self.clone("pushed", "feature/pushed")
        self.git("-C", str(pushed), "push", "-u", "origin", "feature/pushed")
        finished = self.clone("finished", "feature/finished")
        self.git("-C", str(finished), "push", "-u", "origin", "feature/finished")
        (finished / "exit").write_text("0\n")
        outside = self.clone("outside", "feature/outside")
        outside_root = self.tmp / "outside-root"
        outside.rename(outside_root)
        result = sw.scan({"roots": [self.lanes], "lanes_roots": [self.lanes],
                          "primary_repos": []}, pr_client=None)
        rows = {pathlib.Path(row["path"]).name: row for row in result["worktrees"]}
        self.assertEqual(rows[unpushed.name]["classification"], "unpushed-commits")
        self.assertEqual(rows[pushed.name]["classification"], "pr-unknown")
        self.assertEqual(rows[finished.name]["classification"], "pr-unknown")
        self.assertNotIn(outside_root.name, rows)
        self.assertIsNone(rows[pushed.name]["open_pr"])

    def fake_prs(self, branches, repo_name=None):
        def runner(command, **kwargs):
            if command[0] != "git":
                rows = [{"head": {"ref": b, "repo": {"full_name": repo_name or "x/y"}}}
                        for b in branches]
                return subprocess.CompletedProcess(command, 0, json.dumps(rows), "")
            return subprocess.run(command, **kwargs)
        return runner

    def test_open_pr_and_missing_pr_are_told_apart(self) -> None:
        covered = self.clone("covered", "feature/covered")
        self.git("-C", str(covered), "push", "-u", "origin", "feature/covered")
        bare = self.clone("bare", "feature/bare")
        self.git("-C", str(bare), "push", "-u", "origin", "feature/bare")
        finished = self.clone("done", "feature/done")
        self.git("-C", str(finished), "push", "-u", "origin", "feature/done")
        (finished / "exit").write_text("0\n")
        self.git("-C", str(covered), "remote", "set-url", "origin", "git@github.com:x/y.git")
        self.git("-C", str(bare), "remote", "set-url", "origin", "git@github.com:x/y.git")
        self.git("-C", str(finished), "remote", "set-url", "origin", "git@github.com:x/y.git")
        result = sw.scan({"roots": [self.lanes], "lanes_roots": [self.lanes], "primary_repos": []},
                         pr_client=["fake"], runner=self.fake_prs(["feature/covered"]))
        rows = {pathlib.Path(r["path"]).name: r for r in result["worktrees"]}
        self.assertEqual(rows["covered"]["classification"], "ok")
        self.assertEqual(rows["bare"]["classification"], "pushed-no-PR")
        self.assertEqual(rows["done"]["classification"], "finished-lane-no-PR")

    def test_a_pr_from_another_repository_does_not_count(self) -> None:
        lane = self.clone("fork", "feature/fork")
        self.git("-C", str(lane), "push", "-u", "origin", "feature/fork")
        self.git("-C", str(lane), "remote", "set-url", "origin", "git@github.com:x/y.git")
        result = sw.scan({"roots": [self.lanes], "lanes_roots": [self.lanes], "primary_repos": []},
                         pr_client=["fake"], runner=self.fake_prs(["feature/fork"], "someone/y"))
        self.assertEqual(result["worktrees"][0]["classification"], "pushed-no-PR")

    def test_commits_made_after_the_last_push_are_unpushed(self) -> None:
        lane = self.clone("again", "feature/again")
        self.git("-C", str(lane), "push", "-u", "origin", "feature/again")
        (lane / "more.txt").write_text("more\n")
        self.git("-C", str(lane), "add", ".")
        self.git("-C", str(lane), "commit", "-m", "more")
        result = sw.scan({"roots": [self.lanes], "lanes_roots": [self.lanes], "primary_repos": []})
        row = result["worktrees"][0]
        self.assertEqual(row["classification"], "unpushed-commits")
        self.assertEqual(row["unpushed_commits"], 1)

    def test_unreadable_main_is_unknown_never_ok(self) -> None:
        lane = self.clone("nomain", "feature/nomain")
        self.git("-C", str(lane), "update-ref", "-d", "refs/remotes/origin/main")
        self.git("-C", str(lane), "push", "-u", "origin", "feature/nomain")
        result = sw.scan({"roots": [self.lanes], "lanes_roots": [self.lanes], "primary_repos": []})
        self.assertEqual(result["worktrees"][0]["classification"], "unknown")

    def detach(self, lane: pathlib.Path, url: str = "git@github.com:x/y.git") -> None:
        self.git("-C", str(lane), "remote", "set-url", "origin", url)
        self.git("-C", str(lane), "checkout", "--detach")

    def scan_lanes(self, **kwargs):
        return sw.scan({"roots": [self.lanes], "lanes_roots": [self.lanes], "primary_repos": []},
                       **kwargs)

    def test_a_detached_checkout_of_a_pushed_branch_without_a_pr_is_stranded(self) -> None:
        lane = self.clone("det", "feature/det")
        self.git("-C", str(lane), "push", "-u", "origin", "feature/det")
        self.detach(lane)
        row = self.scan_lanes(pr_client=["fake"], runner=self.fake_prs([]))["worktrees"][0]
        self.assertEqual(row["classification"], "pushed-no-PR")
        self.assertEqual(row["remote_ref"], "origin/feature/det")

    def test_a_detached_checkout_covered_by_an_open_pr_is_ok(self) -> None:
        # Control: the same detached shape, with the branch's PR open.
        lane = self.clone("detpr", "feature/detpr")
        self.git("-C", str(lane), "push", "-u", "origin", "feature/detpr")
        self.detach(lane)
        row = self.scan_lanes(pr_client=["fake"],
                              runner=self.fake_prs(["feature/detpr"]))["worktrees"][0]
        self.assertEqual(row["classification"], "ok")
        self.assertIs(row["open_pr"], True)

    def test_a_detached_checkout_with_an_unreadable_pr_list_is_pr_unknown(self) -> None:
        lane = self.clone("detunk", "feature/detunk")
        self.git("-C", str(lane), "push", "-u", "origin", "feature/detunk")
        self.detach(lane)
        row = self.scan_lanes(pr_client=None)["worktrees"][0]
        self.assertEqual(row["classification"], "pr-unknown")

    def test_a_detached_checkout_known_only_to_another_remote_is_unknown(self) -> None:
        lane = self.clone("detfork", "feature/detfork")
        other = self.tmp / "other.git"
        self.git("init", "--bare", str(other))
        self.git("-C", str(lane), "remote", "add", "fork", str(other))
        self.git("-C", str(lane), "push", "fork", "feature/detfork")
        self.git("-C", str(lane), "fetch", "fork")
        self.detach(lane)
        row = self.scan_lanes(pr_client=["fake"], runner=self.fake_prs([]))["worktrees"][0]
        self.assertEqual(row["classification"], "unknown")

    def test_a_primary_repository_that_cannot_be_listed_is_unknown_never_absent(self) -> None:
        primary = self.clone("prim", "feature/prim")
        real = subprocess.run

        def broken(command, **kwargs):
            if "worktree" in command:
                return subprocess.CompletedProcess(command, 128, "", "fatal: not a git repository")
            return real(command, **kwargs)
        result = sw.scan({"roots": [self.tmp], "lanes_roots": [], "primary_repos": [primary]},
                         runner=broken)
        self.assertEqual([r["classification"] for r in result["worktrees"]], ["unknown"])
        self.assertEqual(result["counts"]["unknown"], 1)
        # Control: the same primary lists normally when git works.
        ok = sw.scan({"roots": [self.tmp], "lanes_roots": [], "primary_repos": [primary]})
        self.assertEqual({pathlib.Path(r["path"]).name for r in ok["worktrees"]}, {"prim"})

    def test_a_configured_primary_that_is_not_a_directory_is_unknown(self) -> None:
        result = sw.scan({"roots": [self.tmp], "lanes_roots": [],
                          "primary_repos": [self.tmp / "gone"]})
        self.assertEqual(result["worktrees"][0]["classification"], "unknown")

    def test_an_unreadable_unpushed_count_is_unknown_never_zero(self) -> None:
        self.clone("rl", "feature/rl")
        real = subprocess.run

        def broken(command, **kwargs):
            if "--not" in command:
                return subprocess.CompletedProcess(command, 128, "", "fatal")
            return real(command, **kwargs)
        row = self.scan_lanes(runner=broken)["worktrees"][0]
        self.assertEqual(row["classification"], "unknown")

    def test_a_branch_held_only_by_another_remote_is_unknown_never_ok(self) -> None:
        lane = self.clone("forked", "feature/forked")
        other = self.tmp / "fork.git"
        self.git("init", "--bare", str(other))
        self.git("-C", str(lane), "remote", "add", "fork", str(other))
        self.git("-C", str(lane), "push", "fork", "feature/forked")
        self.git("-C", str(lane), "fetch", "fork")
        row = self.scan_lanes(pr_client=["fake"], runner=self.fake_prs([]))["worktrees"][0]
        self.assertEqual(row["unpushed_commits"], 0)
        self.assertEqual(row["classification"], "unknown")

    def test_a_branch_held_by_another_origin_branch_is_unknown(self) -> None:
        lane = self.clone("renamed", "feature/renamed")
        self.git("-C", str(lane), "push", "origin", "feature/renamed:refs/heads/feature/other")
        self.git("-C", str(lane), "fetch", "origin")
        row = self.scan_lanes(pr_client=["fake"], runner=self.fake_prs([]))["worktrees"][0]
        self.assertEqual(row["classification"], "unknown")

    def test_an_unpushed_branch_with_no_remote_stays_unpushed(self) -> None:
        # Control: the no-remote case is still an unpushed-commits finding.
        self.clone("local", "feature/local")
        row = self.scan_lanes()["worktrees"][0]
        self.assertEqual(row["classification"], "unpushed-commits")

    def test_an_unreadable_ahead_count_is_unknown_never_current(self) -> None:
        lane = self.clone("count", "feature/count")
        self.git("-C", str(lane), "push", "-u", "origin", "feature/count")
        real = subprocess.run

        def broken(command, **kwargs):
            if "rev-list" in command and "--not" not in command:
                return subprocess.CompletedProcess(command, 128, "", "fatal")
            return real(command, **kwargs)
        row = self.scan_lanes(runner=broken)["worktrees"][0]
        self.assertEqual(row["classification"], "unknown")
        # Control: the same checkout with working git is a real finding.
        ok = self.scan_lanes()["worktrees"][0]
        self.assertEqual(ok["classification"], "pr-unknown")

    def test_primary_repo_worktrees_are_scanned(self) -> None:
        primary = self.clone("primary", "feature/primary")
        extra = self.tmp / "extra-wt"
        self.git("-C", str(primary), "worktree", "add", "-b", "feature/extra", str(extra))
        result = sw.scan({"roots": [self.tmp], "lanes_roots": [], "primary_repos": [primary]})
        names = {pathlib.Path(r["path"]).name for r in result["worktrees"]}
        self.assertEqual(names, {"primary", "extra-wt"})

    def test_no_configured_roots_reports_unconfigured(self) -> None:
        result = sw.scan({"roots": [], "lanes_roots": [], "primary_repos": []})
        self.assertFalse(result["configured"])
        self.assertIn("unconfigured", sw.summary(result))

    def test_pr_client_follows_the_repository_owner(self) -> None:
        self.assertEqual(sw._pr_client("Generous-Corp/pulp", None), ["ghread", "api"])
        self.assertEqual(sw._pr_client("danielraffel/tartci", None), ["ghapp", "api"])
        self.assertEqual(sw._pr_client("a/b", ["x"]), ["x"])

    def test_configured_roots_only_and_scan_does_not_write(self) -> None:
        ignored = self.clone("ignored", "feature/ignored")
        before = self.git_output("-C", str(ignored), "status", "--porcelain")
        result = sw.scan({"roots": [self.tmp / "other"], "lanes_roots": [self.lanes],
                          "primary_repos": []}, pr_client=[])
        self.assertEqual(result["worktrees"], [])
        self.assertEqual(before, self.git_output("-C", str(ignored), "status", "--porcelain"))
        index = ignored / ".git" / "index"
        stamp = index.stat().st_mtime_ns
        sw.scan({"roots": [self.lanes], "lanes_roots": [self.lanes], "primary_repos": []})
        self.assertEqual(stamp, index.stat().st_mtime_ns)

    @staticmethod
    def git_output(*args: str) -> str:
        return subprocess.run(["git", *args], check=True, text=True,
                              stdout=subprocess.PIPE).stdout

    def test_idle_is_measured_from_the_commits_own_utc_offset(self) -> None:
        # 25h old, written in a +14:00 offset: reading the wall-clock digits as
        # local time makes it look ~11h old on a UTC host, so the idle checkout
        # was missed.
        lane = self.clone("old", "feature/old")
        old = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=25)
        stamp = old.astimezone(datetime.timezone(datetime.timedelta(hours=14))).isoformat()
        env = dict(os.environ, GIT_COMMITTER_DATE=stamp, GIT_AUTHOR_DATE=stamp)
        subprocess.run(["git", "-C", str(lane), "commit", "--amend", "--no-edit", "--date", stamp],
                       check=True, capture_output=True, env=env)
        self.git("-C", str(lane), "push", "-u", "origin", "feature/old")
        self.git("-C", str(lane), "remote", "set-url", "origin", "git@github.com:x/y.git")
        (lane / "scratch.txt").write_text("wip\n")
        result = sw.scan({"roots": [self.lanes], "lanes_roots": [self.lanes], "primary_repos": []},
                         pr_client=["fake"], runner=self.fake_prs(["feature/old"]))
        self.assertEqual(result["worktrees"][0]["classification"], "dirty-idle")

    def test_a_disabled_profile_section_is_unconfigured(self) -> None:
        profile = self.tmp / "profile.toml"
        profile.write_text(f'[stranded_work]\nenabled = false\nroots = ["{self.lanes}"]\n')
        if sw.tomllib is None:
            self.skipTest("needs tomllib")
        saved = os.environ.get("TARTCI_STRANDED_WORK_ROOTS")
        os.environ["TARTCI_STRANDED_WORK_ROOTS"] = str(self.lanes)
        try:
            self.assertEqual(sw.configured_roots(profile)["roots"], [])
        finally:
            if saved is None:
                os.environ.pop("TARTCI_STRANDED_WORK_ROOTS")
            else:
                os.environ["TARTCI_STRANDED_WORK_ROOTS"] = saved


class InstallerShadowTests(unittest.TestCase):
    def test_a_label_loaded_from_another_plist_is_booted_out_and_reinstalled(self) -> None:
        root = pathlib.Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as td:
            td = pathlib.Path(td)
            agents = td / "agents"
            double = td / "launchctl-double"
            calls = td / "calls"
            loaded = td / "loaded"
            double.write_text(
                "#!/bin/sh\n"
                f"printf '%s\\n' \"$*\" >> '{calls}'\n"
                f"case \"$1\" in print) [ -f '{loaded}' ] && printf '\\tpath = %s\\n' \"$(cat '{loaded}')\" ;; "
                f"bootstrap) printf '%s' \"$3\" > '{loaded}' ;; bootout) rm -f '{loaded}' ;; esac\n")
            double.chmod(0o755)
            env = {**os.environ, "HOME": str(td / "home"), "TARTCI_AGENTS_DIR": str(agents),
                   "TARTCI_LAUNCHCTL_BIN": str(double)}
            (td / "home").mkdir()
            script = str(root / "scripts" / "install_stranded_work_agent.sh")
            run = lambda: subprocess.run(["bash", script, "--install"], check=True, env=env,
                                         capture_output=True)
            run()  # a clean install: the target file now matches the rendered plist
            loaded.write_text("/elsewhere/stranded-work.plist")  # launchd now holds another path
            calls.write_text("")
            run()
            log = calls.read_text()
            self.assertIn("bootout", log)
            self.assertEqual(loaded.read_text(),
                             str(agents / "com.danielraffel.tartci.stranded-work.plist"))
            self.assertEqual(log.count("bootstrap"), 1)
            calls.write_text("")
            run()  # converged now: left strictly alone
            self.assertNotIn("bootout", calls.read_text())


if __name__ == "__main__":
    unittest.main()
