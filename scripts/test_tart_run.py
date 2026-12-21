from __future__ import annotations

import contextlib
import io
from pathlib import Path
import re
import subprocess
import unittest

import tart_run

ROOT = Path(__file__).resolve().parent.parent
SHELL_OPTIONS = ROOT / "providers/common/tart-run.lib.sh"
RUN_HELP = "  --no-graphics          Do not display the VM's screen.\n"
AUDIO_HELP = "  --no-audio             Disable audio pass-through to host.\n"


class TartRunTests(unittest.TestCase):
    def shell_options(self, help_text: str, status: int = 0) -> subprocess.CompletedProcess:
        shell = '''
          tart() {
            [ "$*" = "run --help" ] || return 99
            printf '%s' "$help_text"
            return "$help_status"
          }
          help_text="$2"
          help_status="$3"
          source "$1"
          tartci_tart_run_options
        '''
        return subprocess.run(
            ["/bin/bash", "-ec", shell, "test", str(SHELL_OPTIONS), help_text, str(status)],
            capture_output=True, text=True, check=False)

    def test_supported_tart_disables_audio(self):
        proc = self.shell_options(RUN_HELP + AUDIO_HELP)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "--no-audio\n", ""))
        self.assertEqual(tart_run.run_options(0, RUN_HELP + AUDIO_HELP), ["--no-audio"])

    def test_older_tart_logs_one_line_and_omits_audio_option(self):
        help_text = RUN_HELP + "  --other                Mention --no-audio in prose.\n"
        proc = self.shell_options(help_text)
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(tart_run.run_options(0, help_text), [])
        self.assertEqual(stderr.getvalue(), proc.stderr)
        self.assertEqual(len(proc.stderr.splitlines()), 1)
        self.assertIn("--no-audio", proc.stderr)

    def test_unreadable_help_refuses_to_boot(self):
        for help_text, status in (("", 0), (RUN_HELP + AUDIO_HELP, 1)):
            with self.subTest(status=status):
                proc = self.shell_options(help_text, status)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, "")
                with self.assertRaises(tart_run.HelpUnavailable):
                    tart_run.run_options(status, help_text)

    def test_shell_launches_use_default_run_options(self):
        builders = {
            "tart-linux/provision.sh": "tartci_tart_run_options",
            "tart-linux/run.sh": "tartci_tart_run_options",
            "tart-linux/runner.sh": "tartci_linux_tart_run_options",
            "tart-macos/run.sh": "tartci_tart_run_options",
            "tart-macos/runner.sh": "tartci_tart_run_options",
        }
        launches = {}
        for path in (ROOT / "providers").rglob("*.sh"):
            for line in path.read_text().splitlines():
                if re.match(r"^\s*(?:RPID=\"\"; |tartci_vm_lease_guard_exec )?tart run (?!.*--help)", line):
                    launches.setdefault(path.relative_to(ROOT / "providers").as_posix(), []).append(line)
        self.assertEqual(launches.keys(), builders.keys())
        for file, builder in builders.items():
            with self.subTest(file=file):
                source = (ROOT / "providers" / file).read_text()
                variable = "run_options" if file == "tart-linux/runner.sh" else "audio_option"
                self.assertIn(f"$({builder}", source)
                self.assertEqual(len(launches[file]), 1)
                self.assertIn("${" + variable, launches[file][0])
