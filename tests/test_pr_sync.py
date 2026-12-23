"""Open agent/* PRs that start to conflict (host/lib/devjobs/pr_sync.py): one card at a time, oldest ready PR first, the
Sync / Ignore taps, out-of-date cards, rescans, and when the check runs. Real git against a local bare "origin";
fake GitHub and Telegram.

- order: ready-for-review time (the latest ready_for_review event, else created_at); drafts skipped
- one card: only the oldest conflicting PR (Sync #N + Ignore, no Sync All), with conflicts, likely cause, the
  PRs touching the same files, and how many wait; the same PR + main commit never twice
- progression: synced, merged, closed, ignored or main moved -> the old card is marked out of date (edited, no
  buttons) and the next oldest conflicting PR gets the card, in any merge order
- a PR with a job queued or running holds the queue (no card for the next one)
- taps: Sync queues one sync job on the live card only; out-of-date, old (multi-PR) cards and Sync All are
  refused politely; Ignore skips the PR at this main commit and rescans
- rescans: the webhook's repo maps to a local clone, requests coalesce, one scan at a time
- when: webhook rescans and bridge start, never at a job's end, the bridge loop or a timer; no idle marker
- tracing: every scan, tap and ignore writes its action event (metadata only)
- Lambda: chat:sync / chat:syncignore taps are owner-checked; Sync queues and wakes, Ignore tells the host
  without waking it, Sync All is refused, each recorded through activity.record
"""

import contextlib
import inspect
import io
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
import time
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

from support import notice_sender
import support
from support import FakeGitHub, FakeTelegram
from ra_common import instance_switches

support.stub_boto3()
from devjobs import dev_jobs  # noqa: E402
from devjobs import pr_sync  # noqa: E402

GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def pr(number, branch, title="A change", repo="owner/repo", created=None, draft=False):
    return {"number": number, "title": title, "html_url": f"https://github.com/owner/repo/pull/{number}",
            "created_at": created or f"2026-12-01T10:{number % 60:02d}:00Z", "draft": draft,
            "head": {"ref": branch, "repo": {"full_name": repo}}}


def trace_events(action=None):
    out = []
    for f in pathlib.Path(os.environ["RA_TRACES"], "turns").glob("*.jsonl"):
        for line in f.read_text().splitlines():
            ev = json.loads(line)
            if ev.get("tool") == "pr_sync" and (action is None or ev["action"] == action):
                out.append(ev)
    return out


@unittest.skipUnless(shutil.which("git"), "needs git")
class GitCase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        env = mock.patch.dict(os.environ, dict(GIT_ENV, RA_TRACES=str(self.tmp / "traces")))
        env.start()
        self.addCleanup(env.stop)
        for target, name, value in ((dev_jobs, "WORKSPACE", self.tmp / "workspace"),
                                    (dev_jobs, "JOBS_DIR", self.tmp / "jobs"),
                                    (pr_sync, "STATE", self.tmp / "pr-sync.json"),
                                    (FakeGitHub, "open_list", []), (FakeGitHub, "ready_times", {})):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        (self.tmp / "jobs").mkdir()
        self.origin, self.clone = self.tmp / "origin.git", self.tmp / "workspace/r"
        self.sh(self.tmp, "init", "--quiet", "--bare", "-b", "main", str(self.origin))
        self.sh(self.tmp, "clone", "--quiet", str(self.origin), str(self.clone))
        for name in ("f.txt", "g.txt", "h.txt", "k.txt"):
            (self.clone / name).write_text("base\n")
        self.sh(self.clone, "add", ".")
        self.sh(self.clone, "commit", "--quiet", "-m", "base")
        self.sh(self.clone, "push", "--quiet", "origin", "HEAD:main")
        self.sh(self.clone, "remote", "set-head", "origin", "main")
        self.gh, self.tg = FakeGitHub(repo="owner/repo"), FakeTelegram(ids=True)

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

    def merge_branch(self, branch, number):
        """The owner merges agent PR `branch` on GitHub (it must merge cleanly)."""
        self.sh(self.clone, "fetch", "--quiet", "origin")
        self.sh(self.clone, "merge", "--quiet", "--no-ff", f"origin/{branch}", "-m", f"Merge pull request #{number}")
        self.sh(self.clone, "push", "--quiet", "origin", "main")
        FakeGitHub.open_list = [p for p in FakeGitHub.open_list if p["number"] != number]

    def sync_branch(self, branch, ours):
        """What a sync job does: merge main into the branch (keeping the branch's side), push it."""
        self.sh(self.clone, "fetch", "--quiet", "origin")
        self.sh(self.clone, "switch", "--quiet", "-c", f"sync-{branch}", f"origin/{branch}")
        self.sh(self.clone, "merge", "--quiet", "-X", "ours", "origin/main", "-m", f"Merge main into {branch}")
        self.sh(self.clone, "push", "--quiet", "origin", f"HEAD:{branch}")
        self.sh(self.clone, "switch", "--quiet", "main")

    def scan(self, **kw):
        return pr_sync.scan("r", notice_sender(self.tg), 1, gh=self.gh, **kw)

    def cards(self):
        """Card messages sent so far (text)."""
        return [s["text"] for s in self.tg.sent if s["text"].startswith("⚠️ PR conflicts")]

    def card_id(self, n=-1):
        return [s for s in self.tg.sent if s["buttons"]][n]["buttons"][0][0][1].split(":")[2]

    def edits(self):
        return getattr(self.tg, "edits", [])

    def presentation(self, token):
        card = next((s for s in self.tg.sent if s["buttons"] and token.split(":")[0] in s["buttons"][0][0][1]), None)
        sync = ":" in token
        return {"token": token, "chat_id": 1, "message_id": card["ids"][0] if card else None,
                "command": "sync_pr" if sync else "sync_ignore",
                "card_label": card["buttons"][0][0 if sync else 1][0] if card else "",
                "card_text": card["text"] if card else None}

    def tap(self, token):
        with mock.patch.object(pr_sync.accounts, "require_logged_in", lambda agent, account: None), \
                mock.patch.object(pr_sync.host_config, "default_agent", lambda: "claude"):
            return pr_sync.tap(self.presentation(token))

    def queued(self):
        return [j for j in dev_jobs.list_jobs() if j["status"] == "queued"]

    def finish_jobs(self):
        for j in dev_jobs.list_jobs():
            dev_jobs.save_job(dict(j, status="done"))


class ScanTest(GitCase):
    def test_a_scan_takes_the_reviews_waiting_for_its_repo(self):
        webhook, scan = "t_0000000000000031", "t_0123456789abcdef"
        with mock.patch.object(pr_sync, "local_repo", return_value="r"):
            pr_sync.record_webhook_review("owner/repo", {"number": 7, "id": 102, "commit": "a" * 40})
            pr_sync.record_webhook_review("owner/repo", {"number": 7, "id": 31, "commit": "a" * 40}, webhook)
        with mock.patch.object(pr_sync.outside_review, "take", return_value=("noop", "no_marker", {})) as take:
            self.scan(trace_id=scan)
            self.scan()
        self.assertEqual([(call.args[4], call.args[-1]) for call in take.call_args_list],
                         [(31, webhook), (102, scan)], "each once, oldest first")
        self.assertEqual([(ev["outcome"], ev["reason"], ev["trace_id"], ev["meta"]["pr"])
                          for ev in trace_events("pr_sync.review")],
                         [("noop", "no_marker", webhook, 7), ("noop", "no_marker", scan, 7)])

    def test_review_keeps_its_trace_across_a_failed_attempt(self):
        webhook = "t_0000000000000031"
        with mock.patch.object(pr_sync, "local_repo", return_value="r"):
            pr_sync.record_webhook_review("owner/repo", {"number": 7, "id": 31, "commit": "a" * 40}, webhook)
        with mock.patch.object(pr_sync.outside_review, "take", side_effect=[RuntimeError(), ("ok", None, {})]):
            self.scan()
            self.scan()
        self.assertEqual([(ev["outcome"], ev["trace_id"]) for ev in trace_events("pr_sync.review")],
                         [("error", webhook), ("ok", webhook)])

    def test_startup_scans_a_repo_with_only_a_waiting_review(self):
        with pr_sync.locked_state() as state:
            pr_sync.repo_state(state, "r")["reviews"] = {"31": {"number": 7, "commit": "a" * 40}}
            pr_sync.repo_state(state, "empty")["reviews"] = {}
        with (mock.patch.object(pr_sync.pr_subscriptions, "startup_repos", return_value=set()),
              mock.patch.object(pr_sync, "scan") as scan):
            pr_sync.scan_all(notice_sender(self.tg), 1)
        self.assertEqual([call.args[0] for call in scan.call_args_list], ["r"])

    def test_review_overflow_traces_only_the_oldest_review(self):
        with mock.patch.object(pr_sync, "local_repo", return_value="r"):
            for rid in (10, 9, *range(11, 60)):
                pr_sync.record_webhook_review("owner/repo", {"number": rid + 100, "id": rid, "commit": "a" * 40},
                                              f"t_{rid:016d}")
        self.assertEqual(set(pr_sync.read_state()["repos"]["r"]["reviews"]), {str(i) for i in range(10, 60)})
        (event,) = trace_events("pr_sync.review")
        self.assertEqual((event["outcome"], event["reason"], event["trace_id"], event["meta"]),
                         ("refused", "queue_full", "t_0000000000000009", {"pr": 109}))

    def test_push_refuses_a_disconnected_vault_in_any_origin_push_url(self):
        self.sh(self.clone, "remote", "set-url", "--push", "origin", str(self.origin))
        self.sh(self.clone, "remote", "set-url", "--add", "--push", "origin",
                "ssh://git@ssh.github.com:443/Owner/Notes.git")
        vault = {"enabled": False, "repo": "owner/notes", "clone_path": str(self.tmp / "notes")}

        real_run = subprocess.run

        def local_git(command, **kwargs):
            self.assertNotEqual(command[:2], ["git", "push"])
            return real_run(command, **kwargs)

        with (mock.patch.object(instance_switches, "load", return_value={"vault": vault}),
              mock.patch.object(subprocess, "run", side_effect=local_git)):
            dev_jobs.git(self.clone, "fetch", "origin")
            with self.assertRaisesRegex(dev_jobs.JobError, "vault is disabled"):
                dev_jobs.git(self.clone, "push", "--quiet", "origin", "HEAD:refs/heads/agent/job", check=False)

    def test_disconnected_vault_is_not_fetched_or_pushed(self):
        vault = {"enabled": False, "repo": "owner/r", "clone_path": str(self.clone)}
        with (mock.patch.object(instance_switches, "load", return_value={"vault": vault}),
              mock.patch.object(self.gh, "open_prs") as open_prs,
              mock.patch.object(dev_jobs.subprocess, "run") as command):
            self.assertIsNone(self.scan(trace_id="t_0123456789abcdef"))
            command.assert_not_called()
            for verb in ("fetch", "push"):
                with self.assertRaisesRegex(dev_jobs.JobError, "vault is disabled"):
                    dev_jobs.git(self.clone, verb, "origin")
            self.assertTrue(all(call.args[0][:2] == ["git", "rev-parse"] for call in command.call_args_list))
            open_prs.assert_not_called()
        [event] = trace_events("pr_sync.scan")
        self.assertEqual((event["outcome"], event["reason"], event["trace_id"]),
                         ("refused", "vault_disabled", "t_0123456789abcdef"))

    def test_a_card_to_a_migrated_dev_chat_goes_to_the_supergroup(self):
        from chat import chat_delivery, dev_chat
        old, new = "-1009184937176", -1007397461802
        self.addCleanup(dev_chat.STATE.unlink, missing_ok=True)
        dev_chat.save(old, "Dev")
        self.tg.refuse = {old: {"ok": False, "error_code": 400, "parameters": {"migrate_to_chat_id": new},
                                "description": "Bad Request: group chat was upgraded to a supergroup chat"}}
        self.branch("agent/a-aaaaaa", ["f.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa", "Activity log")]
        self.merge_on_main(["f.txt"])
        reports = []
        with mock.patch.object(chat_delivery, "report", lambda what, chat, reason, sent_to=None, **kw: reports.append((what, chat))):
            self.assertEqual(pr_sync.scan("r", notice_sender(self.tg), old, gh=self.gh, owner=1), 76)
        self.assertEqual([s["chat_id"] for s in self.tg.sent], [old, str(new)])
        self.assertTrue(self.tg.sent[-1]["text"].startswith("⚠️ PR conflicts with main\nRepo: r"))
        self.assertEqual(dev_chat.get(), str(new), "dev-chat.json follows")
        self.assertEqual(json.loads(pr_sync.STATE.read_text())["cards"][self.card_id()]["chat_id"], str(new), "taps and edits there")
        self.assertEqual(reports, [(("devchat", "pr76"), old)])
        (ev,) = trace_events("pr_sync.scan")
        self.assertEqual(ev["meta"]["delivered"], "moved")

    def test_a_card_to_a_gone_dev_chat_comes_to_the_owner_with_a_line(self):
        from chat import chat_delivery, dev_chat
        self.addCleanup(dev_chat.STATE.unlink, missing_ok=True)
        dev_chat.save("-1001", "Dev")
        self.tg.refuse = {"-1001": FakeTelegram.GONE}
        self.branch("agent/a-aaaaaa", ["f.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa", "Activity log")]
        self.merge_on_main(["f.txt"])
        with mock.patch.object(chat_delivery, "report", lambda *a, **kw: None):
            self.assertEqual(pr_sync.scan("r", notice_sender(self.tg), "-1001", gh=self.gh, owner=1), 76)
        self.assertEqual(self.tg.sent[-1]["chat_id"], 1)
        self.assertEqual(self.tg.sent[-1]["text"].split("\n")[1],
                         '↪️ Sent here: dev chat "Dev" is not usable (bot removed); Run /devchat here in the group.')

    def test_no_second_conflict_card_after_an_unknown_send(self):
        self.branch("agent/a-aaaaaa", ["f.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa", "Activity log")]
        self.merge_on_main(["f.txt"])
        self.tg.refuse["1"] = {"ok": False, "error_code": 502}
        self.assertIsNone(self.scan())
        self.tg.refuse.clear()
        self.assertIsNone(self.scan())
        self.assertEqual(len(self.cards()), 1)
        self.assertEqual(trace_events("pr_sync.scan")[-1]["meta"]["card"], "unconfirmed")

    def test_one_card_for_the_oldest_conflicting_pr(self):
        self.branch("agent/a-aaaaaa", ["f.txt", "g.txt"])
        self.branch("agent/b-bbbbbb", ["g.txt"])
        self.branch("agent/c-cccccc", ["h.txt"])  # stays clean
        self.branch("agent/d-dddddd", ["f.txt"])  # a draft: skipped, but its overlap counts
        self.branch("feature/x", ["f.txt"])  # not a job branch
        FakeGitHub.open_list = [pr(77, "agent/b-bbbbbb", "Other"), pr(76, "agent/a-aaaaaa", "Activity log"),
                                pr(78, "agent/c-cccccc"), pr(79, "feature/x"), pr(80, "agent/a-aaaaaa", repo="fork/r"),
                                pr(81, "agent/d-dddddd", draft=True)]
        sha = self.merge_on_main(["f.txt", "g.txt"])
        self.assertEqual(self.scan(), 76)
        (text,) = self.cards()
        self.assertEqual(text, "\n".join([
            "⚠️ PR conflicts with main", "Repo: r", "#76 · Activity log",
            "2 conflicting files · Validate: not run (conflicts)",
            "Sync merges main into the branch in a dev job, then reviews the merge.",
            "Ignore skips this PR at this base commit.",
            "Overlaps: #77, #81 (same files; likely another sync after this one)",
            "1 more conflicting PR waits for its turn.", "── Details ──", f"Base: main {sha[:7]}",
            "Conflicts: 2 files: f.txt, g.txt", "Likely cause: #75 Approvals go to the chat"]))
        card = self.card_id()
        rows = self.tg.sent[-1]["buttons"]
        self.assertEqual(rows, [[("Sync #76", f"chat:sync:{card}:76"), ("Ignore", f"chat:syncignore:{card}")]])
        for _, data in sum(rows, []):
            self.assertLessEqual(len(data.encode()), 64)  # Telegram's callback_data limit
        self.assertEqual(self.scan(), None)  # same PR, same main: no second card
        self.assertEqual(len(self.cards()), 1)

    def test_ordered_by_ready_for_review_time(self):
        self.branch("agent/a-aaaaaa", ["f.txt"])
        self.branch("agent/b-bbbbbb", ["f.txt"])
        # #76 was opened first but as a draft, ready only after #77 was opened.
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa", created="2026-12-01T09:00:00Z"),
                                pr(77, "agent/b-bbbbbb", created="2026-12-01T10:00:00Z")]
        FakeGitHub.ready_times = {76: ["2026-12-01T09:30:00Z", "2026-12-01T11:00:00Z"]}
        self.merge_on_main(["f.txt"])
        self.assertEqual(self.scan(), 77)
        self.assertEqual(json.loads(pr_sync.STATE.read_text())["repos"]["r"]["ready"],
                         {"76": "2026-12-01T11:00:00Z", "77": "2026-12-01T10:00:00Z"})
        asked = [c for c in self.gh.calls if c[0] == "ready_for_review_times"]
        self.scan()
        self.assertEqual([c for c in self.gh.calls if c[0] == "ready_for_review_times"], asked)  # kept, not asked again

    def test_a_draft_again_loses_its_place(self):
        self.branch("agent/a-aaaaaa", ["f.txt"])
        self.branch("agent/b-bbbbbb", ["f.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa"), pr(77, "agent/b-bbbbbb")]
        self.merge_on_main(["f.txt"])
        self.assertEqual(self.scan(), 76)
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa", draft=True), pr(77, "agent/b-bbbbbb")]
        self.assertEqual(self.scan(), 77)
        updated = self.edits()[-1][2]
        self.assertEqual(updated.splitlines()[-1], "🗑 Out of date: #76 is a draft now.")
        self.assertIn("Conflicts:", updated.detail)
        self.assertNotIn("Out of date", updated.detail)
        FakeGitHub.ready_times = {76: ["2026-12-02T08:00:00Z"]}  # ready again, now after #77
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa"), pr(77, "agent/b-bbbbbb")]
        self.assertEqual(self.scan(), None)  # #77's card stays
        self.assertNotIn("76", json.loads(pr_sync.STATE.read_text())["repos"]["r"]["done"])

    def test_a_busy_oldest_pr_holds_the_queue(self):
        self.branch("agent/a-aaaaaa", ["f.txt"])
        self.branch("agent/b-bbbbbb", ["g.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa"), pr(77, "agent/b-bbbbbb")]
        self.merge_on_main(["f.txt", "g.txt"])
        dev_jobs.save_job({"id": "q00001", "repo": "r", "task": "t", "status": "queued", "created": "x",
                           "continues": {"pr": 76, "branch": "agent/a-aaaaaa"}})
        self.assertEqual(self.scan(), None)
        self.assertEqual(self.tg.sent, [])
        self.finish_jobs()
        self.assertEqual(self.scan(), 76)

    def test_no_card_without_telegram(self):
        self.branch("agent/a-aaaaaa", ["f.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa")]
        self.merge_on_main(["f.txt"])
        self.assertEqual(pr_sync.scan("r", None, None, gh=self.gh), None)
        self.assertEqual(self.scan(), 76)  # nothing was marked as sent

    def test_a_refused_send_tries_again(self):
        self.branch("agent/a-aaaaaa", ["f.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa")]
        self.merge_on_main(["f.txt"])
        self.tg.refuse = {"1": FakeTelegram.GONE}
        self.assertEqual(self.scan(), None)
        self.tg.refuse = {}
        self.assertEqual(self.scan(), 76)

    def test_every_scan_writes_its_trace_event(self):
        self.branch("agent/a-aaaaaa", ["f.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa", "Secret title")]
        self.merge_on_main(["f.txt"])
        self.scan(trigger="webhook", trace_id="t_0123456789abcdef")
        self.scan()
        first, second = trace_events("pr_sync.scan")
        self.assertEqual((first["trace_id"], first["outcome"]), ("t_0123456789abcdef", "ok"))
        self.assertEqual(first["meta"], {"trigger": "webhook", "repo": "r", "open_prs": 1, "ready_prs": 1,
                                         "conflicting": 1, "card": "sent", "outdated": False})
        self.assertEqual((second["meta"]["trigger"], second["meta"]["card"]), ("start", "kept"))
        self.assertTrue(second["trace_id"].startswith("t_"))
        self.assertNotIn("Secret title", json.dumps([first, second]))  # metadata only
        with mock.patch.object(dev_jobs, "git", side_effect=dev_jobs.JobError("fetch failed")):
            with self.assertRaises(dev_jobs.JobError):
                self.scan()
        self.assertEqual((trace_events()[-1]["outcome"], trace_events()[-1]["reason"]), ("error", "JobError"))


class ProgressionTest(GitCase):
    """#76 and #78 conflict with main (f.txt, g.txt), #77 is clean; the owner merges in different orders."""

    def setUp(self):
        super().setUp()
        self.branch("agent/a-aaaaaa", ["f.txt"])
        self.branch("agent/b-bbbbbb", ["h.txt"])
        self.branch("agent/c-cccccc", ["g.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa"), pr(77, "agent/b-bbbbbb"), pr(78, "agent/c-cccccc")]
        self.merge_on_main(["f.txt", "g.txt"])
        self.assertEqual(self.scan(), 76)

    def test_merge_the_clean_one_first(self):
        first = self.card_id()
        self.merge_branch("agent/b-bbbbbb", 77)  # 2 before 1: main moves, #76 still conflicts
        sha = self.sh(self.origin, "rev-parse", "main")
        self.assertEqual(self.scan(), 76)
        self.assertEqual(self.edits()[-1][2].splitlines()[-1], f"🗑 Out of date: main moved to {sha[:7]}.")
        self.assertIn(f"Base: main {sha[:7]}", self.cards()[-1])
        self.assertTrue(self.tap(f"{first}:76").startswith("⚠️ Card out of date"))  # the old card's button
        self.assertEqual(self.queued(), [])
        self.assertTrue(self.tap(f"{self.card_id()}:76").startswith("🛠 Sync job queued"))
        self.assertEqual(self.scan(), None)  # #76's sync job holds the queue
        self.sync_branch("agent/a-aaaaaa", "f.txt")  # the job pushes: GitHub's synchronize -> rescan
        self.finish_jobs()
        self.assertEqual(self.scan(), 78)
        self.merge_branch("agent/a-aaaaaa", 76)
        self.assertEqual(self.scan(), 78)  # main moved: #78 again on a fresh card
        self.assertEqual(self.edits()[-1][2].splitlines()[-1].split(" to ")[0], "🗑 Out of date: main moved")

    def test_sync_then_merge_in_order(self):
        self.assertTrue(self.tap(f"{self.card_id()}:76").startswith("🛠 Sync job queued"))
        self.sync_branch("agent/a-aaaaaa", "f.txt")
        self.finish_jobs()
        self.assertEqual(self.scan(), 78)
        self.merge_branch("agent/a-aaaaaa", 76)
        self.assertEqual(self.scan(), 78)
        self.assertTrue(self.tap(f"{self.card_id()}:78").startswith("🛠 Sync job queued"))
        self.sync_branch("agent/c-cccccc", "g.txt")
        self.finish_jobs()
        self.assertEqual(self.scan(), None)  # nothing conflicts any more
        self.merge_branch("agent/c-cccccc", 78)
        self.merge_branch("agent/b-bbbbbb", 77)
        self.assertEqual(self.scan(), None)
        self.assertEqual(len(self.cards()), 3)

    def test_the_card_pr_closed_or_clean_moves_on(self):
        FakeGitHub.open_list = [p for p in FakeGitHub.open_list if p["number"] != 76]  # closed on GitHub
        self.assertEqual(self.scan(), 78)
        self.assertEqual(self.edits()[-1][2].splitlines()[-1], "🗑 Out of date: #76 was merged or closed.")
        self.sync_branch("agent/c-cccccc", "g.txt")  # someone fixed #78 by hand
        self.assertEqual(self.scan(), None)
        self.assertEqual(self.edits()[-1][2].splitlines()[-1], "🗑 Out of date: #78 merges cleanly now.")
        self.assertEqual(self.edits()[-1][:2], (1, self.tg.sent[-1]["ids"][0]))

    def test_an_older_pr_ready_again_comes_first(self):
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa", draft=True), pr(77, "agent/b-bbbbbb"),
                                pr(78, "agent/c-cccccc")]
        self.assertEqual(self.scan(), 78)
        FakeGitHub.open_list[0] = pr(76, "agent/a-aaaaaa")  # ready again, but marked so before #78 existed
        FakeGitHub.ready_times = {76: ["2026-12-01T10:00:00Z"]}
        self.assertEqual(self.scan(), 76)
        self.assertEqual(self.edits()[-1][2].splitlines()[-1], "🗑 Out of date: #76 comes first.")

    def test_ignore_moves_on_and_a_new_main_brings_it_back(self):
        card = self.card_id()
        auth = types.SimpleNamespace(mode="token")
        with mock.patch.object(dev_jobs, "github_repo", lambda d: "owner/repo"), \
                mock.patch.object(dev_jobs, "GitHubAuth", lambda repo, note: auth), \
                mock.patch.object(dev_jobs, "GitHub", lambda a, repo: self.gh):
            self.assertEqual(pr_sync.ignore(self.presentation(card), notice_sender(self.tg), 1), "r")
            self.assertTrue(pr_sync.wait_for_rescans())
        self.assertEqual(self.cards()[-1].split("\n")[2], "#78 · A change")  # the rescan sent #78's card
        self.assertEqual(self.edits(), [])  # the ignored card isn't touched (the Lambda marked it)
        self.assertIsNone(pr_sync.ignore(self.presentation(card), notice_sender(self.tg), 1))  # a second Ignore changes nothing
        self.assertTrue(self.tap(f"{card}:76").startswith("⚠️ Card out of date"))
        self.merge_branch("agent/b-bbbbbb", 77)
        self.assertEqual(self.scan(), 76)  # a new main commit: #76 is the oldest again
        self.assertEqual(len(self.cards()), 3)
        self.assertEqual([e["outcome"] for e in trace_events("pr_sync.ignore")], ["ok", "refused"])


class TapTest(GitCase):
    def card(self):
        self.branch("agent/a-aaaaaa", ["f.txt"])
        FakeGitHub.open_list = [pr(76, "agent/a-aaaaaa", "Activity log")]
        self.merge_on_main(["f.txt"])
        dev_jobs.save_job({"id": "old076", "repo": "r", "task": "The original task.", "agent": "codex",
                           "account": "alt", "status": "done", "created": "2026-12-01T00:00:00Z",
                           "branch": "agent/a-aaaaaa", "pr_number": 76})
        self.scan()
        return self.card_id()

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
        (sync_event,) = trace_events("pr_sync.sync")
        self.assertEqual(job["origin_trace_id"], sync_event["trace_id"])
        self.assertNotEqual(job["trace_id"], job["origin_trace_id"])
        self.assertIn("Sync jobs run next, ahead of other queued jobs; /jobs lists them.", out)
        again = self.tap(f"{card}:76")  # a second tap: no second job
        self.assertEqual(again.splitlines()[:2], ["⚠️ Card out of date",
                                                  "Reason: a sync job was already queued from it"])
        self.assertEqual(len(self.queued()), 1)
        self.assertEqual([(e["outcome"], e["reason"]) for e in trace_events("pr_sync.sync")],
                         [("ok", None), ("refused", "out_of_date")])

    def test_sync_tap_keeps_the_profile_that_ran_the_pr_job(self):
        card = self.card()
        earlier = dev_jobs.load_job("old076")
        profile_id = "p-" + "1" * 24
        earlier.update(route_id="codex-alt", run_profile_id=profile_id)
        dev_jobs.save_job(earlier)
        target = types.SimpleNamespace(agent="claude", binding=lambda default: "main")
        with mock.patch.object(pr_sync.named_profiles, "resolve_pin", return_value=target) as resolve:
            self.assertTrue(self.tap(f"{card}:76").startswith("🛠 Sync job queued"))
        resolve.assert_called_once_with(profile_id)
        (job,) = self.queued()
        self.assertEqual((job["agent"], job["account"]), ("claude", "main"))
        self.assertEqual((job["route_id"], job["route_mode"]), (profile_id, "none"))

    def test_sync_all_and_old_cards_are_out_of_date(self):
        card = self.card()
        self.assertIn("Reason: Sync All is gone", self.tap(f"{card}:all"))
        with pr_sync.locked_state() as state:  # a card from before one-card-at-a-time
            state["cards"]["0badcafe"] = {"repo": "r", "chat_id": 1, "base": "main", "base_sha": "x",
                                          "prs": [{"number": 76, "title": "t", "branch": "agent/a-aaaaaa"}]}
        self.assertIn("Reason: it's from before one card at a time", self.tap("0badcafe:76"))
        self.assertEqual(self.queued(), [])

    def test_unknown_cards_and_prs_queue_nothing(self):
        card = self.card()
        for token in ("00000000:76", f"{card}:99", "nothex!:76", f"{card}:x", ""):
            self.assertTrue(self.tap(token).startswith("❓"), token)
        self.assertEqual(self.queued(), [])

    def test_a_job_that_cant_log_in_is_not_queued_and_the_card_comes_again(self):
        card = self.card()

        def refuse(agent, account):
            raise ValueError(f"{agent} ({account}) isn't logged in")
        with mock.patch.object(pr_sync.accounts, "require_logged_in", refuse):
            out = pr_sync.tap(self.presentation(f"{card}:76"))
        self.assertIn("#76 · not queued: codex (alt) isn't logged in", out)
        self.assertTrue(out.startswith("⚠️ Nothing queued"))
        self.assertEqual(self.scan(), 76)  # a fresh card to tap once the login is back

    def test_card_origins_still_find_the_jobs_conversation(self):
        dev_jobs.save_job({"id": "old077", "repo": "r", "task": "x", "status": "done", "created": "2026-12-02",
                           "branch": "agent/a-aaaaaa", "pr_number": 76, "chat_id": 5,
                           "origin": {"conv_id": "c1", "account": "main"}})
        card = self.card()
        self.assertEqual(pr_sync.card_origins(card), [{"conv": "c1", "chat": "5", "account": "main", "prs": [76]}])


class RescanTest(GitCase):
    def test_the_webhook_repo_maps_to_its_clone(self):
        self.sh(self.clone, "remote", "set-url", "origin", "git@github.com:Owner/Repo.git")
        self.assertEqual(pr_sync.local_repo("owner/repo"), "r")
        self.assertIsNone(pr_sync.local_repo("owner/other"))
        self.assertIsNone(pr_sync.local_repo("../../etc"))
        self.assertIsNone(pr_sync.local_repo(None))
        self.assertFalse(pr_sync.request_rescan("owner/other", notice_sender(self.tg), 1, "t_00000000000000aa"))
        (ev,) = trace_events("pr_sync.rescan")
        self.assertEqual((ev["trace_id"], ev["outcome"], ev["reason"]), ("t_00000000000000aa", "refused",
                                                                         "unknown_repo"))

    def test_requests_coalesce_and_scans_run_one_at_a_time(self):
        self.sh(self.clone, "remote", "set-url", "origin", "https://github.com/owner/repo.git")
        started, release, calls = threading.Event(), threading.Event(), []

        def scan(repo, tg, chat_id, trigger="start", trace_id=None, **kw):
            calls.append((repo, trigger, trace_id))
            started.set()
            release.wait(5)
        with mock.patch.object(pr_sync, "scan", scan):
            self.assertTrue(pr_sync.request_rescan("owner/repo", notice_sender(self.tg), 1, "t_0000000000000001"))
            self.assertTrue(started.wait(5))  # the first scan runs...
            for n in (2, 3, 4):  # ...a burst meanwhile is one more scan
                pr_sync.request_rescan("owner/repo", notice_sender(self.tg), 1, f"t_000000000000000{n}")
            release.set()
            self.assertTrue(pr_sync.wait_for_rescans())
        self.assertEqual(calls, [("r", "webhook", "t_0000000000000001"), ("r", "webhook", "t_0000000000000002")])
        self.assertEqual([e["reason"] for e in trace_events("pr_sync.rescan")], ["coalesced", "coalesced"])

    def test_a_failing_scan_never_stops_the_thread(self):
        self.sh(self.clone, "remote", "set-url", "origin", "https://github.com/owner/repo.git")
        with mock.patch.object(pr_sync, "scan", side_effect=RuntimeError("GitHub down")):
            pr_sync.request_rescan("owner/repo", notice_sender(self.tg), 1)
            self.assertTrue(pr_sync.wait_for_rescans())
        self.assertIsNone(pr_sync._rescans["worker"])


class WhenTest(unittest.TestCase):
    def test_a_job_end_never_scans(self):
        self.assertFalse(hasattr(dev_jobs, "check_open_prs"))
        self.assertNotIn("import pr_sync", inspect.getsource(dev_jobs.run_job))
        self.assertNotIn("pr_sync.scan", (support.ROOT / "host/lib/devjobs/dev_jobs.py").read_text())

    def test_bridge_start_checks_but_never_its_loop_or_a_timer(self):
        from chat import chat_bridge, telegram_bridge
        self.assertIn("pr_sync.scan_all", inspect.getsource(telegram_bridge.main))
        for fn in (chat_bridge.Bridge.run, chat_bridge.Bridge.poll, chat_bridge.Bridge.idle_tick):
            self.assertNotIn("pr_sync", inspect.getsource(fn))
        systemd = support.ROOT / "host/systemd"
        for unit in systemd.glob("*"):
            self.assertNotIn("pr_sync", unit.read_text(), unit.name)
        self.assertFalse(hasattr(pr_sync, "idle_stop"))  # never touches the idle marker: not owner activity

    def test_scan_all_covers_every_job_repo_and_survives_errors(self):
        jobs = [{"repo": "a"}, {"repo": "b"}, {"repo": "a"}, {}]
        seen = []

        def scan(repo, tg, chat, **kw):
            seen.append(repo)
            raise RuntimeError("boom")
        with mock.patch.object(dev_jobs, "list_jobs", lambda: jobs), mock.patch.object(pr_sync, "scan", scan):
            pr_sync.scan_all(notice_sender(FakeTelegram()), 1)
        self.assertEqual(seen, ["a", "b"])


class BridgeTest(unittest.TestCase):
    def setUp(self):
        from chat import chat_bridge
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.tg, self.sqs = FakeTelegram(), support.SQSDeletes()
        self.bridge = chat_bridge.Bridge(notice_sender(self.tg), self.sqs, "q", {"42"}, {}, marker_path=self.tmp / "m.json", owner=42)

    def dispatch(self, body, mid="m1"):
        self.bridge.dispatch({"MessageId": mid, "ReceiptHandle": f"h-{mid}", "Body": json.dumps(body),
                              "Attributes": {"SentTimestamp": "1"}})

    def wait(self, cond):
        deadline = time.monotonic() + 5
        while not cond() and time.monotonic() < deadline:
            time.sleep(0.01)

    def test_a_webhook_rescan_is_no_turn_and_no_owner_activity(self):
        calls = []
        with mock.patch.object(pr_sync, "request_rescan", lambda *a: calls.append(a)):
            self.dispatch({"command": "pr_rescan", "repo": "owner/repo", "trace_id": "t_0000000000000001"})
        self.assertEqual(calls, [("owner/repo", self.bridge.notices, 42, "t_0000000000000001")])
        self.assertEqual(self.bridge.pending, {})
        self.assertIn("h-m1", self.sqs.deleted)
        self.assertEqual(self.bridge.marker, {})
        self.assertEqual(self.tg.sent, [])

    def test_a_ci_completion_records_before_ack_without_chat_activity(self):
        from devjobs import ci_results
        from test_ci_results import message

        body = dict(message(), command="ci_run")
        with mock.patch.dict(os.environ, {"RA_TRACES": str(self.tmp / "traces")}), \
                mock.patch.object(ci_results, "read_actions", return_value={"summary_status": "summary_missing"}):
            self.dispatch(body)
            self.wait(lambda: self.sqs.deleted)
        self.assertEqual(self.sqs.deleted, ["h-m1"])
        (file,) = (self.tmp / "traces/turns").glob("*.jsonl")
        event = json.loads(file.read_text())
        self.assertEqual((event["action"], event["trace_id"]), ("ci.run", body["trace_id"]))
        self.assertEqual(self.bridge.pending, {})
        self.assertEqual(self.bridge.marker, {})
        self.assertEqual(self.tg.sent, [])

    def test_ci_queue_waits_for_local_rate_limit_to_clear(self):
        from devjobs import ci_results
        from test_ci_results import message

        body = dict(message(), command="ci_run")
        self.bridge.ci_inbox = ci_results.CompletionInbox("activity", self.tmp / "receipts.json")
        replies = [{"summary_status": s} for s in ("summary_rate_limited", "summary_missing")]
        with (mock.patch.dict(os.environ, {"RA_TRACES": str(self.tmp / "traces")}),
              mock.patch.object(ci_results, "read_actions", side_effect=replies) as read,
              mock.patch.object(ci_results, "time", wraps=time) as clock):
            clock.monotonic.return_value = 0
            self.dispatch(body)
            self.wait(lambda: not self.bridge.ci_lock.locked())
            self.assertEqual(self.sqs.deleted, [])
            self.dispatch(body)
            self.wait(lambda: not self.bridge.ci_lock.locked())
            self.assertEqual(self.sqs.deleted, [])
            self.assertEqual(read.call_count, 1)
            clock.monotonic.return_value = ci_results.REPLAY_INTERVAL
            self.dispatch(body)
            self.wait(lambda: self.sqs.deleted)
            self.assertEqual(read.call_count, 2)
        self.assertEqual(self.sqs.deleted, ["h-m1"])

    def test_a_submitted_review_is_saved_before_ack_and_rescan(self):
        body = {"command": "pr_rescan", "repo": "owner/repo", "trace_id": "t_0000000000000001",
                "review": {"number": 7, "id": 31, "commit": "a" * 40}}
        with mock.patch.object(pr_sync, "record_webhook_review", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                self.dispatch(body)
        self.assertEqual(self.sqs.deleted, [])
        with mock.patch.object(pr_sync, "STATE", self.tmp / "pr-sync.json"), \
                mock.patch.object(pr_sync, "local_repo", return_value="r"), \
                mock.patch.object(pr_sync, "request_rescan") as scan:
            self.dispatch(body)
            self.dispatch(dict(body, trace_id="invalid", review={"number": 7, "id": 32, "commit": "b" * 40}), "m2")
            with pr_sync.locked_state() as state:
                self.assertEqual(state["repos"]["r"]["reviews"], {
                    "31": {"number": 7, "commit": "a" * 40, "trace_id": body["trace_id"]},
                    "32": {"number": 7, "commit": "b" * 40}})
        self.assertEqual(scan.call_count, 2)
        self.assertEqual(self.sqs.deleted, ["h-m1", "h-m2"])

    def test_unmerged_close_is_saved_before_ack_and_rescan(self):
        body = {"command": "pr_rescan", "repo": "owner/repo", "trace_id": "t_0000000000000001",
                "unmerged_close": {"number": 7, "at": 1796605200}}
        with mock.patch.object(pr_sync, "record_webhook_close", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                self.dispatch(body)
        self.assertEqual(self.sqs.deleted, [])
        with mock.patch.object(pr_sync, "record_webhook_close") as record, \
                mock.patch.object(pr_sync, "request_rescan") as scan:
            self.dispatch(body)
        record.assert_called_once_with(body["repo"], body["unmerged_close"], body["trace_id"])
        scan.assert_called_once()
        self.assertEqual(self.sqs.deleted, ["h-m1"])

    def test_sync_tap_reaches_the_bridge_and_runs_on_a_thread(self):
        """The bug this fixes: sync_pr wasn't among the bridge's button commands, so the tap was dropped."""
        with mock.patch.object(pr_sync, "tap", lambda body: f"🛠 Sync job queued\n{body['token']} {body['chat_id']}"):
            self.dispatch({"command": "sync_pr", "chat_id": 42, "user_id": "42", "token": "abcd1234:76"})
            self.wait(lambda: self.tg.sent)
        self.assertEqual(self.tg.sent[0]["text"], "🛠 Sync job queued\nabcd1234:76 42")
        self.assertEqual(self.bridge.pending, {})

    def test_ignore_tap_tells_pr_sync_quietly(self):
        calls = []
        with mock.patch.object(pr_sync, "ignore", lambda *a: calls.append(a)):
            self.dispatch({"command": "sync_ignore", "chat_id": 42, "user_id": "42", "token": "abcd1234"})
            self.wait(lambda: calls)
        self.assertEqual(calls[0][0]["token"], "abcd1234")
        self.assertEqual(calls[0][1:], (self.bridge.notices, 42))
        self.assertEqual(self.tg.sent, [])

    def test_only_allowlisted_users(self):
        with mock.patch.object(pr_sync, "tap", side_effect=AssertionError("ran")), \
                mock.patch.object(pr_sync, "ignore", side_effect=AssertionError("ran")):
            self.dispatch({"command": "sync_pr", "chat_id": 42, "user_id": "999", "token": "abcd1234:76"})
            self.dispatch({"command": "sync_ignore", "chat_id": 42, "user_id": "999", "token": "abcd1234"}, "m2")
        time.sleep(0.05)
        self.assertEqual(self.tg.sent, [])
        self.assertEqual(self.sqs.deleted, ["h-m1", "h-m2"])


class TelegramEditTest(unittest.TestCase):
    def test_edit_keeps_the_bold_title_and_drops_the_buttons(self):
        from chat import telegram_api
        tg, calls = telegram_api.Telegram("x"), []
        tg.call = lambda method, **params: calls.append((method, params)) or {"ok": True, "result": {"message_id": 5}}
        self.assertTrue(tg.edit(1, 5, "⚠️ PR conflicts with main\nRepo: r\n\n🗑 Out of date: #76 merges cleanly now."))
        ((method, params),) = calls
        self.assertEqual((method, params["chat_id"], params["message_id"]), ("editMessageText", 1, 5))
        self.assertEqual(params["reply_markup"], {"inline_keyboard": []})
        self.assertEqual(params["entities"][0]["type"], "bold")
        tg.call = lambda method, **params: None  # Telegram unreachable
        self.assertFalse(tg.edit(1, 5, "x"))


class LambdaTapTest(unittest.TestCase):
    USER = "42"

    @classmethod
    def setUpClass(cls):
        os.environ.update(INSTANCE_ID="i-1", SECRETS_PREFIX="/ra/secrets", ALLOWED_USER_IDS=cls.USER,
                          CHAT_QUEUE_URL="https://sqs/q")
        support.add_wake_bot_src()
        import bridge_taps
        import handler
        import telegram_bot
        import telegram_cards
        cls.h, cls.bt, cls.tg_cards, cls.tb = handler, bridge_taps, telegram_cards, telegram_bot

    def chat_tap(self, cq):
        """The chat: button handler (bridge_taps) on the tap Telegram's callback query becomes."""
        return self.bt.handle_chat_callback(self.tg_cards.parse(cq))

    def setUp(self):
        self.queued, self.api, self.records, self.started = [], [], [], []
        h = self.h
        self.addCleanup(setattr, self.tb, "telegram_api", self.tb.telegram_api)
        saved = {k: getattr(h, k) for k in ("sqs", "instance", "CHAT_QUEUE_URL", "ALLOWED_USER_IDS",
                                            "ec2")}
        self.addCleanup(lambda: [setattr(h, k, v) for k, v in saved.items()])
        p = mock.patch.object(h.activity, "record", lambda *a, **k: self.records.append(a))
        p.start()
        self.addCleanup(p.stop)
        h.CHAT_QUEUE_URL, h.ALLOWED_USER_IDS = "https://sqs/q", {self.USER}
        h.sqs = types.SimpleNamespace(send_message=lambda QueueUrl, MessageBody: self.queued.append(
            json.loads(MessageBody)))
        h.instance = lambda: {"State": {"Name": "stopped"}}
        h.ec2 = types.SimpleNamespace(start_instances=lambda InstanceIds: self.started.append(InstanceIds))
        self.tb.telegram_api = lambda method, **kw: self.api.append((method, kw))
        self.keyboard = [[{"text": "Sync #76", "callback_data": "chat:sync:abcd1234:76"},
                          {"text": "Ignore", "callback_data": "chat:syncignore:abcd1234"}]]

    TEXT = pr_sync.card_message("o/r", "main", "f" * 40, {"number": 76, "title": "Fix the bot", "files": ["a.py"],
                                                          "overlaps": [77]}, "abcd1234", 2)[0]

    def tap(self, data, user=None, text=None):
        msg = {"message_id": 7, "chat": {"id": 1}, "text": text or self.TEXT,
               "reply_markup": {"inline_keyboard": self.keyboard}}
        r = self.chat_tap({"id": "cb", "data": data, "from": {"id": int(user or self.USER)},
                                         "message": msg})
        return json.loads(r["body"]) if r["body"].startswith("{") else r["body"]

    def test_folded_taps_bind_the_stored_target_warning_and_message(self):
        from chat import telegram_format
        from ra_common.text import Detailed
        card = {"repo": "o/r", "chat_id": "1", "message_id": "7", "text": self.TEXT,
                "status": "open", "prs": [{"number": 76, "branch": "agent/abc"}], "base_sha": "f" * 40}
        state = {"cards": {"abcd1234": card}, "repos": {"o/r": {"live": "abcd1234"}}}
        with (mock.patch.object(pr_sync, "locked_state", lambda: contextlib.nullcontext(state)),
              mock.patch.object(pr_sync, "stale_reason", return_value=None),
              mock.patch.object(pr_sync, "set_status") as mark, mock.patch.object(pr_sync, "busy_prs", return_value={}),
              mock.patch.object(pr_sync, "queue_sync", return_value={"id": "abc123"}) as sync):
            for shown in (self.TEXT.replace("o/r", "o/other"), self.TEXT.replace("#76 ·", "#78 ·"),
                          self.TEXT.replace("not run (conflicts)", "passed"), self.TEXT):
                entities = telegram_format.notice_entities(shown, Detailed.restore(shown).detail)
                self.assertEqual(entities[-1]["type"], "expandable_blockquote")
                for button in self.keyboard[0]:
                    msg = {"message_id": 7, "chat": {"id": 1}, "text": shown, "entities": entities,
                           "reply_markup": {"inline_keyboard": self.keyboard}}
                    self.queued.clear()
                    self.chat_tap({"id": "cb", "data": button["callback_data"], "from": {"id": 42}, "message": msg})
                    if not self.queued:
                        self.assertIn("#78 ·", shown)
                        self.assertEqual(button["text"], "Sync #76")
                        continue
                    body, = self.queued
                    action = pr_sync.tap if body["command"] == "sync_pr" else pr_sync.ignore
                    action(dict(body, message_id=8))
                    action(dict(body, chat_id=2))
                    mark.assert_not_called()
                    action(body)
                    if shown == self.TEXT:
                        mark.assert_called_once()
                        mark.reset_mock()
                    else:
                        mark.assert_not_called()
                        sync.assert_not_called()
            sync.assert_called_once()

    def test_sync_queues_wakes_and_removes_the_buttons(self):
        edit = self.tap("chat:sync:abcd1234:76")
        self.assertEqual([(q["command"], q["token"]) for q in self.queued], [("sync_pr", "abcd1234:76")])
        self.assertEqual(len(self.started), 1)  # a sync job needs the host
        self.assertIn("🛠 Queuing a sync job for #76…", edit["text"])
        self.assertNotIn("reply_markup", edit)
        wake, sync = self.records
        self.assertEqual(wake[:3], ("power", "wake", "started"))
        self.assertEqual(wake[4], "system")
        self.assertEqual(sync, ("job", "sync", "started", "abcd1234", "owner", "sync #76",
                                {"card": "abcd1234", "pr": "76"}))

    def test_ignore_tells_the_host_without_waking_it(self):
        edit = self.tap("chat:syncignore:abcd1234")
        self.assertEqual([(q["command"], q["token"]) for q in self.queued], [("sync_ignore", "abcd1234")])
        self.assertEqual(self.started, [])
        self.assertIn("🗑 Ignore requested. No sync job queued.", edit["text"])
        self.assertNotIn("reply_markup", edit)
        self.assertEqual(self.records, [("job", "ignore", "discarded", "abcd1234", "owner", "PR conflicts card")])

    def test_ignore_keeps_the_card_until_the_host_has_it(self):
        h = self.h

        def refuse(QueueUrl, MessageBody):
            raise OSError("queue down")

        for case in ("missing queue", "rejected send"):
            with self.subTest(case=case):
                self.records.clear()
                self.api.clear()
                if case == "missing queue":
                    h.CHAT_QUEUE_URL = ""
                else:
                    h.CHAT_QUEUE_URL, h.sqs = "https://sqs/q", types.SimpleNamespace(send_message=refuse)
                answer = self.tap("chat:syncignore:abcd1234")
                self.assertEqual(answer, "ok")  # no edit: the text and buttons stay for another tap
                self.assertEqual(self.queued, [])
                (method, params), = self.api
                self.assertEqual(method, "answerCallbackQuery")
                self.assertIn("⚠️ Telegram chat isn't set up" if case == "missing queue" else "❌ Not sent to the host",
                              params["text"])
                (event,) = self.records
                self.assertEqual(event[:4], ("job", "ignore", "failed", "abcd1234"))
                self.assertEqual(event[6]["reason"], "chat not set up" if case == "missing queue" else "OSError")
        h.CHAT_QUEUE_URL = "https://sqs/q"
        h.sqs = types.SimpleNamespace(send_message=lambda QueueUrl, MessageBody: self.queued.append(
            json.loads(MessageBody)))
        self.records.clear()
        edit = self.tap("chat:syncignore:abcd1234")  # the same card's retry
        self.assertEqual([(q["command"], q["token"]) for q in self.queued], [("sync_ignore", "abcd1234")])
        self.assertIn("🗑 Ignore requested. No sync job queued.", edit["text"])
        self.assertNotIn("reply_markup", edit)
        self.assertEqual(self.records, [("job", "ignore", "discarded", "abcd1234", "owner", "PR conflicts card")])

    def test_sync_all_on_an_old_card_is_refused(self):
        edit = self.tap("chat:sync:abcd1234:all", text="⚠️ PRs conflict with main\n\n#76 · A\n\n#77 · B")
        self.assertEqual(self.queued, [])
        self.assertIn("🗑 Card out of date.", edit["text"])
        self.assertEqual([r[:3] for r in self.records], [("job", "sync", "refused")])

    def test_old_multi_pr_cards_still_parse(self):
        self.tap("chat:sync:abcd1234:76", text="⚠️ PRs conflict with main\n\n#76 · A\n  Conflicts: 1 file: a")
        self.assertEqual([q["token"] for q in self.queued], ["abcd1234:76"])  # the host decides it's out of date

    def test_the_real_card_and_its_labels_only(self):
        """Sync #N counts only under a conflicts card that lists #N, with that label; the agent's look-alike
        (its own text, or a relabelled button) queues and records nothing."""
        self.assertTrue(self.TEXT.startswith("⚠️ PR conflicts with main\n"), self.TEXT)
        self.keyboard[0][0]["text"] = "Sync #77"  # the #76 button relabelled
        self.tap("chat:sync:abcd1234:76")
        self.keyboard[0][0]["text"] = "Sync #76"
        self.tap("chat:sync:abcd1234:76", text="⚠️ PR conflicts with main\n\n#77 · Docs")  # #76 isn't listed
        self.tap("chat:syncignore:abcd1234", text="✅ All done, thanks!")
        self.keyboard[0][1]["text"] = "Sync #76"
        self.tap("chat:syncignore:abcd1234")
        self.assertEqual(self.queued, [])
        self.assertEqual({(r[2], r[5]) for r in self.records}, {("refused", "not the PR conflicts card")})
        self.assertTrue(all(p["text"] == self.bt.NOT_OWN_CARD for m, p in self.api if m == "answerCallbackQuery"))
        self.keyboard[0][1]["text"] = "Ignore"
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
