"""Exercise the structured results through the test command."""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

import support  # noqa: F401 (host imports)
from devjobs import ci_results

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

    def test_discovery_and_selection_get_a_fresh_home(self):
        caller_home = self.root / "caller-home"
        caller_home.mkdir()
        (caller_home / "login.json").touch()
        caller_git_config = caller_home / "gitconfig"
        caller_git_config.write_text("[ra-test]\n\tcaller-home = visible\n", encoding="utf-8")
        xdg_keys = (
            "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
            "XDG_RUNTIME_DIR", "XDG_CONFIG_DIRS", "XDG_DATA_DIRS",
        )
        self.env.update(
            HOME=str(caller_home), GIT_CONFIG_GLOBAL=str(caller_git_config),
            **dict.fromkeys(xdg_keys, str(caller_home)),
        )
        self.write_module("test_home", f"""
            import os
            import subprocess
            import sys
            import unittest
            from pathlib import Path

            home_at_import = Path.home()

            class Cases(unittest.TestCase):
                def test_home(self):
                    self.assertEqual(Path.home(), home_at_import)
                    self.assertFalse((home_at_import / "login.json").exists())
                    xdg_paths = [Path(os.environ[key]) for key in {xdg_keys!r}]
                    for path in xdg_paths:
                        self.assertTrue(path.is_dir())
                        self.assertIn(home_at_import, path.parents)
                    child_home = subprocess.check_output(
                        [sys.executable, "-c", "from pathlib import Path; print(Path.home())"], text=True,
                    ).strip()
                    self.assertEqual(Path(child_home), home_at_import)
                    git_config = subprocess.run(
                        ["git", "config", "--get", "ra-test.caller-home"], capture_output=True, text=True,
                    )
                    self.assertEqual(git_config.returncode, 1, git_config.stdout + git_config.stderr)
                    Path("observed-home").write_text(child_home)
        """)
        homes = set()
        for selectors in ((), ("tests/test_home.py",)):
            run = self.run_command(sys.executable, "-m", "scripts.test_runner", *selectors)
            self.assertEqual(run.returncode, 0, run.stdout)
            home = Path((self.root / "observed-home").read_text())
            self.assertNotEqual(home, caller_home)
            self.assertFalse(home.exists(), "the runner removes its temporary home")
            homes.add(home)
        self.assertEqual(len(homes), 2)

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
        self.assertEqual(report, {k: v for k, v in summary.items() if k not in {"v", "budget_s", "over_budget"}})
        self.assertEqual(summary["v"], 1)
        self.assertRegex(summary["started"], r"^\d{4}-\d\d-\d\dT.+Z$")
        self.assertEqual(summary["ran"], 1)
        self.assertEqual(summary["passed"], 1)
        self.assertEqual(summary["failed"], [])
        self.assertEqual(summary["errors"], [])
        self.assertEqual(summary["over_budget"], [])
        self.assertEqual(list(timings), ["test_one.Cases.test_pass"])
        self.assertGreater(timings["test_one.Cases.test_pass"], 0)
        self.assertGreaterEqual(summary["duration_s"], timings["test_one.Cases.test_pass"])
        self.assertEqual(summary["slowest"], [{"id": "test_one.Cases.test_pass", "s": timings["test_one.Cases.test_pass"]}])
        self.assertIn("private stdout", run.stdout)
        self.assertNotIn("private stdout", self.results.read_text())
        self.assertNotIn("private stdout", json.dumps(summary))

    def test_budget_warnings_include_every_slow_case_without_failing(self):
        # Drive only the runner's timer. Include a case exactly on the boundary
        # and enough long names to exceed both the top 20 and the line limit.
        names = [f"test_slow_{i:02d}_{'x' * 180}" for i in range(22)]
        self.write_module("test_times", f"""
            import __main__
            import types
            import unittest

            marks = range(5, 6 + 6 * {len(names)}, 6)
            ticks = iter([0, 0] + [t for mark in marks for t in (mark, mark)])
            __main__.time = types.SimpleNamespace(perf_counter=ticks.__next__)
            class Cases(unittest.TestCase):
                def test_boundary(self):
                    pass
            for name in {names!r}:
                setattr(Cases, name, lambda self: None)
        """)
        run = self.run_command(sys.executable, "-m", "scripts.test_runner")
        self.assertEqual(run.returncode, 0, run.stdout)
        line = run.stdout.splitlines()[-1]
        self.assertTrue(line.startswith(PREFIX))
        summary = json.loads(line[len(PREFIX):])
        report = ci_results.parse_summary(self.results.read_bytes())
        self.assertEqual(summary["budget_s"], 5)
        expected = [{"id": f"test_times.Cases.{name}", "s": 6} for name in names]
        self.assertEqual(summary["over_budget"], expected)
        self.assertEqual(report["slowest"], expected[:20])
        self.assertEqual([{"id": k, "s": v} for k, v in report["durations"].items() if v > 5], expected)
        warnings = [line for line in run.stdout.splitlines() if line.startswith("Warning: ")]
        self.assertEqual(warnings, [f"Warning: {entry['id']} took 6 s (budget 5 s)" for entry in expected])

    def test_collector_accepts_rounded_ties_and_preserves_failure(self):
        self.write_module("test_tie", """
            import __main__
            import types
            import unittest

            # Only the second case exceeds the budget. Both serialize as 5 seconds.
            ticks = iter([0, 0, 5, 5, 10.0000001, 10.0000001])
            __main__.time = types.SimpleNamespace(perf_counter=ticks.__next__)
            class Cases(unittest.TestCase):
                def test_first(self):
                    pass
                def test_second(self):
                    self.fail()
        """)
        run = self.run_command(sys.executable, "-m", "scripts.test_runner")
        self.assertEqual(run.returncode, 1, run.stdout)
        _, summary = self.read_report(run.stdout)
        report = ci_results.parse_summary(self.results.read_bytes())
        first, second = "test_tie.Cases.test_first", "test_tie.Cases.test_second"
        self.assertEqual(report["failed"], [second])
        self.assertEqual(report["passed_tests"], [first])
        self.assertEqual(report["slowest"], [{"id": first, "s": 5}, {"id": second, "s": 5}])
        self.assertEqual(summary["over_budget"], [{"id": second, "s": 5}])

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
