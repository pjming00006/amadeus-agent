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
        self.laptop = self.path.parent / "mcp" / sl.LAPTOP_FILE
        for name, path in (("STATE", self.path), ("LAPTOP_STATE", self.laptop)):
            p = mock.patch.object(sl, name, path)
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
        self.assertEqual(sl.record("zocdoc.com", "home", "blocked", now=1003), "home")
        self.assertEqual(sl.start("zocdoc.com", now=1003)[0], "home")
        sl.record_laptop("zocdoc.com", "ok", self.laptop.parent, now=1004)
        self.assertEqual(sl.start("www.zocdoc.com", now=1005)[0], "laptop")
        sl.record_laptop("zocdoc.com", "blocked", self.laptop.parent, now=1006)
        self.assertEqual(sl.start("zocdoc.com", now=1006)[0], "owner")
        self.assertEqual(sl.record("zocdoc.com", "browser", "ok", now=1007), "browser")
        self.assertEqual(sl.record("zocdoc.com", "fetch", "blocked", now=1008), "browser")  # below start: no change
        sl.record("zocdoc.com", "browser", "offline", now=1009)
        level, entry = sl.start("zocdoc.com", now=1010)
        self.assertEqual(level, "browser")
        self.assertIn("fetch blocked", sl.describe("zocdoc.com", entry, level))

    def test_untrusted_file_cannot_select_laptop_or_owner(self):
        for start in ("laptop", "owner"):
            self.path.write_text(json.dumps({"sites": {"x.com": {"start": start, "updated": 99,
                                                               "levels": {"laptop": {"result": "ok", "at": 99}}}}}))
            level, entry = sl.start("x.com", now=100)
            self.assertEqual(level, "home")
            self.assertEqual(entry["levels"], {})

    def test_laptop_outcome_is_read_only_from_the_cli_and_expires(self):
        sl.record("x.com", "home", "blocked", now=100)
        sl.record_laptop("https://x.com/?q=secret", "ok", self.laptop.parent, now=100)
        self.assertEqual(self.laptop.stat().st_mode & 0o777, 0o644)
        self.assertNotIn("secret", self.laptop.read_text())
        self.assertTrue(sl.forget("x.com"))
        self.assertEqual(sl.start("x.com", now=101)[0], "laptop")
        self.assertEqual(sl.start("x.com", now=101 + sl.STALE_DAYS * DAY), ("fetch", None))

    def test_stale_records_start_over(self):
        sl.record("reddit.com", "browser", "blocked", now=0)
        self.assertEqual(sl.start("reddit.com", now=sl.STALE_DAYS * DAY - 1)[0], "fullbrowser")
        self.assertEqual(sl.start("reddit.com", now=sl.STALE_DAYS * DAY + 1), ("fetch", None))

    def test_bad_levels_and_results(self):
        for level, result in (("owner", "ok"), ("laptop", "ok"), ("api", "ok"), ("fetch", "maybe")):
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

    def test_cli_refuses_a_laptop_record_with_fixed_reason(self):
        code, _, err = self.run_cli("record", "x.com", "laptop", "arbitrary content")
        self.assertEqual(code, 3)
        self.assertEqual(err, "site-ladder: refused: Only the laptop browser records laptop results.\n")
        ev = self.actions()[-1]
        self.assertEqual(ev["reason"], "laptop_server_only")
        self.assertEqual(ev["meta"], {"domain": "x.com", "level": "laptop"})

    def test_cli_and_its_events(self):
        code, out, _ = self.run_cli("record", "https://www.zocdoc.com/search?q=secret", "browser", "blocked")
        self.assertEqual(code, 0)
        self.assertIn("zocdoc.com: browser blocked recorded; next time start at fullbrowser", out)
        code, out, _ = self.run_cli("get", "zocdoc.com")
        self.assertIn("start at fullbrowser", out)
        self.assertEqual(self.run_cli("record", "zocdoc.com", "warp", "ok")[0], 2)
        code, _, err = self.run_cli("nope")
        self.assertEqual(code, 2)
        self.assertIn("Attempts to record them here exit 3.", err)
        code, out, _ = self.run_cli("forget", "zocdoc.com")
        self.assertIn("host results cleared", out)
        ev = self.actions()
        self.assertEqual([(e["action"], e["outcome"]) for e in ev][-5:],
                         [("site_ladder.record", "ok"), ("site_ladder.get", "ok"), ("site_ladder.record", "refused"),
                          ("site_ladder.usage", "refused"), ("site_ladder.forget", "ok")])
        self.assertEqual(ev[-5]["meta"], {"domain": "zocdoc.com", "level": "browser", "result": "blocked",
                                         "start": "fullbrowser"})
        self.assertNotIn("secret", json.dumps(ev))


if __name__ == "__main__":
    unittest.main()
