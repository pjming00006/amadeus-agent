"""Offline tests for the shared agent memory: host/lib/shared-memory.sh (run against a
temporary HOME) and host/lib/agent_memory.py (the section non-native providers get).

Run: make test   (or: python -m unittest discover -s tests)
"""

import contextlib
import io
import json
import os
import pathlib
import re
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock

from support import LIB
import agent_memory  # noqa: E402
from ra_common import instance_switches  # noqa: E402

SCRIPT = LIB / "shared-memory.sh"


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class SharedMemoryScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self.tmp.name)
        self.mem = self.home / "agent-memory"
        self.projects = self.home / ".claude/projects"

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, *args):
        env = {k: v for k, v in os.environ.items() if k != "RA_MEMORY_DIR"}
        env["HOME"] = str(self.home)
        p = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stderr

    def test_fresh_home_sets_setting_and_keeps_other_keys(self):
        write(self.home / ".claude/settings.json", json.dumps({"theme": "dark", "permissions": {"allow": ["x"]}}))
        self.run_script()
        s = json.loads((self.home / ".claude/settings.json").read_text())
        self.assertEqual(s["autoMemoryDirectory"], str(self.mem))
        self.assertEqual(s["theme"], "dark")
        self.assertEqual(s["permissions"], {"allow": ["x"]})
        self.assertTrue((self.mem / "MEMORY.md").exists())
        # Nothing to share yet: no instructions file is invented.
        self.assertFalse((self.mem / "INSTRUCTIONS.md").exists())
        self.assertFalse((self.home / ".claude/CLAUDE.md").exists())
        self.assertFalse((self.home / ".codex/AGENTS.md").exists())

    def test_missing_settings_file_is_created(self):
        self.run_script()
        s = json.loads((self.home / ".claude/settings.json").read_text())
        self.assertEqual(s, {"autoMemoryDirectory": str(self.mem)})

    def test_invalid_settings_left_alone(self):
        write(self.home / ".claude/settings.json", "not json")
        err = self.run_script()
        self.assertEqual((self.home / ".claude/settings.json").read_text(), "not json")
        self.assertIn("not a JSON object", err)

    def test_migration_merges_without_loss(self):
        # Claude's project slug: the path with every non-alphanumeric character turned into "-".
        slug = re.sub(r"[^A-Za-z0-9]", "-", str(self.home / "workspace"))
        main = self.projects / slug / "memory"
        other = self.projects / "-aaa-sorts-first/memory"  # migrated after main anyway
        third = self.projects / "-tmp/memory"
        write(main / "a.md", "A")
        write(main / "same.md", "S")
        write(main / "clash.md", "main version")
        write(main / "MEMORY.md", "- [A](a.md) — a\n- [Same](same.md) — s\n- [Clash](clash.md) — main\n")
        write(other / "b.md", "B")
        write(other / "same.md", "S")
        write(other / "clash.md", "other version")
        write(other / "MEMORY.md", "- [Same](same.md) — s again\n- [B](b.md) — b\n- [Clash](clash.md) — other")
        third.mkdir(parents=True)  # empty memory dir

        err = self.run_script()

        self.assertEqual((self.mem / "a.md").read_text(), "A")
        self.assertEqual((self.mem / "b.md").read_text(), "B")
        self.assertEqual((self.mem / "same.md").read_text(), "S")
        clash = {p.name: p.read_text() for p in self.mem.glob("clash*.md")}
        self.assertEqual(sorted(clash.values()), ["main version", "other version"])
        self.assertEqual(clash["clash.md"], "main version")
        renamed = next(n for n, t in clash.items() if t == "other version")
        self.assertIn("name clash", err)
        archive = self.mem / ".migration" / "aaa-sorts-first.MEMORY.md"
        self.assertIn("- [Same](same.md) — s again", archive.read_text())
        self.assertIn("conflicting index line", err)

        index = (self.mem / "MEMORY.md").read_text().splitlines()
        self.assertEqual(index, [
            "- [A](a.md) — a",
            "- [Same](same.md) — s",
            "- [Clash](clash.md) — main",
            "- [B](b.md) — b",
            f"- [Clash]({renamed}) — other",
        ])
        for d in (main, other, third):
            self.assertTrue(d.is_symlink(), d)
            self.assertEqual(os.readlink(d), str(self.mem))

        # Idempotent: a second run changes nothing.
        before = {p.name: p.read_text() for p in self.mem.iterdir() if p.is_file()}
        self.run_script()
        self.assertEqual({p.name: p.read_text() for p in self.mem.iterdir() if p.is_file()}, before)

    def test_instructions_moved_and_linked(self):
        write(self.home / ".claude/CLAUDE.md", "# private\n")
        self.run_script()
        instr = self.mem / "INSTRUCTIONS.md"
        self.assertEqual(instr.read_text(), "# private\n")
        for link in (self.home / ".claude/CLAUDE.md", self.home / ".codex/AGENTS.md"):
            self.assertTrue(link.is_symlink(), link)
            self.assertEqual(os.readlink(link), str(instr))
        self.run_script()  # idempotent
        self.assertEqual((self.home / ".claude/CLAUDE.md").read_text(), "# private\n")

    def test_differing_codex_agents_md_left_alone(self):
        write(self.home / ".claude/CLAUDE.md", "claude\n")
        write(self.home / ".codex/AGENTS.md", "codex\n")
        err = self.run_script()
        self.assertTrue((self.home / ".claude/CLAUDE.md").is_symlink())
        self.assertFalse((self.home / ".codex/AGENTS.md").is_symlink())
        self.assertEqual((self.home / ".codex/AGENTS.md").read_text(), "codex\n")
        self.assertIn("differs", err)

    def test_differing_claude_md_kept_when_instructions_exist(self):
        write(self.mem / "INSTRUCTIONS.md", "shared\n")
        write(self.home / ".claude/CLAUDE.md", "local\n")
        self.run_script()
        self.assertFalse((self.home / ".claude/CLAUDE.md").is_symlink())
        self.assertEqual((self.home / ".claude/CLAUDE.md").read_text(), "local\n")
        self.assertEqual((self.mem / "INSTRUCTIONS.md").read_text(), "shared\n")


    def test_disable_and_reenable_with_standalone_alt_settings(self):
        native = self.projects / "old/memory"
        write(native / "note.md", "Keep this")
        claude = self.home / ".claude"
        write(claude / "settings.json", '{"theme":"dark"}')
        write(claude / "CLAUDE.md", "Shared instructions")
        self.run_script()
        alt = self.home / ".claude-alt"
        write(alt / "settings.json", json.dumps({"autoMemoryDirectory": str(self.mem), "theme": "light"}))
        (alt / "CLAUDE.md").symlink_to(claude / "CLAUDE.md")
        codex_alt = self.home / ".codex-alt/AGENTS.md"
        write(codex_alt, "Separate instructions")
        self.run_script("disabled", "alt")
        self.run_script("disabled", "alt")
        for provider, theme in ((claude, "dark"), (alt, "light")):
            self.assertEqual(json.loads((provider / "settings.json").read_text()), {"theme": theme})
            self.assertFalse((provider / "CLAUDE.md").is_symlink())
        self.assertFalse(native.is_symlink())
        self.assertFalse((self.home / ".codex/AGENTS.md").is_symlink())
        self.assertEqual(codex_alt.read_text(), "Separate instructions")
        self.assertEqual((self.mem / "note.md").read_text(), "Keep this")
        self.assertEqual((self.mem / "INSTRUCTIONS.md").read_text(), "Shared instructions")
        self.run_script("enabled", "alt")
        for provider, theme in ((claude, "dark"), (alt, "light")):
            self.assertEqual(json.loads((provider / "settings.json").read_text()),
                             {"theme": theme, "autoMemoryDirectory": str(self.mem)})

    def test_disable_and_reenable_with_linked_alt_settings(self):
        self.run_script("enabled", "alt")
        main = self.home / ".claude/settings.json"
        alt = self.home / ".claude-alt/settings.json"
        alt.parent.mkdir()
        alt.symlink_to(main)
        self.run_script("disabled", "alt")
        self.assertEqual(json.loads(alt.read_text()), {})
        self.run_script("enabled", "alt")
        self.assertTrue(alt.is_symlink())
        self.assertEqual(json.loads(alt.read_text()), {"autoMemoryDirectory": str(self.mem)})

    def test_only_listed_accounts_are_touched(self):
        """The script handles the default dirs plus the account names agentctl passes; a bad name is ignored."""
        self.run_script("enabled")
        other = self.home / ".claude-other/settings.json"
        write(other, json.dumps({"autoMemoryDirectory": str(self.mem)}))
        self.assertIn("ignoring account name '../x'", self.run_script("disabled", "alt", "../x"))
        self.assertEqual(json.loads(other.read_text()), {"autoMemoryDirectory": str(self.mem)}, "not listed")

    def test_fresh_disabled_install_does_not_create_shared_memory(self):
        self.run_script("disabled")
        self.assertFalse(self.mem.exists())
        self.assertFalse((self.home / ".claude").exists())


class MemorySection(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get("RA_MEMORY_DIR")
        os.environ["RA_MEMORY_DIR"] = self.tmp.name

    def tearDown(self):
        if self.old is None:
            os.environ.pop("RA_MEMORY_DIR", None)
        else:
            os.environ["RA_MEMORY_DIR"] = self.old
        self.tmp.cleanup()

    def test_claude_is_native(self):
        self.assertTrue(agent_memory.native_memory("claude"))
        self.assertEqual(agent_memory.with_memory("claude", "base"), "base")

    def test_codex_gets_section_with_fresh_index(self):
        self.assertFalse(agent_memory.native_memory("codex"))
        out = agent_memory.with_memory("codex", "base")
        self.assertTrue(out.startswith("base\n\n# Memory"))
        self.assertIn(f"`{self.tmp.name}/`", out)
        self.assertIn("(empty: no memories yet)", out)
        pathlib.Path(self.tmp.name, "MEMORY.md").write_text("- [X](x.md) — the x fact\n")
        out = agent_memory.with_memory("codex", "base")
        self.assertIn("- [X](x.md) — the x fact", out)
        self.assertNotIn("{INDEX}", out)
        self.assertNotIn("{MEMORY_DIR}", out)

    def test_invalid_utf8_in_index_is_replaced(self):
        pathlib.Path(self.tmp.name, "MEMORY.md").write_bytes(b"- fact \xff\n")
        out = agent_memory.with_memory("codex", "base")
        self.assertIn("- fact \ufffd", out)

    def test_unknown_provider_gets_section(self):
        self.assertIn("# Memory", agent_memory.memory_section("nonexistent"))

    def test_export_includes_hidden_files_and_links_and_is_private(self):
        source = pathlib.Path(self.tmp.name)
        write(source / "MEMORY.md", "Index")
        write(source / ".migration/old.md", "Old file")
        write(source / "unfiltered.tmp", "Temporary file")
        (source / "link").symlink_to("unfiltered.tmp")
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            instance_switches, "load", return_value={"memory": {"enabled": True, "backup": False}}
        ):
            dest = pathlib.Path(directory)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(agent_memory.export_memory(dest), 0)
            archive, = dest.iterdir()
            self.assertRegex(archive.name, r"^agent-memory-\d{4}-\d{2}-\d{2}_\d{6}\.tar\.gz$")
            self.assertIn(str(archive), stdout.getvalue())
            self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
            with tarfile.open(archive) as tar:
                self.assertEqual(tar.extractfile(f"{source.name}/.migration/old.md").read(), b"Old file")
                self.assertEqual(tar.extractfile(f"{source.name}/unfiltered.tmp").read(), b"Temporary file")
                self.assertEqual(tar.getmember(f"{source.name}/link").linkname, "unfiltered.tmp")

    def test_export_refuses_disabled_memory(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            instance_switches, "load", return_value={"memory": {"enabled": False}}
        ):
            dest = pathlib.Path(directory)
            self.assertEqual(agent_memory.export_memory(dest), 3)
            self.assertEqual(list(dest.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
