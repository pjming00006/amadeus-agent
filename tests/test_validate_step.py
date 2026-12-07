"""Exercise the validation output wrapper without running the real checks."""

import subprocess
import unittest

from support import ROOT


class ValidateStepTest(unittest.TestCase):
    def run_step(self, step, command):
        return subprocess.run(
            [ROOT / "scripts/validate-step.sh", step, "bash", "-c", command],
            capture_output=True, text=True, timeout=10,
        )

    def test_failure_replays_both_streams_and_preserves_exit_status(self):
        result = self.run_step("fake check", "echo stdout; echo stderr >&2; exit 23")

        self.assertEqual(result.returncode, 23)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "validate: fake check failed (exit 23)\nstdout\nstderr\n")

    def test_success_reports_the_test_count_without_the_log(self):
        result = self.run_step("unittest", "echo noise; echo 'Ran 42 tests in 0.1s' >&2")

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "validate ok: 42 tests, 0 failures\n")
        self.assertEqual(result.stderr, "")
