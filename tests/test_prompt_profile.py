"""Prompt profiles (lib/prompt_profile.py) and scripts/prompt-size.py: the local provider's lean prompt.

- local declares the lean profile; claude/codex stay full; agent_settings.<agent>_prompt_profile overrides
- lean: short instructions that point at the core + tool files, memory rules without the index; full: the core
- the bridge's RA_INSTRUCTIONS follows the profile
- prompt-size.py: parts from a Codex session file, MCP rows per registered server, totals; lean <= ~12K tokens
"""

import importlib.util
import io
import json
import pathlib
import runpy
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import support

support.stub_boto3()
import agent_memory  # noqa: E402
import prompt_profile  # noqa: E402
from chat import turn_core as tb  # noqa: E402

ROOT = support.ROOT


def load_script():
    spec = importlib.util.spec_from_file_location("prompt_size", ROOT / "scripts/prompt-size.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ProfileTest(unittest.TestCase):
    def test_owner_name_memory_by_provider(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict("os.environ", {"RA_MEMORY_DIR": d}), \
                mock.patch.object(prompt_profile.host_config, "settings", return_value={}):
            pathlib.Path(d, "MEMORY.md").write_text("- [Agent name](agent-name-example.md) — Example\n")
            for agent in ("codex", "deepseek"):
                self.assertIn("agent-name-example.md", tb.instructions(agent))
            local = tb.instructions("local")
            self.assertIn(f"{d}/MEMORY.md", local)
            self.assertIn("Read the agent-name entry", local)
            self.assertNotIn("agent-name-example.md", local)
            self.assertTrue(agent_memory.native_memory("claude"))
            self.assertIn("recorded in agent memory", tb.instructions("claude"))
            self.assertEqual(agent_memory.memory_section("claude"), "")
            for agent in ("codex", "deepseek", "local"):
                script = str(ROOT / "host/lib/agent_memory.py")
                with (mock.patch("sys.argv", [script, "instructions", agent]),
                      mock.patch("sys.path", sys.path.copy()),
                      redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit) as exited):
                    runpy.run_path(script, run_name="__main__")
                self.assertEqual(exited.exception.code, 0)
                memory = output.getvalue()
                self.assertIn(f"{d}/MEMORY.md", memory)
                self.assertEqual("agent-name-example.md" in memory, agent != "local")

    def test_declared_and_overridden(self):
        self.assertEqual(prompt_profile.profile("local", {}), "lean")
        self.assertEqual(prompt_profile.profile("claude", {}), "full")
        self.assertEqual(prompt_profile.profile("codex", {}), "full")
        self.assertEqual(prompt_profile.profile("local", {"local_prompt_profile": "full"}), "full")
        self.assertEqual(prompt_profile.profile("codex", {"codex_prompt_profile": "lean"}), "lean")
        self.assertEqual(prompt_profile.profile("local", {"local_prompt_profile": "tiny"}), "lean")  # bad: ignored
        self.assertEqual(prompt_profile.profile("nope", {}), "full")

    def test_lean_instructions_point_at_the_full_rules(self):
        # Compare the base prompts on an install without optional modules.
        with tempfile.TemporaryDirectory() as d, mock.patch.object(prompt_profile, "RA_ROOT", pathlib.Path(d)):
            lean = prompt_profile.instructions("local", "America/Los_Angeles", "Sat 12:00", "/f", {})
            full = prompt_profile.instructions("claude", "America/Los_Angeles", "Sat 12:00", "/f", {})
        self.assertIn(str(prompt_profile.TASKS["full"]), lean)
        self.assertNotRegex(lean, r"\{[A-Z_]+\}")
        self.assertIn("America/Los_Angeles", lean)
        self.assertIn("No Markdown tables", lean)
        self.assertIn(str(prompt_profile.TOOLS_DIR), lean)
        self.assertLess(len(lean), len(full) / 2)
        self.assertEqual(full, prompt_profile.TASKS["full"].read_text().replace("{TIMEZONE}", "America/Los_Angeles")
                         .replace("{NOW}", "Sat 12:00").replace("{FILES_DIR}", "/f")
                         .replace("{MCP_GUIDE}", f"- MCP tools and `sudo ra-homeline`: read {prompt_profile.MCP_GUIDE}.")
                         .replace("{TOOLS_DIR}", str(prompt_profile.TOOLS_DIR)))
        # Every host tool the full rules tell the agent to run is named in the lean list.
        for tool in ("agent-tasks", "agent-dev", "ra-email", "ra-mail", "ra-drive", "ra-calendar", "ra-github",
                     "ra-repo", "ra-app", "ra-gpu", "ra-sleep", "tg-send", "ra-sandbox", "activity", "deploy-logs",
                     "ra-homeline"):
            self.assertIn(tool, lean)
        # The always-on safety rules are in the lean prompt itself, not only behind a section to read.
        self.assertIn("only through\n  `ra-sandbox`, never directly on this host", lean)
        self.assertIn("/tmp/ra-git-<repo>.lock", lean)
        self.assertIn("other agent CLIs", lean)
        # Live tests 2026-12-05: it ran ra-sleep for "turn yourself off" and didn't know where it ran.
        self.assertIn("only the model is on the GPU box", lean)
        self.assertIn("means `sudo ra-gpu stop`, never `ra-sleep`", lean)
        self.assertIn("very last action", lean)
        self.assertIn("max_output_tokens", lean)

    def test_lean_memory_has_no_index(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict("os.environ", {"RA_MEMORY_DIR": d}):
            pathlib.Path(d, "MEMORY.md").write_text("- [Secret pref](x.md) - hook\n")
            lean = agent_memory.memory_section("local", "lean")
            full = agent_memory.memory_section("local", "full")
        self.assertIn(f"{d}/MEMORY.md", lean)
        self.assertIn("Keep project and feature notes out of agent memory", lean)
        self.assertIn("`modified:` timestamp", lean)
        self.assertNotIn("Secret pref", lean)
        self.assertIn("Secret pref", full)
        self.assertNotRegex(lean, r"\{[A-Z_]+\}")

    def test_bridge_instructions_follow_the_profile(self):
        with mock.patch.object(prompt_profile.host_config, "settings", return_value={}):
            local, claude = tb.instructions("local"), tb.instructions("claude")
        self.assertIn("agent-tasks-lean", str(prompt_profile.TASKS["lean"]))
        self.assertLess(len(local), 6000)
        self.assertIn("# Rules for every turn", claude)
        self.assertNotIn("# Rules for every turn", local)
        for text in (local, claude):  # both name the on-demand tool files by absolute path
            self.assertIn(f"{prompt_profile.TOOLS_DIR}/", text)
            self.assertNotIn("# Scheduled tasks (this host)", text)


class PromptSizeTest(unittest.TestCase):
    def setUp(self):
        self.ps = load_script()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = pathlib.Path(tmp.name)
        day = self.home / "sessions/2026/12/06"
        day.mkdir(parents=True)
        lines = [{"type": "session_meta", "payload": {"base_instructions": {"text": "b" * 20000}}},
                 {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": [
                     {"type": "input_text", "text": "x" * 50000},
                     {"type": "input_text", "text": "<skills_instructions>" + "s" * 4000},
                     {"type": "input_text", "text": "<permissions instructions>" + "p" * 600}]}},
                 {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
                     {"type": "input_text", "text": "<environment_context>" + "e" * 2400}]}},
                 {"type": "turn_context", "payload": {}}]
        (day / "rollout-2026-12-06T00-00-00-x.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n")

    def test_session_parts(self):
        parts = self.ps.session_parts(self.ps.newest_session(self.home))
        self.assertEqual(parts["codex_base"], 20000)
        self.assertEqual(parts["skills"], len("<skills_instructions>") + 4000)
        self.assertEqual(parts["context"], len("<permissions instructions>") + 600 + len("<environment_context>") + 2400)
        self.assertEqual(self.ps.session_parts(None), {})

    def test_table_and_lean_budget(self):
        session = self.ps.session_parts(self.ps.newest_session(self.home))
        sizes = {"browser": 5400, "google-flights": 15800, "google-hotels": 7500, "laptop-browser": 5100,
                 "nitan": 5200, "seats-aero": 27500}
        results = {p: self.ps.measure("local", p, session, {}, tool_chars=lambda s: sizes[s["name"]])
                   for p in prompt_profile.PROFILES}
        lean_mcp = [r[0] for r in results["lean"] if r[0].startswith("MCP tools")]
        self.assertEqual(lean_mcp, ["MCP tools: browser"])
        self.assertEqual(len([r for r in results["full"] if r[0].startswith("MCP tools")]), 6)
        total = {p: sum(r[2] or 0 for r in rows) for p, rows in results.items()}
        self.assertLessEqual(total["lean"], 12500)
        self.assertGreater(total["full"], 28673)  # the first live test's refusal
        text = self.ps.table("local", results)
        self.assertIn("Total", text)
        self.assertIn("Codex built-in tools", text)
        self.assertIn("estimate", text)
        offline = self.ps.measure("local", "lean", {}, {}, live=False)
        self.assertIn(("MCP tools: browser", None, None, "not measured (--no-live)"), offline)
        self.assertIn("no session yet", dict((r[0], r[3]) for r in offline)["Codex base prompt"])


if __name__ == "__main__":
    unittest.main()
