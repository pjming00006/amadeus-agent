"""Open agent/* PRs that newly conflict (host/lib/pr_sync.py): the card, its dedup, the Sync taps, and when the
check runs. Real git against a local bare "origin"; fake GitHub and Telegram.

- scan(): one card for the conflicting PRs (number, title, files, count, likely cause), Sync #N per PR,
  Sync All from 2 PRs, Ignore; nothing for clean PRs or PRs with a job queued or running
- dedup per PR and base commit: the same base never twice; a new base commit, or a PR that was clean in
  between, sends again
- tap(): one sync job per PR (continues the PR, sync=True, the earlier job's task/agent/account), a second
  tap doesn't queue twice; Sync All queues each
- when: after every job (dev_jobs.run_job -> check_open_prs) and at bridge start (telegram_bridge.main),
  never from the bridge's loop or a timer, and without touching the idle marker
- bridge: the sync_pr button runs tap() on a thread, only for allowlisted users
- Lambda: chat:sync / chat:syncignore taps are owner-checked, queue (Sync) or not (Ignore), keep the other
  PRs' buttons, and are recorded through activity.record (who(): owner / system)
"""

import inspect
import io
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import time
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

import support
from support import FakeGitHub, FakeTelegram

support.stub_boto3()
import dev_jobs  # noqa: E402
import pr_sync  # noqa: E402

GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def pr(number, branch, title="A change", repo="owner/repo"):
    return {"number": number, "title": title, "html_url": f"https://github.com/owner/repo/pull/{number}",
            "head": {"ref": branch, "repo": {"full_name": repo}}}


@unittest.skipUnless(shutil.which("git"), "needs git")
class ScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        env = mock.patch.dict(os.environ, GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        for target, name, value in ((dev_jobs, "WORKSPACE", self.tmp / "workspace"),
                                    (dev_jobs, "JOBS_DIR", self.tmp / "jobs"),
                                    (pr_sync, "STATE", self.tmp / "pr-sync.json"),
                                    (FakeGitHub, "open_list", [])):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        (self.tmp / "jobs").mkdir()
        self.origin, self.clone = self.tmp / "origin.git", self.tmp / "workspace/r"
        self.sh(self.tmp, "init", "--quiet", "--bare", "-b", "main", str(self.origin))
        self.sh(self.tmp, "clone", "--quiet", str(self.origin), str(self.clone))
        for name in ("f.txt", "g.txt", "h.txt"):
            (self.clone / name).write_text("base\n")
        self.sh(self.clone, "add", ".")
        self.sh(self.clone, "commit", "--quiet", "-m", "base")
        self.sh(self.clone, "push", "--quiet", "origin", "HEAD:main")
        self.sh(self.clone, "remote", "set-head", "origin", "main")
        self.gh, self.tg = FakeGitHub(repo="owner/repo"), FakeTelegram()

    def sh(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def branch(self, name, files):
        """Push agent branch `name` off main, changing each of `files`."""
        self.sh(self.clone, "switch", "--quiet", "-c", name, "main")
        for f in files:
            (self.clone / f).write_text(f"{name}\n")
        self.sh(self.clone, "commit", "--quiet", "-am", f"work on {name}")
        self.sh(self.clone, "push", "--quiet", "origin", name)
        self.sh(self.clone, "switch", "--quiet", "main")

    def merge_on_main(self, files, number=75, title="Approvals go to the chat"):
        """A PR merged on GitHub: a merge commit on main changing `files`."""
        self.sh(self.clone, "switch", "--quiet", "-c", f"pr{number}", "main")
        for f in files:
            (self.clone / f).write_text(f"pr {number}\n")
        self.sh(self.clone, "commit", "--quiet", "-am", title)
        self.sh(self.clone, "switch", "--quiet", "main")
        self.sh(self.clone, "merge", "--quiet", "--no-ff", f"pr{number}", "-m",
                f"Merge pull request #{number} from owner/pr{number}\n\n{title}")
        self.sh(self.clone, "push", "--quiet", "origin", "main")
        return self.sh(self.clone, "rev-parse", "HEAD")

    def scan(self):
        return pr_sync.scan("r", self.tg, 1, gh=self.gh)

    def test_one_card_for_the_conflicting_prs(self):
        self.branch("agent/a-aaaaaa", ["f.txt", "g.txt"])
        self.branch("agent/b-bbbbbb", ["g.txt"])
        self.branch("agent/c-cccccc", ["h.txt"])  # stays clean
        self.branch("feature/x", ["f.txt"])  # not a job branch
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa", "Activity log"), pr(77, "agent/b-bbbbbb", "Other"),
                                pr(78, "agent/c-cccccc"), pr(79, "feature/x"), pr(80, "agent/a-aaaaaa", repo="fork/r")]
        sha = self.merge_on_main(["f.txt", "g.txt"])
        self.assertEqual(self.scan(), [76, 77])
        (sent,) = self.tg.sent
        text = sent["text"]
        for line in ("⚠️ PRs conflict with main", "Repo: r", f"Base: main {sha[:7]}", "#76 · Activity log",
                     "  Conflicts: 2 files: f.txt, g.txt", "#77 · Other", "  Conflicts: 1 file: g.txt",
                     "  Likely cause: #75 Approvals go to the chat"):
            self.assertIn(line, text)
        self.assertNotIn("#78", text)
        self.assertNotIn("#79", text)
        rows = sent["buttons"]
        card = rows[0][0][1].split(":")[2]
        self.assertEqual(rows, [[("Sync #76", f"chat:sync:{card}:76"), ("Sync #77", f"chat:sync:{card}:77")],
                                [("Sync All", f"chat:sync:{card}:all"), ("Ignore", f"chat:syncignore:{card}")]])
        for _, data in sum(rows, []):
            self.assertLessEqual(len(data.encode()), 64)  # Telegram's callback_data limit

    def test_a_single_pr_has_no_sync_all(self):
        self.branch("agent/a-aaaaaa", ["f.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa")]
        self.merge_on_main(["f.txt"])
        self.scan()
        self.assertTrue(self.tg.sent[0]["text"].startswith("⚠️ PR conflict with main"))
        self.assertEqual([label for row in self.tg.sent[0]["buttons"] for label, _ in row], ["Sync #76", "Ignore"])

    def test_deduped_per_pr_and_base_commit(self):
        self.branch("agent/a-aaaaaa", ["f.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa")]
        self.merge_on_main(["f.txt"])
        self.assertEqual(self.scan(), [76])
        self.assertEqual(self.scan(), [])  # same PR, same base: not again
        self.merge_on_main(["h.txt"], 81, "Unrelated")  # a new base commit, still conflicting
        self.assertEqual(self.scan(), [76])
        self.assertEqual(len(self.tg.sent), 2)

    def test_a_pr_clean_again_is_forgotten(self):
        self.branch("agent/a-aaaaaa", ["f.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa")]
        self.merge_on_main(["f.txt"])
        self.scan()
        seen = json.loads(pr_sync.STATE.read_text())["notified"]["r"]
        self.assertIn("76", seen)
        FakeGitHub.open_list = []  # merged or closed
        self.scan()
        self.assertEqual(json.loads(pr_sync.STATE.read_text())["notified"]["r"], {})

    def test_skips_prs_with_a_job_queued_or_running(self):
        self.branch("agent/a-aaaaaa", ["f.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa")]
        self.merge_on_main(["f.txt"])
        dev_jobs.save_job({"id": "q00001", "repo": "r", "task": "t", "status": "queued", "created": "x",
                           "continues": {"pr": 76, "branch": "agent/a-aaaaaa"}, "sync": True})
        self.assertEqual(self.scan(), [])
        self.assertEqual(self.tg.sent, [])

    def test_no_card_without_telegram(self):
        self.branch("agent/a-aaaaaa", ["f.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa")]
        self.merge_on_main(["f.txt"])
        self.assertEqual(pr_sync.scan("r", None, None, gh=self.gh), [])
        self.assertEqual(self.scan(), [76])  # not marked as sent

    # --- taps ---

    def card(self):
        self.branch("agent/a-aaaaaa", ["f.txt"])
        self.branch("agent/b-bbbbbb", ["f.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa", "Activity log"), pr(77, "agent/b-bbbbbb")]
        self.merge_on_main(["f.txt"])
        dev_jobs.save_job({"id": "old076", "repo": "r", "task": "The original task.", "agent": "codex",
                           "account": "alt", "status": "done", "created": "2026-12-01T00:00:00Z",
                           "branch": "agent/a-aaaaaa", "pr_number": 76})
        self.scan()
        return self.tg.sent[0]["buttons"][0][0][1].split(":")[2]

    def queued(self):
        return [j for j in dev_jobs.list_jobs() if j["status"] == "queued"]

    def tap(self, token):
        with mock.patch.object(pr_sync.accounts, "require_logged_in", lambda agent, account: None), \
                mock.patch.object(pr_sync.host_config, "default_agent", lambda: "claude"):
            return pr_sync.tap(token, 1)

    def test_sync_tap_queues_a_sync_job_continuing_the_pr(self):
        card = self.card()
        out = self.tap(f"{card}:76")
        (job,) = self.queued()
        self.assertTrue(out.startswith("🛠 Sync job queued"), out)
        self.assertIn(f"#76 · job {job['id']}", out)
        self.assertEqual(job["continues"], {"pr": 76, "branch": "agent/a-aaaaaa"})
        self.assertTrue(job["sync"])
        self.assertEqual((job["task"], job["agent"], job["account"], job["chat_id"]),
                         ("The original task.", "codex", "alt", 1))
        self.assertEqual(job["title"], "Sync #76 with main")
        self.assertIn("Sync jobs run next, ahead of other queued jobs; /jobs lists them.", out)
        again = self.tap(f"{card}:76")  # a second tap: no second job
        self.assertIn("#76 · already has a job queued or running", again)
        self.assertEqual(len(self.queued()), 1)

    def test_sync_all_queues_one_job_per_pr(self):
        card = self.card()
        out = self.tap(f"{card}:all")
        self.assertTrue(out.startswith("🛠 Sync jobs queued"), out)
        self.assertEqual(sorted(j["continues"]["pr"] for j in self.queued()), [76, 77])
        jobs = {j["continues"]["pr"]: j for j in self.queued()}
        self.assertEqual(jobs[77]["agent"], "claude")  # no earlier job: the host's default agent
        self.assertEqual(jobs[77]["task"], "PR #77: A change")

    def test_unknown_cards_and_prs_queue_nothing(self):
        card = self.card()
        for token in ("00000000:76", f"{card}:99", "nothex!:76", f"{card}:x", ""):
            self.assertTrue(self.tap(token).startswith("❓"), token)
        self.assertEqual(self.queued(), [])

    def test_a_job_that_cant_log_in_is_not_queued(self):
        card = self.card()

        def refuse(agent, account):
            raise ValueError(f"{agent} ({account}) isn't logged in")
        with mock.patch.object(pr_sync.accounts, "require_logged_in", refuse):
            out = pr_sync.tap(f"{card}:76", 1)
        self.assertIn("#76 · not queued: codex (alt) isn't logged in", out)
        self.assertTrue(out.startswith("⚠️ Nothing queued"))


class WhenTest(unittest.TestCase):
    def test_every_job_end_checks_its_repo(self):
        calls = []
        with mock.patch.object(pr_sync, "scan", lambda repo, tg, chat: calls.append((repo, tg, chat))):
            dev_jobs.check_open_prs({"id": "abcdef", "repo": "r", "chat_id": 5}, "TG", 9)
            dev_jobs.check_open_prs({"id": "abcdef", "repo": "r"}, "TG", 9)
        self.assertEqual(calls, [("r", "TG", 5), ("r", "TG", 9)])
        src = inspect.getsource(dev_jobs.run_job)
        self.assertIn("check_open_prs(job, tg, default_chat)", src.split("finally:")[1])  # after any outcome

    def test_a_failing_check_never_breaks_the_worker(self):
        with mock.patch.object(pr_sync, "scan", side_effect=RuntimeError("GitHub down")):
            dev_jobs.check_open_prs({"id": "abcdef", "repo": "r"}, None, None)

    def test_bridge_start_checks_but_never_its_loop_or_a_timer(self):
        import telegram_bridge as tb
        self.assertIn("pr_sync.scan_all", inspect.getsource(tb.main))
        for fn in (tb.Bridge.run, tb.Bridge.poll, tb.Bridge.idle_tick):
            self.assertNotIn("pr_sync", inspect.getsource(fn))
        systemd = support.ROOT / "host/systemd"
        for unit in systemd.glob("*"):
            self.assertNotIn("pr_sync", unit.read_text(), unit.name)
        self.assertFalse(hasattr(pr_sync, "idle_stop"))  # never touches the idle marker: not owner activity

    def test_scan_all_covers_every_job_repo_and_survives_errors(self):
        jobs = [{"repo": "a"}, {"repo": "b"}, {"repo": "a"}, {}]
        seen = []

        def scan(repo, tg, chat):
            seen.append(repo)
            raise RuntimeError("boom")
        with mock.patch.object(dev_jobs, "list_jobs", lambda: jobs), mock.patch.object(pr_sync, "scan", scan):
            pr_sync.scan_all("TG", 1)
        self.assertEqual(seen, ["a", "b"])


class BridgeTapTest(unittest.TestCase):
    def bridge(self):
        from bridge_controls import Controls
        b = Controls()
        b.tg, b.allowed, b.deleted = FakeTelegram(), {"42"}, []
        b.delete = b.deleted.append
        return b

    def test_sync_tap_runs_on_a_thread(self):
        b = self.bridge()
        with mock.patch.object(pr_sync, "tap", lambda token, chat: f"🛠 Sync job queued\n{token} {chat}"):
            b.button({"command": "sync_pr", "chat_id": 42, "user_id": "42", "token": "abcd1234:76"}, "m", "r", 0)
            deadline = time.monotonic() + 5
            while not b.tg.sent and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(b.tg.sent[0]["text"], "🛠 Sync job queued\nabcd1234:76 42")

    def test_only_allowlisted_users(self):
        b = self.bridge()
        with mock.patch.object(pr_sync, "tap", side_effect=AssertionError("ran")):
            b.button({"command": "sync_pr", "chat_id": 42, "user_id": "999", "token": "abcd1234:76"}, "m", "r", 0)
        time.sleep(0.05)
        self.assertEqual(b.tg.sent, [])
        self.assertEqual(b.deleted, ["r"])


class LambdaTapTest(unittest.TestCase):
    USER = "42"

    @classmethod
    def setUpClass(cls):
        os.environ.update(INSTANCE_ID="i-1", SECRETS_PREFIX="/ra/secrets", ALLOWED_USER_IDS=cls.USER,
                          CHAT_QUEUE_URL="https://sqs/q")
        support.add_wake_bot_src()
        import handler
        cls.h = handler

    def setUp(self):
        self.queued, self.api, self.records = [], [], []
        h = self.h
        saved = {k: getattr(h, k) for k in ("sqs", "instance", "telegram_api", "CHAT_QUEUE_URL", "ALLOWED_USER_IDS")}
        self.addCleanup(lambda: [setattr(h, k, v) for k, v in saved.items()])
        p = mock.patch.object(h.activity, "record", lambda *a, **k: self.records.append(a))
        p.start()
        self.addCleanup(p.stop)
        h.CHAT_QUEUE_URL, h.ALLOWED_USER_IDS = "https://sqs/q", {self.USER}
        h.sqs = types.SimpleNamespace(send_message=lambda QueueUrl, MessageBody: self.queued.append(
            json.loads(MessageBody)))
        h.instance = lambda: {"State": {"Name": "running"}}
        h.telegram_api = lambda method, **kw: self.api.append((method, kw))
        self.keyboard = [[{"text": "Sync #76", "callback_data": "chat:sync:abcd1234:76"},
                          {"text": "Sync #77", "callback_data": "chat:sync:abcd1234:77"}],
                         [{"text": "Sync All", "callback_data": "chat:sync:abcd1234:all"},
                          {"text": "Ignore", "callback_data": "chat:syncignore:abcd1234"}]]

    TEXT = pr_sync.card_message("o/r", "main", "f" * 40, [
        {"number": 76, "title": "Fix the bot", "files": ["a.py"]},
        {"number": 77, "title": "Docs", "files": ["README.md"]}], "abcd1234")[0]

    def tap(self, data, user=None, text=None):
        msg = {"message_id": 7, "chat": {"id": 1}, "text": text or self.TEXT,
               "reply_markup": {"inline_keyboard": self.keyboard}}
        r = self.h.handle_chat_callback({"id": "cb", "data": data, "from": {"id": int(user or self.USER)},
                                         "message": msg})
        return json.loads(r["body"]) if r["body"].startswith("{") else r["body"]

    def test_sync_one_queues_and_keeps_the_other_buttons(self):
        edit = self.tap("chat:sync:abcd1234:76")
        self.assertEqual([(q["command"], q["token"]) for q in self.queued], [("sync_pr", "abcd1234:76")])
        self.assertIn("🛠 Queuing a sync job for #76…", edit["text"])
        self.assertEqual(edit["reply_markup"]["inline_keyboard"],
                         [[{"text": "Sync #77", "callback_data": "chat:sync:abcd1234:77"}],
                          [{"text": "Ignore", "callback_data": "chat:syncignore:abcd1234"}]])
        self.assertEqual(self.records, [("job", "sync", "started", "abcd1234", "owner", "sync #76",
                                         {"card": "abcd1234", "pr": "76"})])

    def test_sync_all_queues_and_removes_the_buttons(self):
        edit = self.tap("chat:sync:abcd1234:all")
        self.assertEqual([q["token"] for q in self.queued], ["abcd1234:all"])
        self.assertNotIn("reply_markup", edit)
        self.assertEqual(self.records[0][:3], ("job", "sync", "started"))

    def test_ignore_queues_nothing_and_is_recorded(self):
        edit = self.tap("chat:syncignore:abcd1234")
        self.assertEqual(self.queued, [])
        self.assertIn("🗑 Ignored. No sync job queued.", edit["text"])
        self.assertNotIn("reply_markup", edit)
        self.assertEqual(self.records, [("job", "ignore", "discarded", "abcd1234", "owner", "PR conflicts card")])

    def test_the_real_card_and_its_labels_only(self):
        """Sync #N counts only under a conflicts card that lists #N, with that label; the agent's look-alike
        (its own text, or a relabelled button) queues and records nothing."""
        self.assertTrue(self.TEXT.startswith("⚠️ PRs conflict with main\n"), self.TEXT)
        self.keyboard[0][0]["text"] = "Sync #77"  # the #76 button relabelled
        self.tap("chat:sync:abcd1234:76")
        self.keyboard[0][0]["text"] = "Sync #76"
        self.tap("chat:sync:abcd1234:76", text="⚠️ PRs conflict with main\n\n#77 · Docs")  # #76 isn't listed
        self.tap("chat:sync:abcd1234:all", text="✅ All done, thanks!")
        self.keyboard[1][1]["text"] = "Sync All"
        self.tap("chat:syncignore:abcd1234")
        self.assertEqual(self.queued, [])
        self.assertEqual({(r[2], r[5]) for r in self.records}, {("refused", "not the PR conflicts card")})
        self.assertTrue(all(p["text"] == self.h.NOT_OWN_CARD for m, p in self.api if m == "answerCallbackQuery"))
        self.keyboard[1][1]["text"] = "Ignore"
        self.tap("chat:sync:abcd1234:76")
        self.assertEqual(len(self.queued), 1)

    def test_owner_only_and_strict_data(self):
        for data in ("chat:sync:abcd1234:76", "chat:syncignore:abcd1234"):
            self.tap(data, user="999")
            self.assertEqual(self.api[-1][1]["text"], "Not allowed.")
        for data in ("chat:sync:ABCD1234:76", "chat:sync:abcd123:76", "chat:sync:abcd1234:7x",
                     "chat:sync:abcd1234:1234567", "chat:syncignore:abcd1234:1", "chat:sync:abcd1234"):
            self.tap(data)
            self.assertEqual(self.api[-1][1]["text"], "Not allowed.", data)
        self.assertEqual(self.queued, [])
        self.assertEqual({r[2] for r in self.records}, {"refused"})  # every refusal is in the log
        self.assertEqual([r[4] for r in self.records[:2]], ["system", "system"])  # someone else's taps

    def test_a_sync_the_queue_refused_is_failed_and_keeps_its_buttons(self):
        def broken(QueueUrl, MessageBody):
            raise OSError("SQS down")
        self.h.sqs = types.SimpleNamespace(send_message=broken)
        with redirect_stdout(io.StringIO()):
            r = self.tap("chat:sync:abcd1234:76")
        self.assertEqual(r["text"] if isinstance(r, dict) else r, "ok")
        self.assertIn("Not sent to the host", self.api[-1][1]["text"])
        self.assertEqual([x[:3] for x in self.records], [("job", "sync", "failed")])
        self.assertEqual(self.records[0][6]["reason"], "OSError")

    def test_one_writer_in_the_lambda(self):
        """No second activity wrapper next to activity.record + who() (nightly finding C4)."""
        src = (pathlib.Path(self.h.__file__)).read_text()
        self.assertNotIn("def record_activity", src)
        self.assertNotIn('"owner", subject', src)


if __name__ == "__main__":
    unittest.main()
