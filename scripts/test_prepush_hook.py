"""Exercise the shared hook with temporary Git checkouts and a local remote."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


INSTALLER = Path(__file__).resolve().with_name("install-githooks.sh")


class PrePushHookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "checkout"
        self.repo.mkdir()
        self.remote = self.root / "remote.git"
        self.older = self.root / "older checkout"
        self.hook = self.repo / ".git/hooks/pre-push"
        local_vars = subprocess.check_output(
            ["git", "rev-parse", "--local-env-vars"], text=True
        ).splitlines()
        self.env = {key: value for key, value in os.environ.items() if key not in local_vars}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="TartCI Tests", GIT_COMMITTER_NAME="TartCI Tests",
                        GIT_AUTHOR_EMAIL="tartci@example.com",
                        GIT_COMMITTER_EMAIL="tartci@example.com")
        self.git("init", "-q", "--template=", "-b", "main")
        self.git("init", "-q", "--template=", "--bare", str(self.remote))
        self.git("config", "maintenance.auto", "false")
        self.git("config", "gc.auto", "0")
        self.git("remote", "add", "origin", str(self.remote))
        self.git("commit", "-qm", "older commit", "--allow-empty")
        self.git("worktree", "add", "-q", "--detach", str(self.older), "HEAD")
        scripts = self.repo / "scripts"
        scripts.mkdir()
        shutil.copy2(INSTALLER, scripts / INSTALLER.name)
        self.write_gate(0)
        self.git("add", "scripts")
        self.git("commit", "-qm", "add fast gate")
        self.git("push", "-q", "origin", "main", "main:refs/heads/obsolete")

    def command(self, *args, cwd=None, check=True):
        return subprocess.run(args, cwd=cwd or self.repo, env=self.env, check=check,
                              capture_output=True, text=True)

    def git(self, *args):
        return self.command("git", *args).stdout.strip()

    def install(self, cwd=None):
        return self.command("bash", "scripts/install-githooks.sh", cwd=cwd).stdout

    def write_gate(self, status):
        gate = self.repo / "scripts/prepush.sh"
        gate.write_text(f'#!/bin/sh\n[ "$#" -eq 0 ] || exit 2\nprintf "fast gate in %s\\n" "$PWD"\nexit {status}\n')
        gate.chmod(0o755)

    def push(self, refspec, cwd=None):
        return self.command("git", "push", "origin", refspec, cwd=cwd, check=False)

    def test_shared_hook_runs_in_linked_worktree_with_gate(self):
        linked = self.root / "linked checkout"
        self.git("worktree", "add", "-q", "--detach", str(linked), "HEAD")
        before = (self.repo / ".git/config").read_bytes()
        self.install(linked)
        self.assertEqual((self.repo / ".git/config").read_bytes(), before)
        self.assertTrue(os.access(self.hook, os.X_OK))
        self.assertEqual(self.command("git", "config", "--get", "core.hooksPath",
                                      cwd=linked, check=False).returncode, 1)

        result = self.push("HEAD:refs/heads/linked", cwd=linked)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"fast gate in {linked.resolve()}", result.stdout)

    def test_shared_hook_passes_in_older_worktree_without_gate(self):
        self.install()
        result = self.push("HEAD:refs/heads/older", cwd=self.older)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/older").split()[0],
                         self.git("-C", str(self.older), "rev-parse", "HEAD"))

    def test_existing_hooks_path_is_reported_without_changes(self):
        for value in (".custom-hooks", ".githooks", ""):
            with self.subTest(value=value):
                self.git("config", "core.hooksPath", value)
                before = (self.repo / ".git/config").read_bytes()
                self.assertIn(f'pre-push hook is inactive because core.hooksPath is set to "{value}"',
                              self.install())
                self.assertEqual((self.repo / ".git/config").read_bytes(), before)
                self.assertFalse(self.hook.parent.exists())

    def test_foreign_hook_is_preserved(self):
        self.hook.parent.mkdir()
        foreign = "#!/bin/sh\nexit 37\n"
        self.hook.write_text(foreign)
        self.hook.chmod(0o700)
        self.assertIn("keeping existing pre-push hook", self.install())
        self.assertEqual(self.hook.read_text(), foreign)
        self.assertEqual(self.hook.stat().st_mode & 0o777, 0o700)

    def test_managed_hook_is_replaced_on_rerun(self):
        self.install()
        installed = self.hook.read_text()
        self.hook.write_text(installed + "# obsolete\n")
        self.install()
        self.assertEqual(self.hook.read_text(), installed)

    def test_gate_failure_blocks_push(self):
        self.install()
        self.write_gate(37)
        result = self.push("HEAD:refs/heads/rejected")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"fast gate in {self.repo.resolve()}", result.stdout)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/rejected"), "")

    def test_deletion_skips_gate(self):
        self.install()
        self.write_gate(37)
        result = self.push(":obsolete")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("fast gate", result.stdout)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/obsolete"), "")

    def test_push_with_no_updates_skips_gate(self):
        self.install()
        self.write_gate(37)
        result = self.push("main")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("fast gate", result.stdout)


    def commit(self, name):
        (self.repo / name).write_text(name)
        self.git("add", name)
        self.git("commit", "-qm", name)

    def test_rebased_branch_push_is_refused(self):
        self.install()
        self.git("checkout", "-q", "-b", "topic")
        self.commit("one")
        self.assertEqual(self.push("topic").returncode, 0)
        published = self.git("ls-remote", "origin", "refs/heads/topic").split()[0]
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.commit("one-rewritten")
        for args in (("topic",), ("--force", "topic")):
            with self.subTest(args=args):
                result = self.command("git", "push", "origin", *args, check=False)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                if "--force" in args:
                    self.assertIn("next_action: git fetch origin && git merge origin/topic", result.stderr)
                self.assertEqual(self.git("ls-remote", "origin", "refs/heads/topic").split()[0], published)

    def test_merge_and_fast_forward_pushes_are_allowed(self):
        self.install()
        self.git("checkout", "-q", "-b", "topic")
        self.commit("one")
        self.assertEqual(self.push("topic").returncode, 0)
        self.git("checkout", "-q", "main")
        self.commit("main-two")
        self.git("checkout", "-q", "topic")
        self.git("merge", "-q", "--no-edit", "main")
        result = self.push("topic")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/topic").split()[0],
                         self.git("rev-parse", "topic"))

    def test_remote_head_missing_locally_is_refused(self):
        self.install()
        self.git("checkout", "-q", "-b", "topic")
        self.commit("one")
        self.assertEqual(self.push("topic").returncode, 0)
        self.git("checkout", "-q", "-b", "other", "main")
        self.commit("unrelated")
        self.git("update-ref", "-d", "refs/heads/topic")
        self.git("reflog", "expire", "--expire=now", "--all")
        self.git("prune", "--expire=now")
        result = self.command("git", "push", "--force", "origin", "other:topic", check=False)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("refusing to rewrite refs/heads/topic", result.stderr)

    def test_guard_applies_without_the_gate_script(self):
        self.install()
        older = lambda *a: self.command("git", *a, cwd=self.older)
        self.assertEqual(self.push("HEAD:refs/heads/older", cwd=self.older).returncode, 0)
        (self.older / "late").write_text("late")
        older("add", "late")
        older("commit", "-qm", "late")
        self.assertEqual(self.push("HEAD:refs/heads/older", cwd=self.older).returncode, 0)
        older("commit", "-q", "--amend", "-m", "late rewritten")
        result = self.command("git", "push", "--force", "origin", "HEAD:refs/heads/older",
                              cwd=self.older, check=False)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("refusing to rewrite", result.stderr)

    def test_tags_and_deletions_are_not_treated_as_rewrites(self):
        self.install()
        self.git("tag", "v1")
        self.assertEqual(self.command("git", "push", "origin", "v1", check=False).returncode, 0)
        self.commit("later")
        self.git("tag", "-f", "v1")
        self.assertEqual(self.command("git", "push", "--force", "origin", "v1", check=False).returncode, 0)
        self.assertEqual(self.push(":obsolete").returncode, 0)


class PrepushScrubsGitEnvironmentTests(unittest.TestCase):
    """A hook's GIT_DIR must not reach the tests prepush.sh runs: they commit in
    temp repos and would otherwise move the pushing checkout's own branch."""

    def test_git_env_is_unset_before_any_stage_runs(self):
        text = (Path(__file__).resolve().parent / "prepush.sh").read_text()
        unset = text.index("\nunset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE")
        first_stage = text.index("\nstage lint ")
        self.assertLess(unset, first_stage)


if __name__ == "__main__":
    unittest.main()
