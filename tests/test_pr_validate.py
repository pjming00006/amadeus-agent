"""Pre-merge checks (host/lib/devjobs/pr_validate.py): `make validate` on main + each clean agent PR after a scan,
one silent status message per repo edited in place. Real git and make against a local bare "origin"; fake GitHub
and Telegram.

- cache: one run per (PR head, main) pair; a rescan with nothing new runs nothing and edits nothing
- re-runs: a new commit on main or on the PR runs it again; the status message is edited, not re-sent
- semantic conflict: main and the PR each pass alone, the merge fails -> ❌ with the first failing test and one
  notifying message (not again for the same failure)
- conflicting PRs: not run, "⚠️ conflicts (see Sync card)", and the card says "Validate: not run (conflicts)"
- drafts, PRs with a dev job, a repo without `make validate`, low memory while a dev job runs
- temp worktrees always removed; one pr_validate.run trace event per run, metadata only
- never a timer, a wake or the idle marker
"""

import inspect
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from support import notice_sender
import support
from test_ci_results import CASE, summary
from support import FakeGitHub, FakeTelegram

support.stub_boto3()
from devjobs import dev_jobs  # noqa: E402
from devjobs import pr_sync  # noqa: E402
from devjobs import pr_validate  # noqa: E402
import host_config  # noqa: E402

GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
# Fails only when both x.txt and y.txt exist: main adds one, a PR the other -> each passes alone, the merge fails.
MAKEFILE = ("validate:\n\t@if [ -e x.txt ] && [ -e y.txt ]; then echo 'FAIL: test_both (test_m.T.test_both)'; "
            "mkdir -p .build; "
            f"echo '{json.dumps(summary([CASE]))}' > .build/test-results.json; exit 1; fi\n")



def pr(number, branch, draft=False):
    return {"number": number, "title": f"Change {number}", "html_url": f"https://github.com/owner/repo/pull/{number}",
            "created_at": f"2026-12-01T10:{number % 60:02d}:00Z", "draft": draft,
            "head": {"ref": branch, "repo": {"full_name": "owner/repo"}}}


def events(action):
    out = []
    for f in pathlib.Path(os.environ["RA_TRACES"], "turns").glob("*.jsonl"):
        for ln in f.read_text().splitlines():
            ev = json.loads(ln)
            if ev.get("action") == action:
                out.append(ev)
    return out


@unittest.skipUnless(shutil.which("git") and shutil.which("make"), "needs git and make")
class ValidateCase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        env = mock.patch.dict(os.environ, dict(GIT_ENV, RA_TRACES=str(self.tmp / "traces")))
        env.start()
        self.addCleanup(env.stop)
        for target, name, value in ((dev_jobs, "WORKSPACE", self.tmp / "workspace"),
                                    (dev_jobs, "JOBS_DIR", self.tmp / "jobs"),
                                    (dev_jobs, "WORKTREES", self.tmp / "worktrees"),
                                    (pr_sync, "STATE", self.tmp / "pr-sync.json"),
                                    (pr_validate, "STATE", self.tmp / "pr-validate.json"),
                                    (pr_validate, "LOGS", self.tmp / "logs"),
                                    (host_config, "TF_PLUGIN_CACHE", self.tmp / "tf-cache"),
                                    (FakeGitHub, "open_list", []), (FakeGitHub, "ready_times", {})):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.active = []  # ids of the running dev jobs (dev_jobs.active_ids)
        p = mock.patch.object(dev_jobs, "active_ids", lambda: list(self.active))
        p.start()
        self.addCleanup(p.stop)
        (self.tmp / "jobs").mkdir()
        self.origin, self.clone = self.tmp / "origin.git", self.tmp / "workspace/r"
        self.sh(self.tmp, "init", "--quiet", "--bare", "-b", "main", str(self.origin))
        self.sh(self.tmp, "clone", "--quiet", str(self.origin), str(self.clone))
        (self.clone / "Makefile").write_text(MAKEFILE)
        (self.clone / "f.txt").write_text("base\n")
        self.sh(self.clone, "add", ".")
        self.sh(self.clone, "commit", "--quiet", "-m", "base")
        self.sh(self.clone, "push", "--quiet", "origin", "HEAD:main")
        self.sh(self.clone, "remote", "set-head", "origin", "main")
        self.gh, self.tg = FakeGitHub(repo="owner/repo"), FakeTelegram(ids=True)

    def sh(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, ref, files, push_to):
        """A commit on `ref` writing `files` ({name: text}), pushed to origin's `push_to`."""
        self.sh(self.clone, "fetch", "--quiet", "origin")
        self.sh(self.clone, "switch", "--quiet", "--detach", ref)
        for name, text in files.items():
            (self.clone / name).write_text(text)
        self.sh(self.clone, "add", ".")
        self.sh(self.clone, "commit", "--quiet", "-m", f"change {sorted(files)}")
        self.sh(self.clone, "push", "--quiet", "origin", f"HEAD:refs/heads/{push_to}")
        self.sh(self.clone, "switch", "--quiet", "main")

    def open_pr(self, number, branch, files, draft=False):
        self.commit("origin/main", files, branch)
        FakeGitHub.open_list = FakeGitHub.open_list + [pr(number, branch, draft)]

    def main_sha(self):
        self.sh(self.clone, "fetch", "--quiet", "origin")
        return self.sh(self.clone, "rev-parse", "origin/main")

    def scan(self):
        pr_sync.scan("r", notice_sender(self.tg), 1, gh=self.gh)
        self.assertTrue(pr_validate.wait_idle())

    def runs(self):
        return events("pr_validate.run")

    def status(self):
        return json.loads((self.tmp / "pr-validate.json").read_text())["repos"]["r"]["status"]

    def statuses(self):
        """Status messages sent (not edits)."""
        return [s for s in self.tg.sent if s["text"].startswith("🛠 Pre-merge checks")]


class CacheTest(ValidateCase):
    def test_cache_key_is_head_and_base(self):
        self.assertEqual(pr_validate.cache_key("aaa", "bbb"), "aaa:bbb")
        self.assertNotEqual(pr_validate.cache_key("aaa", "bbb"), pr_validate.cache_key("aaa", "ccc"))

    def test_clean_pr_passes_once_and_a_rescan_runs_nothing(self):
        self.open_pr(76, "agent/a-aaaaaa", {"a.txt": "a\n"})
        self.scan()
        base = self.main_sha()
        (msg,) = self.statuses()
        self.assertTrue(msg["silent"])
        self.assertEqual(self.status()["text"], "\n".join([
            "🛠 Pre-merge checks", "Repo: r", f"Base: main {base[:7]}", "", f"#76 ✅ validate passed on main {base[:7]}"]))
        self.assertEqual(self.status()["message_id"], str(msg["ids"][0]))
        (run,) = self.runs()
        self.assertEqual((run["outcome"], run["meta"]["result"], run["meta"]["pr"]), ("ok", "passed", 76))
        self.assertEqual(run["meta"]["base"], base[:12])
        self.assertNotIn("Change 76", json.dumps(run))  # metadata only
        edits = len(getattr(self.tg, "edits", []))
        self.scan()
        self.assertEqual(len(self.runs()), 1)  # cached: same head + main
        self.assertEqual(len(getattr(self.tg, "edits", [])), edits)  # same text: nothing edited
        self.assertEqual(len(self.statuses()), 1)

    def test_main_moving_runs_it_again_and_edits_in_place(self):
        self.open_pr(76, "agent/a-aaaaaa", {"a.txt": "a\n"})
        self.scan()
        mid = self.status()["message_id"]
        self.commit("origin/main", {"g.txt": "g\n"}, "main")
        self.scan()
        base = self.main_sha()
        self.assertEqual(len(self.runs()), 2)
        self.assertEqual(len(self.statuses()), 1)  # edited, never a second message
        chat, message_id, text = self.tg.edits[-1]
        self.assertEqual((chat, str(message_id)), (1, mid))
        self.assertIn(f"#76 ✅ validate passed on main {base[:7]}", text)
        self.assertTrue(any("#76 ⏳ running" in e[2] for e in self.tg.edits))

    def test_a_new_commit_on_the_pr_runs_it_again(self):
        self.open_pr(76, "agent/a-aaaaaa", {"a.txt": "a\n"})
        self.scan()
        self.commit("origin/agent/a-aaaaaa", {"a.txt": "a2\n"}, "agent/a-aaaaaa")
        self.scan()
        heads = [r["meta"]["head"] for r in self.runs()]
        self.assertEqual(len(heads), 2)
        self.assertNotEqual(heads[0], heads[1])


class FailureTest(ValidateCase):
    def test_semantic_conflict_fails_and_notifies_once(self):
        self.open_pr(76, "agent/a-aaaaaa", {"y.txt": "y\n"})
        self.scan()  # passes: no x.txt on main yet
        self.commit("origin/main", {"x.txt": "x\n"}, "main")  # main alone passes too
        self.scan()
        base = self.main_sha()
        shown, detail = self.status()["text"].split("── Details ──")
        self.assertIn("#76 ❌ validate failed. Don't merge.", shown)
        self.assertIn("#76 failed: test_m.T.test_both", detail)
        loud = [s for s in self.tg.sent if s["text"].startswith("❌ PR #76 fails validate")]
        self.assertEqual(len(loud), 1)
        self.assertFalse(loud[0]["silent"])
        self.assertIn(f"Base: main {base[:7]}", loud[0]["text"])
        card = loud[0]["text"]
        self.assertIn("Don't merge", card.removesuffix(card.detail))
        self.assertIn("Failed: test_m.T.test_both", card.detail)
        self.assertEqual(self.runs()[-1]["reason"], "failed")
        ci = events("ci.run")[-1]
        self.assertEqual(ci["trace_id"], self.runs()[-1]["trace_id"])
        self.assertEqual((ci["meta"]["source"], ci["meta"]["repo"], ci["meta"]["dev_job_id"]),
                         ("host", "owner/repo", "aaaaaa"))
        self.assertEqual(ci["meta"]["tests"]["failed"], [CASE])
        self.assertEqual(events("ci.run")[0]["reason"], "summary_missing")
        self.assertIn("FAIL: test_both", (self.tmp / "logs/r-76.log").read_text())
        # Still failing after main moves again: re-run, but no second loud message.
        self.commit("origin/main", {"g.txt": "g\n"}, "main")
        self.scan()
        self.assertEqual(len(self.runs()), 3)
        self.assertEqual(len([s for s in self.tg.sent if s["text"].startswith("❌ PR #76")]), 1)
        self.assertEqual(len(events("pr_validate.notify")), 1)

    def test_temp_worktrees_are_always_removed(self):
        self.open_pr(76, "agent/a-aaaaaa", {"y.txt": "y\n"})
        self.commit("origin/main", {"x.txt": "x\n"}, "main")
        self.scan()
        self.assertEqual(list((self.tmp / "worktrees/pr-validate").glob("*")), [])
        self.assertEqual(len(self.sh(self.clone, "worktree", "list").splitlines()), 1)

    def test_first_failure(self):
        ff = pr_validate.first_failure
        self.assertEqual(ff({"failed": [CASE], "errors": ["test_m.T.setUpClass"]}), CASE)
        self.assertEqual(ff(None), "make validate failed")
        self.assertLessEqual(len(ff({"failed": ["x" * 500], "errors": []})), pr_validate.SUMMARY_CHARS)



class StatesTest(ValidateCase):
    def test_conflicting_pr_is_not_run_and_points_at_the_card(self):
        self.open_pr(76, "agent/a-aaaaaa", {"f.txt": "pr\n"})
        self.open_pr(77, "agent/b-bbbbbb", {"a.txt": "a\n"})
        self.commit("origin/main", {"f.txt": "main\n"}, "main")
        self.scan()
        text = self.status()["text"]
        self.assertIn("#76 ⚠️ conflicts (see Sync card)", text)
        self.assertIn("#77 ✅ validate passed", text)
        self.assertEqual([r["meta"]["pr"] for r in self.runs()], [77])
        card = [s["text"] for s in self.tg.sent if s["text"].startswith("⚠️ PR conflicts")][0]
        self.assertIn("Validate: not run (conflicts)", card)

    def test_drafts_and_prs_with_a_dev_job_wait(self):
        self.open_pr(76, "agent/a-aaaaaa", {"a.txt": "a\n"}, draft=True)
        self.open_pr(77, "agent/b-bbbbbb", {"b.txt": "b\n"})
        dev_jobs.save_job({"id": "abc123", "repo": "r", "status": "running", "pr_number": 77,
                           "branch": "agent/b-bbbbbb", "created": "2026-12-01T00:00:00Z"})
        self.scan()
        text = self.status()["text"]
        self.assertIn("#76 ⏳ draft: checked once it's ready", text)
        self.assertIn("#77 ⏳ dev job on it: checked after its push", text)
        self.assertEqual(self.runs(), [])

    def test_a_repo_without_make_validate_gets_no_message(self):
        self.commit("origin/main", {"Makefile": "test:\n\ttrue\n"}, "main")
        self.open_pr(76, "agent/a-aaaaaa", {"a.txt": "a\n"})
        self.scan()
        self.assertEqual(self.statuses(), [])
        self.assertEqual(self.runs(), [])

    def test_low_memory_while_a_dev_job_runs_waits(self):
        self.open_pr(76, "agent/a-aaaaaa", {"a.txt": "a\n"})
        self.active = ["zzz999"]
        with mock.patch.object(pr_validate, "mem_available_kb", lambda: 500 * 1024), \
                mock.patch.object(pr_validate, "WAIT_MAX", 0):
            self.assertFalse(pr_validate.memory_ok())
            self.scan()
        self.assertEqual(self.runs(), [])
        self.assertIn("#76 ⏳ not run: memory stayed low", self.status()["text"])
        self.assertTrue(any("#76 ⏳ waits: a dev job is running and memory is low" in e[2] for e in self.tg.edits))
        (ev,) = events("pr_validate.wait")
        self.assertEqual(ev["reason"], "low_memory")
        with mock.patch.object(pr_validate, "mem_available_kb", lambda: 3000 * 1024):
            self.assertTrue(pr_validate.memory_ok())
        self.active = []
        with mock.patch.object(pr_validate, "mem_available_kb", lambda: 500 * 1024):
            self.assertTrue(pr_validate.memory_ok())  # no dev job: low memory alone doesn't hold it
            self.scan()
        self.assertEqual(len(self.runs()), 1)

    def test_a_dev_chat_change_sends_a_new_message_there(self):
        self.open_pr(76, "agent/a-aaaaaa", {"a.txt": "a\n"})
        self.scan()
        pr_sync.scan("r", notice_sender(self.tg), -100, gh=self.gh)
        self.assertTrue(pr_validate.wait_idle())
        self.assertEqual([s["chat_id"] for s in self.statuses()], [1, -100])


class RenderTest(unittest.TestCase):
    def test_status_edits_and_later_failure_sends_keep_the_fallback_line(self):
        from chat import chat_delivery, chat_titles, dev_chat

        tg = FakeTelegram(ids=True, refuse={"-1007": FakeTelegram.GONE})
        where, state = {"chat": "-1007"}, {"repos": {}}
        snap = {"repo": "r", "base": "main", "base_sha": "b" * 40, "prs": []}
        with mock.patch.object(dev_chat, "get", return_value="-1007"), \
                mock.patch.object(dev_chat, "title", return_value="Dev"), \
                mock.patch.object(chat_delivery, "report"), \
                mock.patch.object(chat_titles, "migrations", return_value={}), \
                mock.patch.object(pr_validate, "save_state"):
            self.assertEqual(pr_validate.show(notice_sender(tg), where, snap, state, {}, None, owner=1), "sent")
            self.assertEqual(pr_validate.show(notice_sender(tg), where, dict(snap, base_sha="c" * 40), state, {}, None, owner=1),
                             "edited")
            pr_validate.notify_failed(notice_sender(tg), where, snap, {"number": 5}, "check", None, owner=1)
        self.assertEqual([str(item["chat_id"]) for item in tg.sent], ["-1007", "1", "1"])
        self.assertEqual((tg.edits[0][0], tg.edits[0][1]), (1, tg.sent[1]["ids"][0]))
        line = '↪️ Sent here: dev chat "Dev" is not usable (bot removed); Run /devchat here in the group.'
        for text in (tg.texts()[1], tg.texts()[2], tg.edits[0][2]):
            self.assertEqual(text.count(line), 1)

    def test_status_lines(self):
        snap = {"repo": "r", "base": "main", "base_sha": "b" * 40, "prs": [
            {"number": 9, "head": "9" * 40, "kind": "check"}, {"number": 3, "head": "3" * 40, "kind": "check"},
            {"number": 5, "head": "5" * 40, "kind": "conflicts"}, {"number": 4, "head": "4" * 40, "kind": "check"},
            {"number": 6, "head": "6" * 40, "kind": "check"}]}
        results = {"3": {"key": pr_validate.cache_key("3" * 40, "b" * 40), "result": "passed"},
                   "4": {"key": pr_validate.cache_key("4" * 40, "b" * 40), "result": "failed", "summary": "t.T.x"},
                   "6": {"key": pr_validate.cache_key("6" * 40, "a" * 40), "result": "passed"}}  # older main
        text = pr_validate.status_text(snap, results, {9: "running"})
        self.assertIn("#4 failed: t.T.x", text.detail)
        self.assertEqual(text.removesuffix(text.detail).split("\n\n")[1].splitlines(), [
            "#3 ✅ validate passed on main bbbbbbb", "#4 ❌ validate failed. Don't merge.", "#5 ⚠️ conflicts (see Sync card)",
            "#6 ⏳ queued", "#9 ⏳ running"])
        self.assertTrue(pr_validate.status_text(dict(snap, prs=[]), {}, {}).endswith("No open agent PRs."))

    def test_unknown_edit_or_send_does_not_create_a_second_status(self):
        tg = FakeTelegram(ids=True)
        tg.edit = lambda *a: None
        snap = {"repo": "r", "base": "main", "base_sha": "b" * 40, "prs": []}
        status = {"chat_id": 1, "message_id": 5, "text": "old"}
        state = {"repos": {"r": {"results": {}, "status": status}}}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(pr_validate, "STATE", pathlib.Path(d) / "s.json"), \
                mock.patch.dict(os.environ, {"RA_TRACES": d}):
            self.assertEqual(pr_validate.show(notice_sender(tg), 1, snap, state, {}, None), "unconfirmed")
            self.assertEqual(tg.sent, [])
            status.clear()
            tg.refuse["1"] = {"ok": False, "error_code": 500}
            for chat in (1, 1, 2):
                self.assertEqual(pr_validate.show(notice_sender(tg), chat, snap, state, {}, None), "unconfirmed")
            self.assertEqual(len(tg.sent), 1)

    def test_a_failed_edit_sends_a_new_message(self):
        tg = FakeTelegram(ids=True)
        tg.edit = lambda *a: False  # e.g. the message was deleted
        snap = {"repo": "r", "base": "main", "base_sha": "b" * 40, "prs": []}
        state = {"repos": {"r": {"results": {}, "status": {"chat_id": 1, "message_id": 5, "text": "old"}}}}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(pr_validate, "STATE", pathlib.Path(d) / "s.json"), \
                mock.patch.dict(os.environ, {"RA_TRACES": d}):
            self.assertEqual(pr_validate.show(notice_sender(tg), 1, snap, state, {}, None), "sent")
        self.assertEqual(state["repos"]["r"]["status"]["message_id"], str(tg.sent[0]["ids"][0]))


class WhenTest(unittest.TestCase):
    def test_never_a_timer_a_wake_or_the_idle_marker(self):
        src = inspect.getsource(pr_validate)
        self.assertNotRegex(src, r"import idle_stop|idle_stop\.\w+\(")
        self.assertNotIn("queue_for_bridge", src)
        for unit in (support.ROOT / "host/systemd").glob("*"):
            self.assertNotIn("pr_validate", unit.read_text(), unit.name)
        self.assertIn("pr_validate.request", inspect.getsource(pr_sync.scan))


if __name__ == "__main__":
    unittest.main()
