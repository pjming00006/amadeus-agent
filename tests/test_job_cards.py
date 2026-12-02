"""/jobs as cards (host/lib/dev_job_cards.py, dev_jobs.jobs_summary) and the list helpers in telegram_format.py:
local time first, compact durations, full titles, queue order, long lists split between cards."""

import pathlib
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import support  # noqa: F401  (host/lib on sys.path)

import dev_job_cards as cards
import dev_jobs
import telegram_format as tf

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
            self.assertEqual(tf.compact_duration(secs), want)
        self.assertIsNone(tf.compact_duration(None))
        self.assertIsNone(tf.compact_duration(-1))

    def test_shorten_keeps_titles_whole_up_to_200(self):
        self.assertEqual(tf.shorten(LONG_TITLE), LONG_TITLE)
        long = "word " * 60
        cut = tf.shorten(long)
        self.assertTrue(cut.endswith("word…"), cut)
        self.assertLessEqual(len(cut), 200)
        self.assertEqual(tf.shorten("a\n  b"), "a b")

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
                         "running 26m · review round 2/3")
        self.assertEqual(state(job("a", "queued", ""), 1), "queued (#1 in line)")
        self.assertEqual(state(job("a", "done", "", started="2026-12-02T02:00:00Z", finished="2026-12-02T02:47:10Z",
                                   verdict="approve")), "done in 47m · review approved")
        self.assertEqual(state(job("a", "failed", "", started="2026-12-01T06:10:00Z", finished="2026-12-01T07:22:00Z")),
                         "failed after 1h12m")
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
            job("nwo3zc", "queued", "2026-12-02T03:41:00Z", "chat bridge: /new and /here as a reply carry the quote"),
            job("zz9q00", "queued", "2026-12-02T03:42:00Z"),
            job("qaaqba", "running", "2026-12-02T03:15:00Z", LONG_TITLE, started="2026-12-02T03:15:00Z"),
        )
        text = dev_jobs.jobs_summary(LA, NOW)
        blocks = text.split("\n\n")
        self.assertEqual(blocks[0], "🛠 Dev jobs")
        self.assertEqual(blocks[1], f"▶️ 12/01 19:15 · qaaqba · running 26m\n  {LONG_TITLE}")
        self.assertEqual(blocks[2].split("\n")[0], "⏳ 12/01 19:41 · nwo3zc · queued (#1 in line)")
        self.assertEqual(blocks[3].split("\n")[0], "⏳ 12/01 19:42 · zz9q00 · queued (#2 in line)")
        self.assertEqual(blocks[4], "✅ 12/01 18:02 · nl7fag · done in 47m · review approved\n"
                                    "  Dev jobs: keep PRs mergeable (sync turn in jobs, manual Sync button)\n"
                                    "  PR #77 · https://github.com/o/r/pull/77")
        self.assertEqual(blocks[5].split("\n")[0], "❌ 11/30 22:10 · abc123 · failed after 1h12m")
        self.assertEqual(blocks[6].split("\n")[0], "🚫 11/30 21:00 · quuh5x · cancelled (never started)")
        self.assertNotIn("UTC", text)

    def test_other_agent_and_findings(self):
        j = job("abcdef", "done", "2026-12-02T02:02:00Z", agent="codex", account="alt", verdict="changes")
        self.assertEqual(cards.job_card(j, NOW, LA).split("\n")[0],
                         "⚠️ 12/01 18:02 · abcdef · done · findings left · codex (alt)")

    def test_missing_created_and_title(self):
        j = {"id": "abcdef", "status": "queued", "task": "Do the thing\nwith details"}
        self.assertEqual(cards.job_card(j, NOW, LA), "⏳ abcdef · queued\n  Do the thing")

    def test_verbose_shows_local_created(self):
        text = dev_jobs.describe(job("abcdef", "done", "2026-12-02T02:02:00Z", error="boom"), verbose=True, tz_name=LA)
        self.assertIn("Created: Tue Dec 1 18:02 PST", text)
        self.assertIn("Agent: claude (main)", text)
        self.assertIn("Error: boom", text)

    def test_new_jobs_keep_long_titles(self):
        j = dev_jobs.new_job("r", "task", LONG_TITLE, "claude", "main")
        self.assertEqual(j["title"], LONG_TITLE)

    def test_telegram_jobs_command_uses_the_zone(self):
        self.save(job("abcdef", "queued", "2026-12-02T03:41:00Z"))
        self.assertIn("12/01 19:41", dev_jobs.telegram_command("/jobs", LA))
        self.assertIn("12/02 03:41", dev_jobs.telegram_command("/jobs", "UTC"))


if __name__ == "__main__":
    unittest.main()
