"""/jobs as cards (host/lib/devjobs/dev_job_cards.py, dev_jobs.jobs_summary) and the list helpers in
notice_format.py and telegram_format.py: local time first, compact durations, full titles, queue order, long lists
split between cards."""

import pathlib
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import support  # noqa: F401  (host/lib on sys.path)

from devjobs import dev_job_cards as cards
from devjobs import dev_jobs
from chat import notice_format as nf
from chat import telegram_format as tf

NOW = datetime(2026, 12, 2, 3, 41, tzinfo=timezone.utc)  # 12/01 19:41 in Los Angeles
LA = "America/Los_Angeles"
LONG_TITLE = "browser MCP: stop the filtering proxy's connection cap from breaking pages on sites that open many"


def job(jid, status, created, title="t", **kw):
    return {"id": jid, "status": status, "created": created, "title": title, "agent": "claude",
            "account": "main", "repo": "remote-agent", "task": "task text", **kw}


class HelpersTest(unittest.TestCase):
    def test_compact_duration(self):
        for secs, want in ((45, "45s"), (26 * 60 + 5, "26m"), (72 * 60, "1h12m"), (3600, "1h"),
                           (51 * 3600, "2d3h"), (48 * 3600, "2d")):
            self.assertEqual(nf.compact_duration(secs), want)
        self.assertIsNone(nf.compact_duration(None))
        self.assertIsNone(nf.compact_duration(-1))

    def test_shorten_keeps_titles_whole_up_to_200(self):
        self.assertEqual(nf.shorten(LONG_TITLE), LONG_TITLE)
        long = "word " * 60
        cut = nf.shorten(long)
        self.assertTrue(cut.endswith("word…"), cut)
        self.assertLessEqual(len(cut), 200)
        self.assertEqual(nf.shorten("a\n  b"), "a b")

    def test_split_messages_between_cards(self):
        text = "🛠 Dev jobs\n\n" + "\n\n".join(f"✅ card {i}\n  " + "x" * 300 for i in range(30))
        parts = tf.split_messages(text, 4000)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(tf.size(p) <= 4000 for p in parts))
        self.assertTrue(all(p.startswith(("🛠", "✅")) for p in parts), "never split inside a card")
        self.assertEqual("\n\n".join(parts), text)
        self.assertEqual(tf.split_messages("short"), ["short"])
        self.assertTrue(all(len(p) <= 100 for p in tf.split_messages("y" * 250, 100)))


class JobCardsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        p = mock.patch.object(dev_jobs, "JOBS_DIR", self.tmp)
        p.start()
        self.addCleanup(p.stop)
        d = mock.patch("host_config.default_agent", return_value="claude")
        d.start()
        self.addCleanup(d.stop)

    def save(self, *jobs):
        for j in jobs:
            dev_jobs.save_job(j)

    def test_states_and_durations(self):
        def state(j, pos=None):
            return cards.job_state(j, NOW, pos)
        self.assertEqual(state(job("a", "running", "", started="2026-12-02T03:15:00Z")), "running 26m")
        self.assertEqual(state(job("a", "running", "", started="2026-12-02T03:15:00Z", round=2)),
                         "running 26m · review 2/3")
        self.assertEqual(state(job("a", "queued", ""), 1), "queued (#1 in line)")
        self.assertEqual(state(job("a", "queued", "2026-12-02T02:19:00Z"), 1), "queued (#1 in line) · waiting 1h22m")
        self.assertEqual(state(job("a", "done", "", started="2026-12-02T02:00:00Z", finished="2026-12-02T02:47:10Z",
                                   verdict="approve")), "ran 47m · review approved")
        self.assertEqual(state(job("a", "failed", "", started="2026-12-01T06:10:00Z", finished="2026-12-01T07:22:00Z")),
                         "failed · ran 1h12m")
        self.assertEqual(state(job("a", "cancelled", "", finished="2026-12-01T07:22:00Z")), "cancelled (never started)")
        # Missing or broken timestamps: left out, never a crash.
        self.assertEqual(state(job("a", "running", "", started="garbage")), "running")
        self.assertEqual(state(job("a", "done", "")), "done")

    def test_summary_order_and_card_shape(self):
        self.save(
            job("nl7fag", "done", "2026-12-02T02:02:00Z", "Dev jobs: keep PRs mergeable (sync turn in jobs, manual Sync button)",
                started="2026-12-02T02:03:00Z", finished="2026-12-02T02:50:00Z", verdict="approve", pr_number=77,
                pr_url="https://github.com/o/r/pull/77"),
            job("abc123", "failed", "2026-12-01T06:10:00Z", started="2026-12-01T06:10:00Z",
                finished="2026-12-01T07:22:00Z"),
            job("quuh5x", "cancelled", "2026-12-01T05:00:00Z", finished="2026-12-01T05:01:00Z"),
            job("nwo3zc", "queued", "2026-12-02T03:30:00Z", "chat bridge: /new and /here as a reply carry the quote"),
            job("zz9q00", "queued", "2026-12-02T03:41:00Z"),
            job("qaaqba", "running", "2026-12-02T03:10:00Z", LONG_TITLE, started="2026-12-02T03:15:00Z"),
        )
        text = dev_jobs.jobs_summary(LA, NOW)
        blocks = text.split("\n\n")
        self.assertEqual(blocks[0], "🛠 Dev jobs")
        self.assertEqual(blocks[1], f"▶️ 19:10 → started 19:15 · qaaqba · running 26m · claude-main\n  {LONG_TITLE}\n"
                                    "  Lease: whole repo")
        self.assertEqual(blocks[2].split("\n")[0], "⏳ 19:30 · nwo3zc · queued (#1 in line) · waiting 11m · claude-main")
        self.assertEqual(blocks[3].split("\n")[0], "⏳ 19:41 · zz9q00 · queued (#2 in line) · waiting 0s · claude-main")
        self.assertEqual(blocks[4], "✅ 18:02 → 18:50 · nl7fag · ran 47m · review approved · claude-main\n"
                                    "  Dev jobs: keep PRs mergeable (sync turn in jobs, manual Sync button)\n"
                                    "  Lease: held by PR #77\n"
                                    "  PR #77 · https://github.com/o/r/pull/77")
        self.assertEqual(blocks[5].split("\n")[0], "❌ 11/30 22:10 → 11/30 23:22 · abc123 · failed · ran 1h12m · claude-main")
        self.assertEqual(blocks[6].split("\n")[0], "🚫 11/30 21:00 → 11/30 21:01 · quuh5x · cancelled (never started) · claude-main")
        self.assertNotIn("UTC", text)

    def test_other_agent_and_findings(self):
        j = job("abcdef", "done", "2026-12-02T02:02:00Z", agent="codex", account="alt", verdict="changes")
        self.assertEqual(cards.job_card(j, NOW, LA).split("\n")[0],
                         "⚠️ 18:02 · abcdef · done · findings left · codex-alt")

    def test_times_same_day_and_cross_day(self):
        j = job("a", "done", "2026-12-01T22:44:00Z", started="2026-12-02T00:20:00Z", finished="2026-12-02T00:58:00Z")
        self.assertEqual(cards.job_card(j, NOW, LA).split("\n")[0], "✅ 14:44 → 16:58 · a · ran 38m · claude-main")
        # Queued yesterday, ended today: only the queued side carries a date.
        j = job("b", "failed", "2026-12-01T07:50:00Z", started="2026-12-01T08:00:00Z", finished="2026-12-01T08:20:00Z")
        self.assertEqual(cards.job_card(j, NOW, LA).split("\n")[0], "❌ 11/30 23:50 → 00:20 · b · failed · ran 20m · claude-main")
        j = job("c", "running", "2026-12-01T07:50:00Z", started="2026-12-01T08:20:00Z", round=1)
        self.assertEqual(cards.job_card(j, NOW, LA).split("\n")[0],
                         "▶️ 11/30 23:50 → started 00:20 · c · running 19h21m · review 1/3 · claude-main")
        # Both days in the past: both dated.
        j = job("d", "done", "2026-11-28T07:50:00Z", started="2026-11-28T08:00:00Z", finished="2026-11-28T08:30:00Z")
        self.assertEqual(cards.job_card(j, NOW, LA).split("\n")[0], "✅ 11/27 23:50 → 11/28 00:30 · d · ran 30m · claude-main")

    def test_missing_start_or_end_shows_queued_time(self):
        line = cards.job_card(job("a", "running", "2026-12-02T03:00:00Z"), NOW, LA).split("\n")[0]
        self.assertEqual(line, "▶️ 19:00 · a · running · claude-main")
        line = cards.job_card(job("b", "done", "2026-12-02T03:00:00Z", verdict="approve"), NOW, LA).split("\n")[0]
        self.assertEqual(line, "✅ 19:00 · b · done · review approved · claude-main")
        line = cards.job_card(job("c", "failed", "2026-12-02T03:00:00Z", started="bad", finished="also bad"),
                              NOW, LA).split("\n")[0]
        self.assertEqual(line, "❌ 19:00 · c · failed (never started) · claude-main")
        line = cards.job_card(job("d", "done", "", started="2026-12-02T03:00:00Z", finished="2026-12-02T03:30:00Z"),
                              NOW, LA).split("\n")[0]
        self.assertEqual(line, "✅ 19:30 · d · ran 30m · claude-main")

    def test_finished_sorted_by_finish_time(self):
        # A batch queued together: the one that finished last comes first, whatever its creation time.
        self.save(job("first1", "done", "2026-12-01T22:44:00Z", started="2026-12-01T22:45:00Z",
                      finished="2026-12-01T23:30:00Z"),
                  job("second", "done", "2026-12-01T22:44:01Z", started="2026-12-01T23:30:00Z",
                      finished="2026-12-02T01:00:00Z"),
                  job("third1", "failed", "2026-12-01T22:43:00Z", started="2026-12-02T01:00:00Z",
                      finished="2026-12-02T02:00:00Z"),
                  job("queue1", "queued", "2026-12-02T03:00:00Z"),
                  job("runs01", "running", "2026-12-02T03:10:00Z", started="2026-12-02T03:20:00Z"))
        ids = [b.split(" · ")[1] for b in dev_jobs.jobs_summary(LA, NOW).split("\n\n")[1:]]
        self.assertEqual(ids, ["runs01", "queue1", "third1", "second", "first1"])

    def test_missing_created_and_title(self):
        j = {"id": "abcdef", "status": "queued", "task": "Do the thing\nwith details"}
        self.assertEqual(cards.job_card(j, NOW, LA), "⏳ abcdef · queued · claude-main\n  Do the thing")

    def test_verbose_shows_local_created(self):
        text = dev_jobs.describe(job("abcdef", "done", "2026-12-02T02:02:00Z", error="boom"), verbose=True, tz_name=LA)
        self.assertIn("Created: Tue Dec 1 18:02 PST", text)
        self.assertIn("Selected profile: claude-main", text)
        self.assertIn("Error: boom", text)

    def test_verbose_job_keeps_warning_before_log_tail(self):
        log = self.tmp / "job.log"
        log.write_text("old line\n" + "line <&> 😀\n" * 15)
        j = job("abcdef", "failed", "2026-12-02T02:02:00Z", error="check failed", branch="agent/example")
        text = cards.describe(j, verbose=True, now=NOW, tz_name=LA, log_path=log)
        self.assertIn("Error: check failed", text.removesuffix(text.detail))
        self.assertIn("Branch: agent/example", text.detail)
        self.assertIn("Log (last 15 lines)", text.detail)
        self.assertEqual(text.detail.count("line <&> 😀"), 15)
        self.assertNotIn("old line", text)

    def test_new_jobs_keep_long_titles(self):
        j = dev_jobs.new_job("r", "task", LONG_TITLE, "claude", "main")
        self.assertEqual(j["title"], LONG_TITLE)

    def test_telegram_jobs_command_uses_the_zone(self):
        self.save(job("abcdef", "queued", "2026-12-02T03:41:00Z"))
        self.assertIn("⏳ 12/01 19:41 ·", dev_jobs.telegram_command("/jobs", LA))  # real now: another day
        self.assertIn("⏳ 12/02 03:41 ·", dev_jobs.telegram_command("/jobs", "UTC"))


if __name__ == "__main__":
    unittest.main()
