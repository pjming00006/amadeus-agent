"""Run the offline unittest suite and write test metadata."""

import atexit
import json
import os
import platform
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host/lib"))

RESULTS = Path(".build/test-results.json")
SUMMARY_PREFIX = "RA_TEST_SUMMARY "
SUMMARY_LIMIT = 4096
LIST_LIMIT = 20
TEST_BUDGET_S = 5


def test_id(test):
    # A subtest's id can include values from the test. Use its parent case.
    test = getattr(test, "test_case", test)
    name = test.id()
    if not isinstance(test, unittest.TestCase):
        # unittest reports suite fixture errors as "setUpClass (module.Class)".
        fixture, separator, owner = name.partition(" (")
        if separator and owner.endswith(")"):
            return f"{owner[:-1]}.{fixture}"
    return name


class TimedResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.durations_by_id = {}
        self.passed_tests = []

    def startTest(self, test):
        super().startTest(test)
        self.test_started = time.perf_counter()

    def stopTest(self, test):
        elapsed = time.perf_counter() - self.test_started
        self.durations_by_id[test_id(test)] = elapsed
        super().stopTest(test)

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed_tests.append(test_id(test))


def summary_line(summary):
    lists = ("failed", "errors", "slowest")
    limits = {key: min(LIST_LIMIT, len(summary[key])) for key in lists}
    while True:
        compact = summary.copy()
        for key, limit in limits.items():
            items = summary[key]
            compact[key] = items[:limit]
            if key != "slowest" and limit < len(items):
                compact[key].append(f"+{len(items) - limit} more")
        line = SUMMARY_PREFIX + json.dumps(compact, separators=(",", ":"))
        # Keep every budget warning even when those alone exceed the usual limit.
        if len(line) + 1 <= SUMMARY_LIMIT or not any(limits.values()):
            return line
        largest = max((key for key in lists if limits[key]), key=lambda key: len(json.dumps(compact[key])))
        limits[largest] -= 1


class ReportingRunner(unittest.TextTestRunner):
    resultclass = TimedResult

    def run(self, test):
        from host_config import write_json

        started = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        start = time.perf_counter()
        result = super().run(test)
        duration_s = round(time.perf_counter() - start, 6)
        elapsed = result.durations_by_id
        durations = {name: round(seconds, 6) for name, seconds in elapsed.items()}
        ordered = sorted(durations, key=durations.get, reverse=True)
        summary = {
            "started": started,
            "duration_s": duration_s,
            "ran": result.testsRun,
            "passed": len(result.passed_tests),
            "failed": list(dict.fromkeys(test_id(test) for test, _ in result.failures)),
            "errors": list(dict.fromkeys(test_id(test) for test, _ in result.errors)),
            "skipped": len(result.skipped),
            "expected_failures": len(result.expectedFailures),
            "unexpected_successes": len(result.unexpectedSuccesses),
            "python": platform.python_version(),
            "slowest": [{"id": name, "s": durations[name]} for name in ordered[:LIST_LIMIT]],
        }
        write_json(RESULTS, {**summary, "v": 2, "durations": durations, "passed_tests": result.passed_tests},
                   indent=2, unique_temp=True)
        # Budget warnings belong only to the console. The collector checks the exact v2 file schema.
        over_budget = [{"id": name, "s": durations[name]} for name in ordered if elapsed[name] > TEST_BUDGET_S]
        for entry in over_budget:
            self.stream.writeln(f"Warning: {entry['id']} took {entry['s']} s (budget {TEST_BUDGET_S} s)")
        console = {"v": 1, **summary, "budget_s": TEST_BUDGET_S, "over_budget": over_budget}
        print("\n" + summary_line(console), flush=True)
        return result


class SelectionError(unittest.TestCase):
    def __init__(self, name, error):
        super().__init__()
        self.name = name
        self.error = error

    def id(self):
        return f"scripts.test_runner.SelectionError.{self.name}"

    def runTest(self):
        raise self.error


def iter_cases(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from iter_cases(test)
        else:
            yield test


class SelectionLoader(unittest.TestLoader):
    def loadTestsFromNames(self, names, module=None):
        cases = {}
        for name in names:
            for test in iter_cases(self.loadTestsFromName(name, module)):
                cases.setdefault(test_id(test), test)
        return self.suiteClass(cases.values())

    def loadTestsFromName(self, name, module=None):
        if any(char in name for char in "*?["):
            module_pattern, separator, _ = name.partition(".")
            modules = [
                path.stem for path in sorted(Path("tests").glob("test*.py"))
                if fnmatchcase(path.stem, module_pattern)
            ]
            if modules:
                loader = SelectionLoader()
                loader.testNamePatterns = [name] if separator else self.testNamePatterns
                suite = loader.loadTestsFromNames(modules, module)
                if suite.countTestCases():
                    return suite
        try:
            return super().loadTestsFromName(name, module)
        except (Exception, SystemExit) as error:
            # Like discovery, run uncaught load errors as test cases so they reach the result.
            return self.suiteClass([SelectionError(name, error)])


def main():
    # Set home before discovery, including for modules that resolve paths at import time.
    # Keep it in place until exit so test subprocesses and exit handlers inherit it.
    temp_home = tempfile.TemporaryDirectory(prefix="ra-test-home-")
    atexit.register(temp_home.cleanup)
    home = Path(temp_home.name)
    os.environ["HOME"] = str(home)
    # An inherited override can point outside HOME.
    git_config = home / ".gitconfig"
    git_config.touch()
    os.environ["GIT_CONFIG_GLOBAL"] = str(git_config)
    for key, relative_path in {
        "XDG_CACHE_HOME": ".cache",
        "XDG_CONFIG_HOME": ".config",
        "XDG_DATA_HOME": ".local/share",
        "XDG_STATE_HOME": ".local/state",
        "XDG_RUNTIME_DIR": "run",
        "XDG_CONFIG_DIRS": "config-dirs",
        "XDG_DATA_DIRS": "data-dirs",
    }.items():
        path = home / relative_path
        path.mkdir(mode=0o700, parents=True)
        os.environ[key] = str(path)

    selections = [
        name.removeprefix("./").removeprefix("tests/").removeprefix("tests.").removesuffix(".py")
        for name in sys.argv[1:]
    ]
    if selections:
        sys.path.insert(0, str(Path("tests").resolve()))
    unittest.main(
        module=None,
        argv=[sys.argv[0], *(selections or ["discover", "-s", "tests"])],
        testRunner=ReportingRunner,
        testLoader=SelectionLoader(),
    )


if __name__ == "__main__":
    main()
