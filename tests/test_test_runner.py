"""Exercise the structured results through the test command."""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "RA_TEST_SUMMARY "


class TestRunnerTest(unittest.TestCase):
    def setUp(self):
        workdir = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(workdir)
        (self.root / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
        (self.root / "tests").mkdir()
        self.results = self.root / ".build/test-results.json"
        self.env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES", "T"}
        }

    def write_module(self, name, source):
        (self.root / "tests" / f"{name}.py").write_text(textwrap.dedent(source), encoding="utf-8")

    def run_command(self, *args):
        return subprocess.run(
            args, cwd=self.root, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=30, check=False,
        )

    def read_report(self, output):
        lines = [line for line in output.splitlines() if line.startswith(PREFIX)]
        self.assertEqual(len(lines), 1, output)
        self.assertEqual(output.splitlines()[-1], lines[0])
        self.assertLessEqual(len(lines[0].encode()) + 1, 4096)
        return json.loads(self.results.read_text()), json.loads(lines[0][len(PREFIX):])

    def test_discovery_writes_pass_results(self):
        self.write_module("test_one", """
            import unittest
            class Cases(unittest.TestCase):
                def test_pass(self):
                    print("private stdout", end="")
        """)
        run = self.run_command(sys.executable, "-m", "scripts.test_runner")
        self.assertEqual(run.returncode, 0, run.stdout)
        report, summary = self.read_report(run.stdout)
        timings = report.pop("durations")
        self.assertEqual(report.pop("passed_tests"), ["test_one.Cases.test_pass"])
        self.assertEqual(report.pop("v"), 2)
        self.assertEqual(report, {k: v for k, v in summary.items() if k != "v"})
        self.assertEqual(summary["v"], 1)
        self.assertRegex(summary["started"], r"^\d{4}-\d\d-\d\dT.+Z$")
        self.assertEqual(summary["ran"], 1)
        self.assertEqual(summary["passed"], 1)
        self.assertEqual(summary["failed"], [])
        self.assertEqual(summary["errors"], [])
        self.assertEqual(list(timings), ["test_one.Cases.test_pass"])
        self.assertGreater(timings["test_one.Cases.test_pass"], 0)
        self.assertGreaterEqual(summary["duration_s"], timings["test_one.Cases.test_pass"])
        self.assertEqual(summary["slowest"], [{"id": "test_one.Cases.test_pass", "s": timings["test_one.Cases.test_pass"]}])
        self.assertIn("private stdout", run.stdout)
        self.assertNotIn("private stdout", self.results.read_text())
        self.assertNotIn("private stdout", json.dumps(summary))

    def test_failure_keeps_console_and_exit_status(self):
        self.write_module("test_outcomes", """
            import unittest

            class Cases(unittest.TestCase):
                def test_fail(self):
                    for i in range(2):
                        with self.subTest(token="private subtest data", index=i):
                            self.fail("private assertion")

                def test_error(self):
                    raise ValueError("private exception")

                @unittest.skip("private skip reason")
                def test_skip(self):
                    pass

                @unittest.expectedFailure
                def test_expected(self):
                    self.fail("private expected failure")

                @unittest.expectedFailure
                def test_unexpected(self):
                    pass

            class Fixture(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise ValueError("private fixture error")

                def test_never_started(self):
                    pass
        """)
        run = self.run_command(sys.executable, "-m", "scripts.test_runner")
        baseline = self.run_command(sys.executable, "-m", "unittest", "discover", "-s", "tests")
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertEqual(run.returncode, baseline.returncode)
        report, summary = self.read_report(run.stdout)
        console = run.stdout.rsplit(PREFIX, 1)[0].removesuffix("\n")
        self.assertEqual(
            [line for line in console.splitlines() if not line.startswith("Ran ")],
            [line for line in baseline.stdout.splitlines() if not line.startswith("Ran ")],
        )
        self.assertEqual(report["ran"], 5)
        self.assertEqual(report["passed"], 0)
        self.assertEqual(report["passed_tests"], [])
        self.assertEqual(report["failed"], ["test_outcomes.Cases.test_fail"])
        self.assertEqual(report["errors"], ["test_outcomes.Cases.test_error", "test_outcomes.Fixture.setUpClass"])
        self.assertEqual(report["skipped"], 1)
        self.assertEqual(report["expected_failures"], 1)
        self.assertEqual(report["unexpected_successes"], 1)
        self.assertIn("test_outcomes.Cases.test_skip", report["durations"])
        self.assertEqual(len(report["durations"]), 5)
        for payload in (self.results.read_text(), json.dumps(summary)):
            self.assertNotIn("private", payload)
            self.assertNotIn("Traceback", payload)

    def test_empty_suite_keeps_unittest_exit_status(self):
        run = self.run_command(sys.executable, "-m", "scripts.test_runner")
        baseline = self.run_command(sys.executable, "-m", "unittest", "discover", "-s", "tests")
        self.assertEqual(run.returncode, baseline.returncode, run.stdout)
        report, summary = self.read_report(run.stdout)
        self.assertEqual(report["durations"], {})
        self.assertEqual(summary["ran"], 0)

    def test_summary_is_bounded_and_file_keeps_all_ids(self):
        def long_methods(outcome, body):
            return "\n".join(
                f"    def test_{outcome}_{i}_{'x' * 300}(self): {body}"
                for i in range(25)
            )

        failures = long_methods("fail", "self.fail()")
        errors = long_methods("error", "raise ValueError()")
        self.write_module("test_many", f"import unittest\nclass Cases(unittest.TestCase):\n{failures}\n{errors}\n")
        run = self.run_command(sys.executable, "-m", "scripts.test_runner")
        self.assertEqual(run.returncode, 1, run.stdout)
        report, summary = self.read_report(run.stdout)
        for key in ("failed", "errors"):
            self.assertEqual(len(report[key]), 25)
            self.assertEqual(summary[key][-1], f"+{26 - len(summary[key])} more")
        self.assertEqual(len(report["durations"]), 50)
        self.assertEqual(len(report["slowest"]), 20)
        self.assertEqual(report["slowest"], sorted(report["slowest"], key=lambda entry: entry["s"], reverse=True))

    def test_make_t_selects_files_and_dotted_names(self):
        self.write_module("test_one", """
            import unittest
            class Cases(unittest.TestCase):
                def test_from_file(self):
                    pass
        """)
        self.write_module("test_two", """
            import unittest
            class Cases(unittest.TestCase):
                def test_from_name(self):
                    pass
                def test_unselected(self):
                    self.fail()
        """)
        self.write_module("test_three", 'raise RuntimeError("unselected module imported")')
        run = self.run_command(
            "make", "--no-print-directory", "-f", str(ROOT / "Makefile"), "test",
            f"VENV={sys.prefix}", "TF_PLUGIN_CACHE_DIR=", "T=tests/test_one.py test_two.Cases.test_from_name",
        )
        self.assertEqual(run.returncode, 0, run.stdout)
        report, summary = self.read_report(run.stdout)
        self.assertEqual(summary["ran"], 2)
        self.assertEqual(set(report["durations"]), {"test_one.Cases.test_from_file", "test_two.Cases.test_from_name"})

    def test_make_t_selects_module_and_test_id_patterns(self):
        self.write_module("test_one", """
            import unittest
            class Cases(unittest.TestCase):
                def test_first(self):
                    pass
                def test_second(self):
                    pass
                def test_unselected(self):
                    self.fail()
        """)
        self.write_module("test_two", """
            import unittest
            class Cases(unittest.TestCase):
                def test_from_module(self):
                    pass
        """)
        self.write_module("test_three", 'raise RuntimeError("unselected module imported")')
        run = self.run_command(
            "make", "--no-print-directory", "-f", str(ROOT / "Makefile"), "test",
            f"VENV={sys.prefix}", "TF_PLUGIN_CACHE_DIR=", "T=test_one.Cases.test_[fs]* test_tw?",
        )
        self.assertEqual(run.returncode, 0, run.stdout)
        report, summary = self.read_report(run.stdout)
        self.assertEqual(summary["ran"], 3)
        self.assertEqual(set(report["durations"]), {
            "test_one.Cases.test_first", "test_one.Cases.test_second", "test_two.Cases.test_from_module",
        })

    def test_wildcard_reports_module_import_errors(self):
        self.write_module("test_syntax", "def broken(  # private source")
        self.write_module("test_runtime", 'raise RuntimeError("private exception")')
        self.results.parent.mkdir()
        self.results.write_text('{"stale": true}')

        run = self.run_command(sys.executable, "-m", "scripts.test_runner", "test_*.Cases.test_*")
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("SyntaxError", run.stdout)
        self.assertIn("RuntimeError", run.stdout)
        report, summary = self.read_report(run.stdout)
        self.assertEqual(summary["errors"], [
            "scripts.test_runner.SelectionError.test_runtime",
            "scripts.test_runner.SelectionError.test_syntax",
        ])
        self.assertEqual(report["errors"], summary["errors"])
        self.assertNotIn("stale", report)
        for payload in (self.results.read_text(), json.dumps(summary)):
            self.assertNotIn("private", payload)
            self.assertNotIn("Traceback", payload)

    def test_overlapping_selectors_run_each_case_once_in_first_seen_order(self):
        self.write_module("test_one", """
            import unittest
            class Cases(unittest.TestCase):
                def test_first(self):
                    pass
                def test_second(self):
                    pass
        """)
        run = self.run_command(
            sys.executable, "-m", "scripts.test_runner", "test_one.Cases.test_second*",
            "test_one", "test_one.Cases.test_*",
        )
        self.assertEqual(run.returncode, 0, run.stdout)
        report, summary = self.read_report(run.stdout)
        self.assertEqual(summary["ran"], 2)
        self.assertEqual(summary["passed"], 2)
        self.assertEqual(list(report["durations"]), ["test_one.Cases.test_second", "test_one.Cases.test_first"])
