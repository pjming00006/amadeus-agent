"""lib/skills.py: repo skills (host/skills/<name>/) installed into every provider's skills dir,
idempotent, replacing a hand-made copy/symlink safely (backup when it differs), never touching
other skills (claude.ai's synced/, codex's .system/). Plus the repo's own skills: valid and
executable scripts, award-trip-search's rank_trips.py ranking and output formats, and
flight-price-baseline's summarize_fares.py summary.
"""

import os
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import support
from support import LIB, ROOT
from ra_common import instance_switches

import skills

PROVIDER = "ACCOUNT_ENV={env}\nACCOUNT_DIR={dir}\nACCOUNT_BINDINGS=multi\nSKILLS_DIR=skills\n"


class TempRoot(unittest.TestCase):
    """A fake RA_ROOT with providers alpha (dir .alpha) + beta (.beta) and one skill 'demo'."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = pathlib.Path(tmp.name) / "home"
        self.root = pathlib.Path(tmp.name) / "ra"
        self.home.mkdir()
        support.write_provider(self.root, "alpha", PROVIDER.format(env="ALPHA_HOME", dir=".alpha"))
        support.write_provider(self.root, "beta", PROVIDER.format(env="BETA_HOME", dir=".beta"))
        support.write_provider(self.root, "plain", "ACCOUNT_ENV=PLAIN_HOME\nACCOUNT_DIR=.plain\n")
        self.src = self.root / "skills/demo"
        (self.src / "scripts").mkdir(parents=True)
        (self.src / "SKILL.md").write_text("---\nname: demo\n---\nv1\n")
        (self.src / "scripts/run.py").write_text("print('hi')\n")
        os.chmod(self.src / "scripts/run.py", 0o755)

    def install(self, *providers):
        with mock.patch.object(skills, "log") as log:
            errors = skills.install(providers or ("alpha", "beta"), home=self.home, root=self.root)
        self.logged = [c.args[0] for c in log.call_args_list]
        return errors

    def dst(self, provider="alpha"):
        return self.home / f".{provider}/skills/demo"

    def backups(self, provider="alpha"):
        d = self.home / f".{provider}/skills-backup"
        return sorted(d.iterdir()) if d.is_dir() else []


class InstallTest(TempRoot):
    def test_fresh_install_into_every_opted_in_provider(self):
        self.assertEqual(self.install("alpha", "beta", "plain", "unknown"), 0)
        for p in ("alpha", "beta"):
            self.assertEqual((self.dst(p) / "SKILL.md").read_text(), "---\nname: demo\n---\nv1\n")
            self.assertTrue(os.access(self.dst(p) / "scripts/run.py", os.X_OK))
            self.assertFalse(self.dst(p).is_symlink(), "a real copy, not a link into the bundle")
        self.assertFalse((self.home / ".plain").exists(), "provider without SKILLS_DIR is skipped")
        self.assertEqual(os.listdir(self.home / ".alpha/skills"), ["demo"], "no temp dirs left")

    def test_idempotent(self):
        self.install()
        before = os.stat(self.dst() / "SKILL.md").st_mtime_ns
        self.assertEqual(self.install(), 0)
        self.assertEqual(self.logged, [], "second run changes nothing")
        self.assertEqual(os.stat(self.dst() / "SKILL.md").st_mtime_ns, before)
        self.assertEqual(self.backups(), [])

    def test_mode_drift_is_fixed_without_backup(self):
        self.install()
        os.chmod(self.dst() / "scripts/run.py", 0o644)
        self.install()
        self.assertTrue(os.access(self.dst() / "scripts/run.py", os.X_OK))
        self.assertEqual(self.backups(), [])

    def test_differing_manual_copy_is_backed_up_and_replaced(self):
        self.dst().mkdir(parents=True)
        (self.dst() / "SKILL.md").write_text("edited on the host\n")
        (self.dst() / "notes.txt").write_text("extra\n")
        self.assertEqual(self.install("alpha"), 0)
        self.assertEqual((self.dst() / "SKILL.md").read_text(), "---\nname: demo\n---\nv1\n")
        self.assertFalse((self.dst() / "notes.txt").exists())
        [bak] = self.backups()
        self.assertTrue(bak.name.startswith("demo-"))
        self.assertEqual((bak / "SKILL.md").read_text(), "edited on the host\n")
        self.assertEqual((bak / "notes.txt").read_text(), "extra\n")
        self.assertTrue(any("backup" in m for m in self.logged), self.logged)

    def test_repo_update_replaces_old_install_with_backup(self):
        self.install("alpha")
        (self.src / "SKILL.md").write_text("v2\n")
        self.install("alpha")
        self.assertEqual((self.dst() / "SKILL.md").read_text(), "v2\n")
        self.assertEqual(len(self.backups()), 1)
        self.install("alpha")
        self.assertEqual(len(self.backups()), 1, "unchanged on the next run")

    def test_identical_symlink_is_replaced_without_backup(self):
        """Like the old ~/.codex/skills/<name> -> ~/.claude/skills/<name> link."""
        self.install("alpha")
        (self.home / ".beta/skills").mkdir(parents=True)
        self.dst("beta").symlink_to(self.dst("alpha"))
        self.install("beta")
        self.assertFalse(self.dst("beta").is_symlink())
        self.assertTrue((self.dst("beta") / "SKILL.md").is_file())
        self.assertEqual(self.backups("beta"), [])
        self.assertTrue((self.dst("alpha") / "SKILL.md").is_file(), "the link's target is untouched")

    def test_differing_or_broken_symlink_is_backed_up_as_a_link(self):
        other = self.home / "elsewhere"
        other.mkdir()
        (other / "SKILL.md").write_text("other\n")
        (self.home / ".alpha/skills").mkdir(parents=True)
        self.dst().symlink_to(other)
        (self.home / ".beta/skills").mkdir(parents=True)
        self.dst("beta").symlink_to(self.home / "missing")
        self.assertEqual(self.install(), 0)
        for p in ("alpha", "beta"):
            self.assertFalse(self.dst(p).is_symlink())
            [bak] = self.backups(p)
            self.assertTrue(bak.is_symlink(), "the link itself is kept, not its target")
        self.assertEqual((other / "SKILL.md").read_text(), "other\n", "link target never touched")

    def test_file_in_the_way_is_backed_up(self):
        (self.home / ".alpha/skills").mkdir(parents=True)
        self.dst().write_text("stray file\n")
        self.install("alpha")
        self.assertTrue((self.dst() / "SKILL.md").is_file())
        [bak] = self.backups()
        self.assertEqual(bak.read_text(), "stray file\n")

    def test_other_skills_are_never_touched(self):
        base = self.home / ".alpha/skills"
        for name in ("synced/foo", ".system/bar", "mine"):
            (base / name).mkdir(parents=True)
            (base / name / "SKILL.md").write_text(name)
        self.install("alpha")
        self.assertEqual(sorted(os.listdir(base)), [".system", "demo", "mine", "synced"])
        for name in ("synced/foo", ".system/bar", "mine"):
            self.assertEqual((base / name / "SKILL.md").read_text(), name)

    def test_reserved_or_bad_names_are_refused(self):
        for bad in ("synced", "Bad Name"):
            with self.subTest(bad=bad):
                d = self.root / "skills" / bad
                d.mkdir()
                (d / "SKILL.md").write_text("x")
                self.assertEqual(self.install("alpha"), 1)
                self.assertFalse((self.home / ".alpha/skills/synced/SKILL.md").exists())
                (d / "SKILL.md").unlink()
                d.rmdir()

    def test_dir_without_skill_md_is_ignored(self):
        (self.root / "skills/notes").mkdir()
        self.install("alpha")
        self.assertFalse((self.home / ".alpha/skills/notes").exists())


class WorkAccountTest(TempRoot):
    def test_linked_work_dir_is_covered_by_personal(self):
        (self.home / ".alpha/skills").mkdir(parents=True)
        (self.home / ".alpha-work").mkdir()
        (self.home / ".alpha-work/skills").symlink_to(self.home / ".alpha/skills")
        self.assertEqual(skills.targets(["alpha"], home=self.home, root=self.root),
                         [self.home / ".alpha/skills"])
        self.install("alpha")
        self.assertTrue((self.home / ".alpha-work/skills/demo/SKILL.md").is_file())

    def test_real_work_skills_dir_gets_its_own_copy(self):
        (self.home / ".alpha-work/skills").mkdir(parents=True)
        self.install("alpha")
        self.assertTrue((self.home / ".alpha-work/skills/demo/SKILL.md").is_file())
        self.assertFalse((self.home / ".alpha-work/skills").is_symlink())

    def test_missing_work_dir_is_not_created(self):
        self.install("alpha")
        self.assertFalse((self.home / ".alpha-work").exists())


class StatusAndCliTest(TempRoot):
    def test_status(self):
        lines = skills.status(["alpha"], home=self.home, root=self.root)
        self.assertEqual(lines, [f"demo: {self.dst()} missing"])
        self.install("alpha")
        self.assertTrue(skills.status(["alpha"], home=self.home, root=self.root)[0].endswith(" ok"))
        (self.dst() / "SKILL.md").write_text("edited")
        self.assertIn("differs", skills.status(["alpha"], home=self.home, root=self.root)[0])

    def test_mcp_policy_filters_a_partial_skill_and_removes_stale_skills(self):
        policy = self.root / "instance.json"
        host = ROOT / "host"
        with (mock.patch.object(instance_switches, "PATH", policy),
              mock.patch.object(instance_switches, "_protected", return_value=True),
              mock.patch.object(skills.tracing, "write_action") as trace_action):
            self.assertEqual(skills.install(["claude", "codex"], home=self.home, root=host), 0)
            policy.write_text('{"mcp": {"enabled": ["browser"]}}')
            self.assertEqual(skills.install(["claude"], home=self.home, root=host), 0)
            for account in (".claude", ".codex"):
                installed = self.home / account / "skills"
                self.assertFalse((installed / "award-trip-search").exists())
                self.assertFalse((installed / "flight-price-baseline").exists())
                rendered = (installed / "web-ladder/SKILL.md").read_text()
                self.assertIn("browser_open", rendered)
                self.assertNotIn("laptop", rendered)
                self.assertTrue((installed / "job-routing").is_dir())
            trace_action.assert_any_call("agentctl", "mcp.skill.disable", "ok")
            policy.write_text('{"mcp": {"enabled": []}}')
            self.assertEqual(skills.install(["claude"], home=self.home, root=host), 0)
            self.assertFalse((self.home / ".claude/skills/web-ladder").exists())

    def test_cli_installs_the_repo_skills_for_claude_and_codex(self):
        """End to end with the real host/ tree: what agentctl install runs."""
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        for _ in range(2):
            p = subprocess.run(support.tool_argv(LIB / "skills.py", "install", "claude", "codex"),
                               capture_output=True, text=True, env=env)
            self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "", "second run is quiet")
        for d in (".claude", ".codex"):
            script = self.home / d / "skills/award-trip-search/scripts/rank_trips.py"
            self.assertTrue(os.access(script, os.X_OK), script)
        p = subprocess.run(support.tool_argv(LIB / "skills.py", "status", "claude", "codex"),
                           capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.count(" ok\n"), 2 * (len(skills.repo_skills()) - 1), p.stdout)
        self.assertEqual(p.stdout.count(" disabled\n"), 2, p.stdout)

    def test_vault_skill_is_rendered_and_removed_from_old_accounts(self):
        policy = self.root / "instance.json"
        vault = {"enabled": True, "repo": "owner/travel-notes", "clone_path": "/srv/travel notes"}
        host = ROOT / "host"
        with (mock.patch.object(instance_switches, "PATH", policy),
              mock.patch.object(instance_switches, "_protected", return_value=True),
              mock.patch.object(skills.tracing, "write_action") as trace_action):
            policy.write_text(json.dumps({"vault": vault}))
            self.assertEqual(skills.install(["claude", "codex"], home=self.home, root=host), 0)
            for account in (".claude", ".codex"):
                rendered = (self.home / account / "skills/flight-price-baseline/SKILL.md").read_text()
                self.assertIn(vault["clone_path"], rendered)
                self.assertIn("travel-notes", rendered)
                self.assertNotIn("{VAULT_", rendered)
            policy.write_text('{"vault": {"enabled": false}}')
            self.assertEqual(skills.install(["claude"], home=self.home, root=host), 0)
            for account in (".claude", ".codex"):
                self.assertFalse((self.home / account / "skills/flight-price-baseline").exists())
                [backup] = (self.home / account / "skills-backup").glob("flight-price-baseline-*")
                self.assertIn(vault["clone_path"], (backup / "SKILL.md").read_text())
            self.assertEqual(trace_action.call_args_list, [mock.call("agentctl", "vault.skill.disable", "ok")] * 2)


class WiringTest(unittest.TestCase):
    def test_agentctl_installs_skills_before_linking_work_accounts(self):
        text = (ROOT / "host/bin/agentctl").read_text()
        body = re.search(r"^cmd_install\(\) \{\n(.*?)^\}", text, re.S | re.M).group(1)
        self.assertLess(body.index("ensure_skills"), body.index("refresh_work_accounts"))
        self.assertIn('python3 -I "$1/lib/skills.py" install', text)

    def test_claude_and_codex_opt_in_and_share_skills_with_work(self):
        for p in ("claude", "codex"):
            text = (ROOT / f"host/providers/{p}/provider.sh").read_text()
            self.assertEqual(skills.skills_subdir(p), "skills")
            self.assertRegex(text, r"share_into [^\n]*\bskills\b")


class RepoSkillsTest(unittest.TestCase):
    def test_repo_skills_are_valid(self):
        found = skills.repo_skills()
        self.assertIn("award-trip-search", found)
        for name, d in found.items():
            with self.subTest(skill=name):
                head = (d / "SKILL.md").read_text().split("---")
                self.assertEqual(head[0], "", "SKILL.md starts with front matter")
                self.assertRegex(head[1], rf"(?m)^name: {re.escape(name)}$")
                self.assertRegex(head[1], r"(?m)^description: \S")
                for script in (d / "scripts").glob("*") if (d / "scripts").is_dir() else []:
                    self.assertTrue(os.access(script, os.X_OK), f"{script} must be executable")


RANK = ROOT / "host/skills/award-trip-search/scripts/rank_trips.py"
HEADER = "dir\tdate\tdep\tarr\tflight\tcarrier\torigin\tdest\tcabin\tmiles\ttaxes\tseats\tage_min\tref\n"


class RankTripsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tsv = pathlib.Path(tmp.name) / "cands.tsv"

    def rank(self, rows, *args):
        self.tsv.write_text(HEADER + textwrap.dedent(rows).lstrip())
        p = subprocess.run([sys.executable, "-I", str(RANK), str(self.tsv), *args],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    @staticmethod
    def row(d, date, flight, miles, age=0, ref=""):
        o, t = ("SFO", "HNL") if d == "out" else ("HNL", "SFO")
        return f"{d}\t{date}\t08:00\t11:00\t{flight}\tAS\t{o}\t{t}\teconomy\t{miles}\t5.60\t4\t{age}\t{ref}\n"

    def test_gap_filter_is_inclusive(self):
        rows = (self.row("out", "2026-12-01", "AS1", 10000)
                + self.row("ret", "2026-12-05", "AS4", 10000)    # gap 4: too short
                + self.row("ret", "2026-12-06", "AS5", 10000)    # gap 5: min, kept
                + self.row("ret", "2026-12-10", "AS9", 10000)    # gap 9: max, kept
                + self.row("ret", "2026-12-11", "AS10", 10000))  # gap 10: too long
        out = self.rank(rows, "--min-gap", "5", "--max-gap", "9")
        self.assertIn("AS5", out)
        self.assertIn("AS9", out)
        self.assertNotIn("AS4", out)
        self.assertNotIn("AS10", out)
        self.assertIn("共 2 个", out)
        out = self.rank(self.row("out", "2026-12-01", "AS1", 1) + self.row("ret", "2026-12-05", "AS4", 1),
                        "--min-gap", "5", "--max-gap", "9")
        self.assertIn("NO_RESULTS", out)

    def test_freshness_penalty_changes_the_order(self):
        rows = (self.row("out", "2026-12-01", "OLD1", 10000, age=2 * 1440)    # cheapest but 2 days old
                + self.row("out", "2026-12-02", "NEW1", 11000, age=10)
                + self.row("ret", "2026-12-08", "RET1", 10000, age=10))

        def order(out):
            return sorted(("OLD1", "NEW1"), key=out.index)

        self.assertEqual(order(self.rank(rows, "--min-gap", "5", "--max-gap", "9", "--fresh-k", "0")),
                         ["OLD1", "NEW1"], "without the penalty: fewest miles first")
        self.assertEqual(order(self.rank(rows, "--min-gap", "5", "--max-gap", "9")),
                         ["NEW1", "OLD1"], "default penalty (1.5k/day): fresh data first")

    def test_telegram_and_markdown_formats(self):
        rows = (self.row("out", "2026-12-01", "AS1", 10000, ref="o1")
                + self.row("ret", "2026-12-07", "AS2", 12500, ref="r1"))
        tg = self.rank(rows, "--min-gap", "5", "--max-gap", "9")
        self.assertIn("> **🥇 22.5k + $11 · 住 6 天 · AS**", tg)
        self.assertIn("> 去 12/01 SFO→HNL · 10k", tg)
        self.assertIn("> 08:00–11:00 · AS2", tg)
        self.assertIn("> 💡 总里程最低", tg)
        self.assertIn("REFS (for get_flight_details links): #1:o1/r1", tg)
        md = self.rank(rows, "--min-gap", "5", "--max-gap", "9", "--format", "markdown")
        self.assertIn("| # | 段 | 日期 | 时间 | 航线 | 航班 | 里程 | 合计 |", md)
        self.assertIn("| 1 | 去 | 12/01 | 08:00–11:00 | SFO→HNL | AS1 | 10k | 22.5k+$11 |", md)
        self.assertIn("|  | 回 | 12/07 | 08:00–11:00 | HNL→SFO | AS2 | 12.5k |  |", md)
        self.assertIn("- **#1** AS · 排序分 22.5k · 总里程最低", md)
        self.assertNotIn("> ", md)


if __name__ == "__main__":
    unittest.main()


SUMMARIZE = ROOT / "host/skills/flight-price-baseline/scripts/summarize_fares.py"


class SummarizeFaresTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tsv = pathlib.Path(tmp.name) / "fares.tsv"

    def run_it(self, rows, *args):
        self.tsv.write_text("route\tdepart\treturn\tprice\n" + rows)
        p = subprocess.run([sys.executable, "-I", str(SUMMARIZE), str(self.tsv), "--asof", "2026-11-29 23:10 PT",
                            *args], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_months_gaps_rule_of_thumb_and_raw_rows(self):
        rows = ("HNL\t2026-12-02\t2026-12-08\t667\n"
                "HNL\t2026-12-30\t2027-01-05\t491\n"
                "HNL\t2026-12-30\t2027-01-05\t520\n"      # duplicate: lowest kept
                "HNL\t2027-02-10\t2027-02-16\t317\n"
                "DEN\t2027-01-19\t2027-01-23\t122\n")
        out = self.run_it(rows, "--start", "2026-12-01", "--end", "2027-02-28",
                          "--label", "HNL=Honolulu (HNL), 6-night round trip")
        self.assertIn("## Honolulu (HNL), 6-night round trip (as of 2026-11-29 23:10 PT)", out)
        self.assertIn("- **Dec 2026:** $491–667, typical $579 (2 dates). Cheapest: 12/30–1/5 $491, 12/2–12/8 $667",
                      out)
        self.assertIn("**No data for:** Jan 2027", out)
        self.assertIn("**Cheapest overall:** 2/10–2/16 **$317**", out)
        self.assertIn("> 2026-12-30 2027-01-05 491", out)
        self.assertNotIn(" 520", out)
        self.assertLess(out.index("## Honolulu"), out.index("## DEN"), "routes in input order")
        self.assertIn("**No data for:** Dec 2026, Feb 2027", out.split("## DEN")[1])

    def test_no_rows(self):
        self.assertIn("NO_RESULTS", self.run_it(""))
