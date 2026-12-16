"""Raw CLI log retention (host/lib/raw_log_retention.py + providers/*/retention.py): fake account dirs under a
temporary HOME, the real provider adapters, the owner's setting mocked."""

import io
import json
import os
import pathlib
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from unittest import mock

import support
from support import ROOT

import host_config
import raw_log_retention
from ra_common import Failed, user_settings

HOST = ROOT / "host"
NOW = time.time()
OLD = NOW - 40 * 86400
FRESH = NOW - 2 * 86400
S1 = "11111111-1111-1111-1111-111111111111"
S2 = "22222222-2222-2222-2222-222222222222"
S3 = "33333333-3333-3333-3333-333333333333"


def touch(path, mtime, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.utime(path, (mtime, mtime))
    return path


def age_dirs(top, mtime):
    """Set every dir's own mtime below top (creating files bumps it), deepest first."""
    for dirpath, _, _ in sorted(os.walk(top), key=lambda w: -len(w[0])):
        os.utime(dirpath, (mtime, mtime))


class Retention(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name) / "home"
        self.outside = pathlib.Path(self.tmp.name) / "outside"
        self.home.mkdir()
        self.outside.mkdir()
        self.days = 30
        patcher = mock.patch.object(host_config, "operational_limit", side_effect=self.setting)
        patcher.start()
        self.addCleanup(patcher.stop)

    def setting(self, key, fallback=None):
        self.assertEqual(key, "raw_log_retention_days")
        if isinstance(self.days, Exception):
            raise self.days
        return self.days

    def run_job(self, **kw):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err):
            rc = raw_log_retention.run(home=self.home, root=HOST, now=NOW, out=out, **kw)
        self.stderr = err.getvalue()
        return rc, out.getvalue()

    def event(self, action="prune"):
        events = support.agent_actions(action)
        self.assertTrue(events)
        return events[-1]

    def claude_home(self, name=".claude"):
        c = self.home / name
        project = c / "projects" / "-srv-agent-home"
        self.old_session = [touch(project / f"{S1}.jsonl", OLD), touch(project / S1 / "subagents" / "a.jsonl", OLD),
                            touch(project / S1 / "tool-results" / "r.txt", OLD)]
        self.fresh_session = touch(project / f"{S2}.jsonl", FRESH)
        # An old transcript whose session dir has one fresh file: the whole session stays.
        self.mixed = [touch(project / f"{S3}.jsonl", OLD), touch(project / S3 / "subagents" / "old.jsonl", OLD),
                      touch(project / S3 / "subagents" / "new.jsonl", FRESH)]
        self.old_other = [touch(c / "file-history" / S1 / "v1", OLD), touch(c / "todos" / f"{S1}.json", OLD),
                          touch(c / "debug" / f"{S1}.txt", OLD), touch(c / "plans" / "plan.md", OLD),
                          touch(c / "paste-cache" / "p", OLD), touch(c / "image-cache" / S1 / "i.png", OLD),
                          touch(c / "uploads" / S1 / "u.pdf", OLD), touch(c / "session-env" / S1 / "env", OLD),
                          touch(c / "shell-snapshots" / "snap.sh", OLD), touch(c / "tasks" / S1 / "t.json", OLD)]
        self.fresh_other = [touch(c / "file-history" / S2 / "v1", FRESH), touch(c / "todos" / f"{S2}.json", FRESH)]
        self.never = [touch(c / ".credentials.json", OLD), touch(c / "CLAUDE.md", OLD),
                      touch(c / "history.jsonl", OLD), touch(project / "memory" / "MEMORY.md", OLD),
                      touch(c / "projects" / "notes.jsonl", OLD), touch(c / "other" / "x", OLD),
                      touch(project / "not-a-session.jsonl", OLD)]
        settings = c / "settings.json"
        settings.write_text(json.dumps({"permissions": {"allow": ["Bash(ls)"]}, "hooks": {"Stop": []}}))
        os.utime(settings, (OLD, OLD))
        # Symlinks are never followed: a link in debug/ and a linked project dir, both to old files elsewhere.
        self.target = touch(self.outside / "target.txt", OLD)
        linked = touch(self.outside / "proj" / f"{S1}.jsonl", OLD)
        (c / "debug" / "link.txt").symlink_to(self.target)
        os.symlink(self.outside / "proj", c / "projects" / "linked", target_is_directory=True)
        self.never += [self.target, linked]
        age_dirs(c, OLD)
        return c

    def codex_home(self, name=".codex"):
        x = self.home / name
        self.old_rollout = touch(x / "sessions/2026/10/01" / "rollout-2026-10-01T00-00-00-a.jsonl", OLD, "y" * 10)
        self.fresh_rollout = touch(x / "sessions/2026/12/14" / "rollout-2026-12-14T00-00-00-b.jsonl", FRESH)
        self.old_archived = touch(x / "archived_sessions" / "rollout-2026-09-01T00-00-00-c.jsonl", OLD)
        self.codex_never = [touch(x / "auth.json", OLD), touch(x / "config.toml", OLD),
                            touch(x / "history.jsonl", OLD), touch(x / "sessions" / "notes.txt", OLD)]
        age_dirs(x, OLD)
        return x

    def test_age_cutoff_never_list_and_symlinks(self):
        c = self.claude_home()
        rc, out = self.run_job()
        self.assertEqual(rc, 0, self.stderr)
        self.assertEqual(out, "")
        for p in self.old_session + self.old_other:
            self.assertFalse(p.exists(), p)
        self.assertFalse((c / "projects" / "-srv-agent-home" / S1).exists())
        for p in [self.fresh_session, *self.mixed, *self.fresh_other, *self.never]:
            self.assertTrue(p.exists(), p)
        self.assertTrue((c / "debug" / "link.txt").is_symlink())
        self.assertTrue((c / "projects" / "linked").is_symlink())

    def test_codex_rollouts_and_empty_date_dirs(self):
        x = self.codex_home()
        rc, _ = self.run_job()
        self.assertEqual(rc, 0, self.stderr)
        self.assertFalse(self.old_rollout.exists())
        self.assertFalse(self.old_archived.exists())
        self.assertFalse((x / "sessions/2026/10").exists(), "the emptied date dirs go")
        self.assertTrue(self.fresh_rollout.exists())
        self.assertTrue((x / "sessions").is_dir() and (x / "archived_sessions").is_dir())
        for p in self.codex_never:
            self.assertTrue(p.exists(), p)

    def test_every_account_dir_of_every_provider_once(self):
        self.claude_home(".claude-alt")
        old_work = self.old_session[0]
        for name in (".codex", ".codex-alt", ".codex-deepseek", ".codex-local"):
            touch(self.home / name / "sessions/2026/10/01" / "rollout-old.jsonl", OLD, "z" * 7)
        (self.home / ".claude").symlink_to(self.home / ".claude-alt")  # a linked dir is listed once, by its target
        rc, _ = self.run_job()
        self.assertEqual(rc, 0, self.stderr)
        self.assertFalse(old_work.exists())
        for name in (".codex", ".codex-alt", ".codex-deepseek", ".codex-local"):
            self.assertFalse((self.home / name / "sessions/2026").exists(), name)
        meta = self.event()["meta"]
        self.assertEqual((meta["claude_homes"], meta["codex_homes"]), (1, 4))
        self.assertEqual((meta["codex_files"], meta["codex_bytes"]), (4, 28))
        self.assertEqual(meta["claude_files"], len(self.old_session) + len(self.old_other))

    def test_cleanup_period_set_idempotently_keeping_other_keys(self):
        c = self.claude_home()
        work = self.home / ".claude-alt"
        work.mkdir()
        (work / "settings.json").symlink_to(c / "settings.json")
        self.assertEqual(self.run_job()[0], 0, self.stderr)
        settings = json.loads((c / "settings.json").read_text())
        self.assertEqual(settings, {"permissions": {"allow": ["Bash(ls)"]}, "hooks": {"Stop": []},
                                    "cleanupPeriodDays": 3650})
        self.assertTrue((work / "settings.json").is_symlink(), "written through the alt account's link")
        before = (c / "settings.json").stat().st_mtime_ns
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(raw_log_retention.cli_settings(self.home, HOST), 0)
        self.assertEqual((c / "settings.json").stat().st_mtime_ns, before, "unchanged: not rewritten")
        self.assertNotIn("turned", err.getvalue())
        self.assertEqual(self.event("cli_settings")["outcome"], "ok")

    def test_cleanup_period_on_a_settings_file_it_cant_parse_is_a_failed_home(self):
        c = self.claude_home()
        (c / "settings.json").write_text("[1, 2]")
        self.codex_home()
        rc, _ = self.run_job()
        self.assertEqual(rc, 1)
        self.assertEqual((c / "settings.json").read_text(), "[1, 2]")
        self.assertFalse(self.old_session[0].exists(), "the prune still runs")
        self.assertFalse(self.old_rollout.exists())

    def test_one_failed_home_doesnt_stop_the_others(self):
        c = self.claude_home()
        self.codex_home()
        (c / "projects").chmod(0)
        self.addCleanup((c / "projects").chmod, 0o755)
        if os.access(c / "projects", os.R_OK):
            self.skipTest("running as root: permissions don't fail")
        rc, _ = self.run_job()
        self.assertEqual(rc, 1)
        self.assertFalse(self.old_rollout.exists(), "the codex dir was still pruned")
        ev = self.event()
        self.assertEqual((ev["outcome"], ev["reason"]), ("error", "home_failed"))
        self.assertEqual((ev["meta"]["homes_failed"], ev["meta"]["claude_errors"]), (1, 1))

    def test_session_with_an_unreadable_part_is_kept(self):
        c = self.claude_home()
        hidden = c / "projects" / "-srv-agent-home" / S1 / "subagents"
        hidden.chmod(0)
        self.addCleanup(hidden.chmod, 0o755)
        if os.access(hidden, os.R_OK):
            self.skipTest("running as root: permissions don't fail")
        rc, _ = self.run_job()
        self.assertEqual(rc, 1)
        self.assertTrue(self.old_session[0].exists(), "it might hold a fresh file")
        self.assertFalse(self.old_other[0].exists(), "the rest of the dir is still pruned")
        self.assertEqual(self.event()["meta"]["claude_errors"], 1)

    def test_dry_run_prints_and_changes_nothing(self):
        c = self.claude_home()
        self.codex_home()
        settings = (c / "settings.json").read_text()
        rc, out = self.run_job(dry_run=True)
        self.assertEqual(rc, 0, self.stderr)
        listed = set(out.splitlines())
        self.assertIn(str(self.old_session[0]), listed)
        self.assertIn(str(self.old_rollout), listed)
        self.assertNotIn(str(self.fresh_session), listed)
        self.assertIn("would delete", self.stderr)
        for p in self.old_session + self.old_other + [self.old_rollout]:
            self.assertTrue(p.exists(), p)
        self.assertTrue((c / "projects" / "-srv-agent-home" / S1).is_dir())
        self.assertEqual((c / "settings.json").read_text(), settings)
        ev = self.event("dry_run")
        self.assertEqual(ev["meta"]["codex_files"], 2)

    def test_event_is_metadata_only(self):
        self.claude_home()
        self.codex_home()
        self.assertEqual(self.run_job()[0], 0, self.stderr)
        ev = self.event()
        self.assertEqual((ev["tool"], ev["outcome"], ev["writer"]), ("raw-log-retention", "ok", "agent"))
        self.assertEqual(set(ev["meta"]), {"days", "source", "homes_failed", "claude_homes", "claude_files",
                                           "claude_bytes", "claude_errors", "codex_homes", "codex_files",
                                           "codex_bytes", "codex_errors"})
        self.assertEqual((ev["meta"]["days"], ev["meta"]["source"]), (30, "setting"))
        text = json.dumps(ev)
        for secret in (S1, S2, "rollout", self.tmp.name, "projects", ".claude"):
            self.assertNotIn(secret, text)

    def test_setting_is_used_and_unavailable_setting_deletes_nothing(self):
        self.codex_home()
        self.days = 365
        self.assertEqual(self.run_job()[0], 0)
        self.assertTrue(self.old_rollout.exists(), "40 days old is inside 365")
        self.days = Failed("Raw CLI logs limit is unavailable. Try again.")
        self.assertEqual(self.run_job()[0], 1)
        self.assertTrue(self.old_rollout.exists())
        self.assertEqual(self.event()["reason"], "setting_unavailable")
        self.days = 3  # an out-of-range stored value is refused too
        self.assertEqual(self.run_job()[0], 1)
        self.assertTrue(self.old_rollout.exists())

    def test_days_override_is_bounded(self):
        self.codex_home()
        self.assertEqual(self.run_job(days=6)[0], 1)
        self.assertTrue(self.old_rollout.exists())
        self.assertEqual(self.run_job(days=7)[0], 0)
        self.assertFalse(self.old_rollout.exists())
        self.assertEqual(self.event()["meta"]["source"], "override")


class Setting(unittest.TestCase):
    def test_registered_with_bounds(self):
        spec = user_settings.REGISTRY["raw_log_retention_days"]
        self.assertEqual((spec.label, spec.default, spec.value_type), ("Raw CLI logs", 30, int))
        self.assertEqual(user_settings.parse("raw_log_retention_days", "7"), 7)
        self.assertEqual(user_settings.parse("raw_log_retention_days", "365"), 365)
        for bad in ("6", "366", "30.5", "x"):
            with self.assertRaises(ValueError):
                user_settings.parse("raw_log_retention_days", bad)


class Units(unittest.TestCase):
    def test_timer_is_nightly_persistent_and_service_runs_as_agent(self):
        timer = (HOST / "systemd/remote-agent-raw-log-retention.timer").read_text()
        self.assertIn("OnCalendar=*-*-* 10:15:00 UTC", timer)
        self.assertIn("Persistent=true", timer)
        service = (HOST / "systemd/remote-agent-raw-log-retention.service").read_text()
        self.assertIn("User=@AGENT_USER@", service)
        self.assertIn("lib/raw_log_retention.py", service)

    def test_agentctl_installs_the_timer_and_turns_cli_cleanup_off(self):
        ctl = (HOST / "bin/agentctl").read_text()
        body = ctl.split("install_retention_timer() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("enable --now remote-agent-raw-log-retention.timer", body)
        self.assertIn("raw_log_retention.py\" cli-settings", body)
        self.assertIn("  install_retention_timer\n", ctl)


if __name__ == "__main__":
    unittest.main()
