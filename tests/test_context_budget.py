"""scripts/context-budget.py: budgets, trend, snapshot format, and the repo's own static budget (offline).

- budgets: green/yellow/red per rule, first matching rule wins, the lean budget capped by the model's window
- trend: the earlier snapshot nearest 7 days back (older on a tie), > growth_warn flags an item
- snapshot: versioned JSON, metadata only (no file contents), summary as bold label lines, --check exits 1 on red
- validate-time: the lean profile's static parts stay under the lean budget, AGENTS.md under its red threshold
"""

import datetime
import importlib.util
import json
import pathlib
import tempfile
import unittest
from unittest import mock

import support

support.stub_boto3()

ROOT = support.ROOT


def load_script():
    spec = importlib.util.spec_from_file_location("context_budget", ROOT / "scripts/context-budget.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cb = load_script()
TODAY = datetime.date(2026, 12, 6)


def snap_file(d, date, items):
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{date.isoformat()}.json").write_text(json.dumps({"version": 1, "date": date.isoformat(), "items": items}))


class BudgetTest(unittest.TestCase):
    def setUp(self):
        self.budgets = cb.load_budgets()

    def test_file_shape(self):
        self.assertEqual(self.budgets["version"], 2)
        self.assertEqual(self.budgets["growth_warn"], 0.10)
        for rule in self.budgets["budgets"]:
            self.assertTrue(rule["why"])
            self.assertGreater(rule["effective_green_max"], 0)
            if rule.get("yellow_max") is not None:
                self.assertGreater(rule["yellow_max"], rule["green_max"])

    def test_lean_window_from_models_json(self):
        lean = cb.rule_for("chat.lean.local", self.budgets)
        window = json.loads(cb.MODELS.read_text())["aliases"]["local-qwen"]["context_window"]
        self.assertEqual(lean["context_window"], window)
        self.assertEqual(lean["effective_green_max"], min(15000, int(window * 0.3333)))
        with tempfile.TemporaryDirectory() as d:  # a smaller window tightens the budget
            models = pathlib.Path(d, "models.json")
            models.write_text(json.dumps({"aliases": {"local-qwen": {"context_window": 32768}}}))
            small = cb.load_budgets(models=models)
        self.assertEqual(cb.rule_for("chat.lean.local", small)["effective_green_max"], 10921)

    def test_statuses(self):
        cases = {("chat.lean.local", 15000): "green", ("chat.lean.local", 15001): "red",
                 ("chat.full.codex", 38000): "green", ("chat.full.codex", 45000): "yellow",
                 ("chat.full.codex", 45001): "red", ("host_instructions.full", 3500): "green",
                 ("host_instructions.full", 5001): "red", ("agents_md", 12100): "yellow", ("agents_md", 14001): "red",
                 ("mcp.seats-aero", 8600): "red", ("mcp.browser", 1700): "green", ("memory_index", 2600): "yellow",
                 ("memory_index", 4100): "red", ("dev_job", 99999): "no budget", ("mcp.nitan", None): "not measured"}
        for (id_, tokens), want in cases.items():
            with self.subTest(id_, tokens=tokens):
                it = cb.evaluate([cb.item(id_, id_, None, tokens, cb.TEXT)], self.budgets)[0]
                self.assertEqual(it["status"], want)
        self.assertNotIn("budget", cb.evaluate([cb.item("dev_job", "x", 1, 1, cb.TEXT)], self.budgets)[0])


class TrendTest(unittest.TestCase):
    def test_nearest_seven_days(self):
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            self.assertIsNone(cb.baseline(d, TODAY))
            snap_file(d, TODAY - datetime.timedelta(days=1), [])
            self.assertEqual(cb.baseline(d, TODAY)[0], TODAY - datetime.timedelta(days=1))  # only one: use it
            for days in (6, 9):
                snap_file(d, TODAY - datetime.timedelta(days=days), [])
            snap_file(d, TODAY, [])  # today's own file is never the baseline
            (d / "notes.json").write_text("{}")
            self.assertEqual(cb.baseline(d, TODAY)[0], TODAY - datetime.timedelta(days=6))
            snap_file(d, TODAY - datetime.timedelta(days=8), [])  # tie 6 vs 8: the older
            self.assertEqual(cb.baseline(d, TODAY)[0], TODAY - datetime.timedelta(days=8))

    def test_growth(self):
        base = (TODAY, {"items": [{"id": "a", "tokens": 1000}, {"id": "b", "tokens": 1000},
                                  {"id": "c", "tokens": None}, {"id": "d", "tokens": 1000}]})
        items = [cb.item("a", "a", 0, 1101, cb.TEXT), cb.item("b", "b", 0, 1100, cb.TEXT),
                 cb.item("c", "c", 0, 500, cb.TEXT), cb.item("d", "d", 0, 800, cb.TEXT),
                 cb.item("e", "e", 0, 10, cb.TEXT)]
        by = {i["id"]: i for i in cb.trend(items, base, 0.10)}
        self.assertTrue(by["a"]["grew"])
        self.assertFalse(by["b"]["grew"])  # exactly 10%: not flagged
        self.assertNotIn("growth", by["c"])
        self.assertEqual(by["d"]["growth"], -0.2)
        self.assertFalse(by["d"]["grew"])
        self.assertNotIn("previous_tokens", by["e"])
        self.assertEqual(cb.trend(items, None, 0.1), items)


class SnapshotTest(unittest.TestCase):
    def fixture_items(self, secret_file):
        rows = [("Codex base prompt", 20000, 5000, ""), ("Host instructions", 2900, 725, ""),
                ("Codex built-in tools", None, 2500, "estimate"), ("MCP tools: browser", 5400, 1688, ""),
                ("Skills list", None, None, "no session yet")]
        return [cb.chat_item("local", "lean", rows),
                cb.chat_item("claude", "full", [("CLI system prompt", None, None, "not measured"),
                                                ("Host instructions", 240000, 60000, "")]),
                cb.file_item("agents_md", "AGENTS.md", [secret_file]),
                cb.item("mcp.nitan", "MCP tools: nitan", None, None, cb.JSON_EST, note="not measured (HTTPError)")]

    def test_format_and_summary(self):
        with tempfile.TemporaryDirectory() as d:
            secret = pathlib.Path(d, "AGENTS.md")
            secret.write_text("TOP-SECRET-CONTENT " * 100)
            items = self.fixture_items(secret)
            base = (TODAY - datetime.timedelta(days=7),
                    {"items": [{"id": "chat.lean.local", "tokens": 8000}]})
            snap = cb.build(items, cb.load_budgets(), TODAY, base, "America/Los_Angeles",
                            now=datetime.datetime(2026, 12, 6, 12, tzinfo=datetime.timezone.utc))
        text = json.dumps(snap)
        self.assertNotIn("TOP-SECRET", text)
        self.assertEqual(json.loads(text), snap)
        self.assertEqual(snap["version"], 1)
        self.assertEqual(snap["date"], "2026-12-06")
        self.assertEqual(snap["generated_at"], "2026-12-06T12:00:00Z")
        self.assertEqual(snap["baseline"], {"date": "2026-11-29", "days": 7})
        by = {i["id"]: i for i in snap["items"]}
        lean = by["chat.lean.local"]
        self.assertEqual(lean["tokens"], 5000 + 725 + 2500 + 1688)
        self.assertTrue(lean["partial"])
        self.assertEqual([p["estimator"] for p in lean["parts"]], ["chars/4", "chars/4", "fixed estimate", "chars/3.2", None])
        self.assertTrue(lean["grew"])
        self.assertEqual(by["agents_md"]["estimator"], "chars/4")
        self.assertEqual(by["agents_md"]["tokens"], len("TOP-SECRET-CONTENT " * 100) // 4)
        self.assertEqual(snap["summary"]["red"], ["chat.full.claude"])
        self.assertEqual(snap["summary"]["grew"], ["chat.lean.local"])
        self.assertIn("mcp.nitan: HTTPError", snap["summary"]["not_measured"])
        self.assertIn("chat.full.claude: CLI system prompt", snap["summary"]["not_measured"])
        for it in snap["items"]:
            self.assertTrue({"id", "label", "chars", "tokens", "estimator", "measured", "status"} <= set(it))
        out = cb.summary(snap, "/r/2026-12-06.json")
        self.assertTrue(out.startswith("**Context budget 2026-12-06** → 1 red"))
        self.assertIn("**Compared with** → 2026-11-29 (7 days earlier): 1 grew over 10%", out)
        self.assertIn("**Chat full (claude)** → 60.0K tokens · red", out)
        self.assertIn("**Not measured** → mcp.nitan: HTTPError; chat.lean.local: Skills list; chat.full.claude: CLI system prompt\n", out)
        self.assertIn("**Snapshot** → /r/2026-12-06.json", out)
        self.assertNotIn("|", out)
        for line in out.splitlines():
            self.assertRegex(line, r"^\*\*[^*]+\*\* → ")

    def test_main_writes_and_checks(self):
        red = [cb.item("mcp.big", "MCP tools: big", 32000, 10000, cb.JSON_EST)]
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cb.host_config, "owner_tz_name", return_value="America/Los_Angeles"), \
                mock.patch.object(cb.host_config, "settings", return_value={}), \
                mock.patch("builtins.print"):
            with mock.patch.object(cb, "measure_all", return_value=[dict(i) for i in red]):
                self.assertEqual(cb.main(["--out-dir", d, "--no-live"]), 0)
            with mock.patch.object(cb, "measure_all", return_value=[dict(i) for i in red]):
                self.assertEqual(cb.main(["--out-dir", d, "--no-live", "--check"]), 1)
            files = list(pathlib.Path(d).glob("*.json"))
            self.assertEqual(len(files), 1)
            self.assertRegex(files[0].name, r"^\d{4}-\d{2}-\d{2}\.json$")
            self.assertEqual(json.loads(files[0].read_text())["summary"]["red"], ["mcp.big"])

    def test_measure_all_offline(self):
        calls = []

        def tool_chars(server):
            calls.append(server["name"])
            if server["name"] == "nitan":
                raise OSError("down")
            return 4000

        with tempfile.TemporaryDirectory() as home, mock.patch.dict("os.environ", {"RA_MEMORY_DIR": home}):
            home = pathlib.Path(home)
            for d in (".claude", ".codex-local"):
                (home / d).mkdir()
            (home / "MEMORY.md").write_text("- [x](x.md) — y\n")
            items = cb.measure_all({}, live=True, home=home, tool_chars=tool_chars)
        by = {i["id"]: i for i in items}
        self.assertEqual(by["chat.full.codex"]["note"], "not installed")
        self.assertIn("chat.full.claude", by)
        self.assertIn("chat.lean.local", by)
        self.assertNotIn("chat.lean.claude", by)
        self.assertEqual(len(calls), len(set(calls)))  # each server asked once
        mcp = [i for i in items if i["id"].startswith("mcp.")]
        self.assertTrue(mcp)
        self.assertEqual(by["mcp.nitan"]["note"], "not measured (OSError)")
        self.assertEqual(by["mcp.browser"]["tokens"], 1250)
        claude_parts = {p["part"]: p for p in by["chat.full.claude"]["parts"]}
        self.assertFalse(claude_parts["CLI system prompt"]["measured"])
        self.assertEqual(claude_parts["Memory index (CLI's own)"]["chars"], len("- [x](x.md) — y\n"))
        self.assertEqual(by["memory_index"]["chars"], len("- [x](x.md) — y\n"))
        self.assertGreater(by["dev_job"]["tokens"], by["agents_md"]["tokens"])
        # The host instructions alone, and the on-demand tool files listed but never in a chat total.
        self.assertLess(by["host_instructions.lean"]["tokens"], by["host_instructions.full"]["tokens"])
        tools = by["host_tools"]
        self.assertIn("tasks.md", [p["part"] for p in tools["parts"]])
        self.assertIn("not in the chat totals", tools["note"])
        self.assertEqual(tools["status"] if "status" in tools else "no budget", "no budget")
        full_parts = {p["part"]: p for p in by["chat.full.claude"]["parts"]}
        self.assertEqual(full_parts["Host instructions"]["chars"], by["host_instructions.full"]["chars"])
        self.assertFalse(any(p["part"].endswith(".md") for p in by["chat.full.claude"]["parts"]))


class RepoBudgetTest(unittest.TestCase):
    """Fails validation when a PR pushes the repo's static context over budget (static files only)."""

    def test_lean_static_parts_under_lean_budget(self):
        budgets = cb.load_budgets()
        limit = cb.rule_for("chat.lean.local", budgets)["effective_green_max"]
        self.assertLessEqual(cb.static_lean("local"), limit)

    def test_host_instructions_core_under_green(self):
        # The always-loaded core stays small: a tool's detail goes in lib/prompts/host-tools/<name>.md.
        budgets = cb.load_budgets()
        for profile in ("full", "lean"):
            with self.subTest(profile):
                rule = cb.rule_for(f"host_instructions.{profile}", budgets)
                self.assertLessEqual(cb.ps.tokens(len(cb.instructions_text(profile))), rule["effective_green_max"])

    def test_agents_md_under_red(self):
        # Only red fails: AGENTS.md is in the yellow band today (~12K tokens).
        rule = cb.rule_for("agents_md", cb.load_budgets())
        self.assertLessEqual(cb.ps.tokens(len(cb.AGENTS_MD.read_text())), rule["yellow_max"])


if __name__ == "__main__":
    unittest.main()
