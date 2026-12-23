"""Exercise the validation output wrapper without running the real checks."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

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

    def test_default_validate_prints_the_structured_summary_without_progress(self):
        summary = 'RA_TEST_SUMMARY {"v":1, "ran":42,"failed":[],"errors":[]}'
        warning = "Warning: test_example.Cases.test_slow took 6.25 s (budget 5 s)"
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            shutil.copy2(ROOT / "Makefile", checkout)
            (checkout / "scripts").mkdir()
            shutil.copy2(ROOT / "scripts/validate-step.sh", checkout / "scripts")
            shutil.copy2(ROOT / "scripts/dev-python.sh", checkout / "scripts")
            shutil.copy2(ROOT / ".python-version", checkout)
            python = checkout / ".venv/bin/python"
            python.parent.mkdir(parents=True)
            python.write_text(
                "#!/bin/sh\n"
                'case "$*" in\n'
                '  "-I -S -c "*) cat .python-version ;;\n'
                '  "-m py_compile") exit 0 ;;\n'
                '  "-m scripts.test_runner")\n'
                "    printf '%s\\n' 'test progress' 'Ran 42 tests in 0.1s' >&2\n"
                f"    echo '{warning}' >&2\n"
                f"    printf '%s\\n' '{summary}' ;;\n"
                "  *) exit 99 ;;\n"
                "esac\n"
            )
            python.chmod(0o755)
            env = os.environ.copy()
            for key in ("GNUMAKEFLAGS", "MAKEFLAGS", "MAKELEVEL", "MFLAGS", "V"):
                env.pop(key, None)
            result = subprocess.run(
                ["make", "validate", "TERRAFORM=true", "SHELLCHECK=true", "RUFF=true", "TF_PLUGIN_CACHE_DIR="],
                cwd=checkout, env=env, capture_output=True, text=True, timeout=10,
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        lines = result.stdout.splitlines()
        self.assertEqual([line for line in lines if line.startswith("RA_TEST_SUMMARY ")], [summary])
        self.assertIn(warning, lines)
        self.assertNotIn("test progress", result.stdout)
        self.assertNotIn("Ran 42 tests in", result.stdout)
