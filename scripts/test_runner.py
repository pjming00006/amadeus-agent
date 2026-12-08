"""Run the offline unittest suite and write test metadata."""

import json
import platform
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

RESULTS = Path(".build/test-results.json")
SUMMARY_PREFIX = "RA_TEST_SUMMARY "
SUMMARY_LIMIT = 4096
LIST_LIMIT = 20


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
        self.passed = 0

    def startTest(self, test):
        super().startTest(test)
        self.test_started = time.perf_counter()

    def stopTest(self, test):
        elapsed = time.perf_counter() - self.test_started
        self.durations_by_id[test_id(test)] = round(elapsed, 6)
        super().stopTest(test)

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed += 1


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
        if len(line) + 1 <= SUMMARY_LIMIT:
            return line
        largest = max((key for key in lists if limits[key]), key=lambda key: len(json.dumps(compact[key])))
        limits[largest] -= 1


def write_results(data):
    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    # Publish a complete file even if two invocations finish at the same time.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=RESULTS.parent, delete=False) as output:
        temp_path = Path(output.name)
        try:
            json.dump(data, output, indent=2)
            output.write("\n")
            output.close()
            temp_path.replace(RESULTS)
        finally:
            temp_path.unlink(missing_ok=True)


class ReportingRunner(unittest.TextTestRunner):
    resultclass = TimedResult

    def run(self, test):
        started = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        start = time.perf_counter()
        result = super().run(test)
        duration_s = round(time.perf_counter() - start, 6)
        durations = result.durations_by_id
        slowest = sorted(durations, key=durations.get, reverse=True)[:LIST_LIMIT]
        summary = {
            "v": 1,
            "started": started,
            "duration_s": duration_s,
            "ran": result.testsRun,
            "passed": result.passed,
            "failed": list(dict.fromkeys(test_id(test) for test, _ in result.failures)),
            "errors": list(dict.fromkeys(test_id(test) for test, _ in result.errors)),
            "skipped": len(result.skipped),
            "expected_failures": len(result.expectedFailures),
            "unexpected_successes": len(result.unexpectedSuccesses),
            "python": platform.python_version(),
            "slowest": [{"id": name, "s": durations[name]} for name in slowest],
        }
        write_results({**summary, "durations": durations})
        print(summary_line(summary), flush=True)
        return result


def main():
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
    )


if __name__ == "__main__":
    main()
