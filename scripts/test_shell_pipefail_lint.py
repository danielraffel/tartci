import unittest
from pathlib import Path

import shell_pipefail_lint


class ShellPipefailLintTests(unittest.TestCase):
    def test_fail_open_grep_pipeline_is_reported(self):
        text = "#!/bin/bash\nset -o pipefail\ncmd | grep -q x && die\n"
        self.assertEqual(len(shell_pipefail_lint.violations(Path("fixture.sh"), text)), 1)

    def test_capture_then_grep_is_allowed(self):
        text = ('#!/bin/bash\nset -o pipefail\n'
                'out=$(cmd) || die\n grep -q x <<<"$out" && die\n')
        self.assertEqual(shell_pipefail_lint.violations(Path("fixture.sh"), text), [])
