"""Offline tests for the web ladder's per-site memory (host/lib/site_ladder.py, host/bin/site-ladder): start
levels after ok/blocked results, staleness, site names, and the CLI's metadata-only action events.

Run: make test   (or: python -m unittest discover -s tests)
"""

import io
import json
import pathlib
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import support
from support import load_tool

import site_ladder as sl

DAY = 86400


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = pathlib.Path(tmp.name) / "ladder.json"
        p = mock.patch.object(sl, "STATE", self.path)
        p.start()
        self.addCleanup(p.stop)


class LadderTest(Base):
    def test_site_names(self):
        self.assertEqual(sl.site("https://www.Zocdoc.com:443/search?q=x"), "zocdoc.com")
        self.assertEqual(sl.site("www.reddit.com/r/x"), "reddit.com")
        for bad in ("", "localhost", "not a host", "file:///etc/passwd", "a" * 120 + ".com"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sl.site(bad)

    def test_climb_and_come_back_down(self):
        self.assertEqual(sl.start("zocdoc.com"), ("fetch", None))
        self.assertEqual(sl.record("zocdoc.com", "fetch", "blocked", now=1000), "browser")
        self.assertEqual(sl.record("zocdoc.com", "browser", "blocked", now=1001), "fullbrowser")
        self.assertEqual(sl.record("zocdoc.com", "fullbrowser", "blocked", now=1001), "home")
        self.assertEqual(sl.record("zocdoc.com", "home", "offline", now=1002), "home")  # offline changes nothing
        self.assertEqual(sl.record("zocdoc.com", "home", "blocked", now=1003), "laptop")
        self.assertEqual(sl.record("zocdoc.com", "laptop", "ok", now=1004), "laptop")
        self.assertEqual(sl.start("www.zocdoc.com", now=1005)[0], "laptop")
        self.assertEqual(sl.record("zocdoc.com", "laptop", "blocked", now=1006), "owner")
        self.assertEqual(sl.record("zocdoc.com", "browser", "ok", now=1007), "browser")  # a lower level works again
        self.assertEqual(sl.record("zocdoc.com", "fetch", "blocked", now=1008), "browser")  # below start: no change
        level, entry = sl.start("zocdoc.com", now=1009)
        self.assertIn("zocdoc.com: start at browser (fetch blocked", sl.describe("zocdoc.com", entry, level))

    def test_stale_records_start_over(self):
        sl.record("reddit.com", "browser", "blocked", now=0)
        self.assertEqual(sl.start("reddit.com", now=sl.STALE_DAYS * DAY - 1)[0], "fullbrowser")
        self.assertEqual(sl.start("reddit.com", now=sl.STALE_DAYS * DAY + 1), ("fetch", None))

    def test_bad_levels_and_results(self):
        for level, result in (("owner", "ok"), ("api", "ok"), ("fetch", "maybe")):
            with self.assertRaises(ValueError):
                sl.record("example.com", level, result)

    def test_only_metadata_is_stored_and_the_size_is_capped(self):
        sl.record("https://example.com/search?q=private+thing", "browser", "ok", now=50)
        self.assertNotIn("private", self.path.read_text())
        with mock.patch.object(sl, "MAX_SITES", 3):
            for i in range(5):
                sl.record(f"site{i}.com", "fetch", "ok", now=100 + i)
        self.assertEqual(sorted(sl.load()["sites"]), ["site2.com", "site3.com", "site4.com"])


class CliTest(Base):
    def run_cli(self, *argv):
        tool = load_tool("site-ladder")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(tool.site_ladder, "STATE", self.path):
            code = tool.run(list(argv))
        return code, out.getvalue(), err.getvalue()

    def actions(self):
        out = []
        for p in pathlib.Path(support.TRACES, "turns").glob("*.jsonl"):
            out += [json.loads(ln) for ln in p.read_text().splitlines()]
        return [e for e in out if e.get("tool") == "site-ladder"]

    def test_cli_and_its_events(self):
        code, out, _ = self.run_cli("record", "https://www.zocdoc.com/search?q=secret", "browser", "blocked")
        self.assertEqual(code, 0)
        self.assertIn("zocdoc.com: browser blocked recorded; next time start at fullbrowser", out)
        code, out, _ = self.run_cli("get", "zocdoc.com")
        self.assertIn("start at fullbrowser", out)
        self.assertEqual(self.run_cli("record", "zocdoc.com", "warp", "ok")[0], 2)
        self.assertEqual(self.run_cli("nope")[0], 2)
        code, out, _ = self.run_cli("forget", "zocdoc.com")
        self.assertIn("forgotten", out)
        ev = self.actions()
        self.assertEqual([(e["action"], e["outcome"]) for e in ev][-5:],
                         [("site_ladder.record", "ok"), ("site_ladder.get", "ok"), ("site_ladder.record", "refused"),
                          ("site_ladder.usage", "refused"), ("site_ladder.forget", "ok")])
        self.assertEqual(ev[-5]["meta"], {"domain": "zocdoc.com", "level": "browser", "result": "blocked",
                                         "start": "fullbrowser"})
        self.assertNotIn("secret", json.dumps(ev))


if __name__ == "__main__":
    unittest.main()
