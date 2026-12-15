"""The Renovate workflow must use the App token, a digest-pinned action, and stay weekly.

Pushes and PRs made with the default workflow token start no workflows, so
Renovate PRs would never run the required checks. The workflow therefore mints
the shipyard-local App token and refuses to run without its credentials.
"""
import json
import os
import re
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "renovate.yml")
CONFIG = os.path.join(ROOT, "renovate.json")


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


class RenovateWorkflow(unittest.TestCase):
    def test_renovate_action_is_pinned_to_a_full_sha(self):
        self.assertRegex(read(WORKFLOW), r"renovatebot/github-action@[0-9a-f]{40}")

    def test_runs_on_a_weekly_schedule_and_by_hand(self):
        text = read(WORKFLOW)
        self.assertRegex(text, r'cron: "\d+ \d+ \* \* \d"')
        self.assertIn("workflow_dispatch:", text)

    def test_uses_the_app_token_never_the_default_one(self):
        text = read(WORKFLOW)
        self.assertIn("actions/create-github-app-token@", text)
        self.assertIn("token: ${{ steps.app-token.outputs.token }}", text)
        self.assertNotIn("secrets.GITHUB_TOKEN", text)
        self.assertNotIn("github.token", text)

    def test_missing_credentials_fail_the_run(self):
        text = read(WORKFLOW)
        self.assertIn("refusing to run Renovate with the default token", text)
        self.assertRegex(text, r"exit 1")

    def test_secret_comes_from_the_app_key_environment(self):
        self.assertRegex(read(WORKFLOW), r"environment: app-key")

    def test_token_is_scoped_to_this_repo_and_the_preset_repo_only(self):
        text = read(WORKFLOW)
        m = re.search(r"repositories: \|\n((?:\s+[\w.-]+\n)+)", text)
        self.assertIsNotNone(m)
        self.assertEqual(sorted(m.group(1).split()), ["fleet-handbook", "tartci"])

    def test_config_extends_the_shared_preset_and_leaves_tart_alone(self):
        config = json.loads(read(CONFIG))
        self.assertEqual(config["extends"], ["github>danielraffel/fleet-handbook:renovate-preset"])
        self.assertNotIn("regex", config["enabledManagers"])
        self.assertNotIn("customManagers", config)


if __name__ == "__main__":
    unittest.main()
