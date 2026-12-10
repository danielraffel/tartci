"""Exercise the installed hook through local Git pushes."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class PrePushHookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "checkout"
        self.repo.mkdir()
        self.remote = self.root / "remote.git"
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_CONFIG_COUNT="0", GIT_AUTHOR_NAME="TartCI Tests",
                        GIT_COMMITTER_NAME="TartCI Tests",
                        GIT_AUTHOR_EMAIL="tartci@example.com",
                        GIT_COMMITTER_EMAIL="tartci@example.com")
        self.env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + self.env["PATH"]
        self.git("init", "-q", "-b", "main")
        self.git("init", "-q", "--bare", str(self.remote))
        self.git("config", "maintenance.auto", "false")
        self.git("remote", "add", "origin", str(self.remote))
        self.git("commit", "-qm", "before the hook", "--allow-empty")
        for rel in (
            ".githooks/pre-push", "scripts/install-githooks.sh", "scripts/lint.sh",
            "scripts/prepush_hook.py", "scripts/prepush_select.py", "scripts/prepush_unittest.py",
            "scripts/public_path_lint.py", "scripts/shell_pipefail_lint.py",
            "scripts/bash32_array_lint.py", "scripts/launchd_identity_lint.py",
            "launchd/com.danielraffel.tartci.reap.plist.template",
        ):
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / rel, self.repo / rel)
        self.write("docs/runbook.md", "Use the configured home.\n")
        self.write("manifests/example.toml", "active = true\n")
        self.write("profiles/example.toml", "active = true\n")
        self.commit("fixture")
        self.git("push", "-q", "origin", "main")

    def command(self, *args, check=True):
        return subprocess.run(args, cwd=self.repo, env=self.env, check=check,
                              capture_output=True, text=True)

    def git(self, *args):
        return self.command("git", *args).stdout.strip()

    def install(self, check=True):
        return self.command("bash", "scripts/install-githooks.sh", check=check)

    def write(self, rel, text):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)

    def push(self, *refspecs):
        return self.command("git", "push", "origin", *refspecs, check=False)

    def test_pushed_path_fails_with_a_clean_checkout(self):
        self.install()
        self.git("switch", "-qc", "bad")
        # Give the fixture its own account name so it carries no host data.
        path = "/Users/{account}/.config".format(account=self.root.name)
        self.write("docs/runbook.md", f"Use {path}.\n")
        self.commit("plant path")
        self.git("switch", "-q", "main")

        result = self.push("bad")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("public-path: docs/runbook.md:1:", result.stderr)
        self.assertIn("scripts/lint.sh failed", result.stderr)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/bad"), "")

    def test_clean_pushed_range_passes_despite_dirty_worktree(self):
        self.install()
        self.write("docs/runbook.md", "Use the configured account.\n")
        self.commit("update runbook")
        self.write("scripts/lint.sh", "exit 9\n")

        result = self.push("main")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("lint: all checks passed", result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "origin/main"))

    def test_deletion_passes_without_running_lint(self):
        self.install()
        self.git("push", "-q", "origin", "main:refs/heads/obsolete")
        self.write("scripts/lint.sh", "exit 9\n")
        result = self.push(":obsolete")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[pre-push] no changed files", result.stdout)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/obsolete"), "")

    def test_empty_tree_diff_passes_without_running_lint(self):
        self.install()
        self.git("commit", "-qm", "empty commit", "--allow-empty")
        self.write("scripts/lint.sh", "exit 9\n")

        result = self.push("main")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[pre-push] no changed files", result.stdout)

    def test_changed_module_runs_its_unchanged_test(self):
        self.install()
        interpreter = self.command(sys.executable, "scripts/prepush_unittest.py",
                                   "pick-tomllib-python", check=False)
        if interpreter.returncode:
            self.skipTest("requires Python 3.11+ with tomllib")
        self.write("scripts/widget.py", "VALUE = 1\n")
        self.write("scripts/test_widget.py", "import unittest\nimport widget\n"
                   "class TestWidget(unittest.TestCase):\n"
                   "    def test_value(self):\n        self.assertEqual(widget.VALUE, 1)\n")
        self.commit("add widget")
        result = self.push("main")
        self.assertEqual(result.returncode, 0, result.stderr)

        self.write("scripts/widget.py", "VALUE = 2\n")
        self.commit("break widget")
        result = self.push("main")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("unit tests (test_widget) failed", result.stderr)
        self.assertIn("AssertionError: 2 != 1", result.stderr)

    def test_lint_checks_the_tracked_hook(self):
        self.write(".githooks/pre-push", "#!/usr/bin/env bash\nif [\n")
        result = self.command("bash", "scripts/lint.sh", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("bash -n: .githooks/pre-push", result.stderr)

    def test_installer_is_idempotent(self):
        self.install()
        self.install()
        self.assertEqual(self.git("config", "--worktree", "--get-all", "core.hooksPath"), ".githooks")

    def test_installer_preserves_another_hooks_path(self):
        self.git("config", "--local", "core.hooksPath", ".other-hooks")
        result = self.install(check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("core.hooksPath already points elsewhere", result.stderr)
        self.assertEqual(self.git("config", "--get", "core.hooksPath"), ".other-hooks")

    def assert_sibling_hook_preserved(self, installing, older):
        self.assertFalse((older / ".githooks/pre-push").exists())
        hook = self.repo / ".git/hooks/pre-push"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\necho default-hook-ran\n")
        hook.chmod(0o755)
        before = self.git("-C", str(older), "push", "origin", "HEAD:refs/heads/before")
        self.assertIn("default-hook-ran", before)

        self.command("bash", str(installing / "scripts/install-githooks.sh"))

        after = self.git("-C", str(older), "push", "origin", "HEAD:refs/heads/after")
        self.assertIn("default-hook-ran", after)
        installed = self.git("-C", str(installing), "push", "origin", "HEAD:refs/heads/main")
        self.assertIn("[pre-push] no changed files", installed)

    def test_installer_from_main_preserves_default_hook_in_older_linked_checkout(self):
        older = self.root / "older"
        self.git("worktree", "add", "-q", "--detach", str(older), "HEAD^")
        self.assert_sibling_hook_preserved(self.repo, older)

    def test_installer_from_linked_checkout_preserves_default_hook_in_older_main(self):
        installing = self.root / "installing"
        self.git("worktree", "add", "-q", "--detach", str(installing), "HEAD")
        self.git("switch", "-q", "--detach", "HEAD^")
        self.assert_sibling_hook_preserved(installing, self.repo)

    def test_installer_refuses_to_share_main_worktree_settings(self):
        for key, value in (("core.worktree", str(self.repo)), ("core.bare", "true")):
            with self.subTest(key=key):
                original = self.command("git", "config", "--local", "--get", key, check=False)
                self.git("config", "--local", key, value)
                try:
                    result = self.install(check=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"move {key} to the main worktree config", result.stderr)
                    extension = self.command("git", "config", "--local", "--get",
                                             "extensions.worktreeConfig", check=False)
                    self.assertEqual(extension.returncode, 1)
                finally:
                    if original.returncode == 0:
                        self.git("config", "--local", key, original.stdout.strip())
                    else:
                        self.git("config", "--local", "--unset", key)


if __name__ == "__main__":
    unittest.main()
