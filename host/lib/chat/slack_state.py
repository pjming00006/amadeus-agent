"""Durable inbox, thread context and reply progress for one Slack process."""

import sqlite3
import time

from chat.text_turn import Destination

RETENTION = 7 * 86400
MAX_EVENTS = 5000
MAX_PENDING = 64


class TurnStore:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA synchronous = FULL;
            PRAGMA secure_delete = ON;
            CREATE TABLE IF NOT EXISTS mentions (
                seq INTEGER PRIMARY KEY,
                install TEXT NOT NULL,
                platform TEXT NOT NULL,
                workspace TEXT NOT NULL,
                channel TEXT NOT NULL,
                thread TEXT NOT NULL,
                message TEXT NOT NULL,
                actor TEXT NOT NULL,
                event TEXT NOT NULL,
                trace TEXT NOT NULL,
                accepted_at REAL NOT NULL,
                prompt TEXT NOT NULL,
                phase TEXT NOT NULL DEFAULT 'queued',
                reply TEXT NOT NULL DEFAULT '',
                notice INTEGER NOT NULL DEFAULT 0,
                sent_chars INTEGER NOT NULL DEFAULT 0,
                retries INTEGER NOT NULL DEFAULT 0,
                retry_at REAL NOT NULL DEFAULT 0,
                UNIQUE (install, platform, workspace, event)
            );
            CREATE INDEX IF NOT EXISTS thread_mentions
                ON mentions (install, platform, workspace, channel, thread, actor, seq);
        """)

    def close(self):
        self.db.close()

    @staticmethod
    def scope(destination):
        return (destination.install_id, destination.platform, destination.workspace_id,
                destination.chat_id, destination.thread_id)

    @staticmethod
    def destination(row):
        return Destination(row["install"], row["platform"], row["channel"], row["workspace"], row["thread"])

    def seen(self, turn):
        return self.db.execute(
            "SELECT 1 FROM mentions WHERE install=? AND platform=? AND workspace=? AND event=?",
            (*self.scope(turn.destination)[:3], turn.event_id),
        ).fetchone() is not None

    def prune(self):
        with self.db:
            self.db.execute("DELETE FROM mentions WHERE phase='done' AND accepted_at < ?",
                            (time.time() - RETENTION,))

    def accept(self, turn):
        with self.db:
            count, pending = self.db.execute(
                "SELECT count(*), count(CASE WHEN phase!='done' THEN 1 END) FROM mentions"
            ).fetchone()
            if count >= MAX_EVENTS or pending >= MAX_PENDING:
                return False
            self.db.execute("""
                INSERT INTO mentions (install, platform, workspace, channel, thread, message, actor,
                                      event, trace, accepted_at, prompt)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (*self.scope(turn.destination), turn.message.message_id, turn.actor.user_id,
                  turn.event_id, turn.trace_id, time.time(), turn.text))
            return True

    def interrupted(self):
        return self.db.execute("SELECT * FROM mentions WHERE phase IN ('running', 'sending')").fetchall()

    def pending(self, eligible=None):
        rows = self.db.execute("SELECT * FROM mentions WHERE phase IN ('queued', 'ready') ORDER BY seq")
        return next((row for row in rows if eligible is None or eligible(row)), None)

    def context(self, row):
        past = self.db.execute("""
            SELECT prompt, substr(reply, 1, sent_chars) AS delivered, notice FROM mentions
            WHERE install=? AND platform=? AND workspace=? AND channel=? AND thread=? AND actor=?
                  AND seq<? AND phase='done' AND prompt!='' AND accepted_at>=?
            ORDER BY seq DESC LIMIT 20
        """, (*self.scope(self.destination(row)), row["actor"], row["seq"], time.time() - RETENTION))
        messages = [{"role": "user", "content": row["prompt"]}]
        budget = 48000 - len(row["prompt"])
        for earlier in past:
            reply = "" if earlier["notice"] else earlier["delivered"]
            if len(earlier["prompt"]) + len(reply) > budget:
                break
            budget -= len(earlier["prompt"]) + len(reply)
            if reply:
                messages.append({"role": "assistant", "content": reply})
            messages.append({"role": "user", "content": earlier["prompt"]})
        return list(reversed(messages))

    def running(self, row):
        self._write("UPDATE mentions SET phase='running' WHERE seq=?", row["seq"])

    def requeue(self, row):
        self._write("UPDATE mentions SET phase='queued' WHERE seq=?", row["seq"])

    def ready(self, row, reply, *, notice=False):
        self._write("UPDATE mentions SET phase='ready', reply=?, notice=? WHERE seq=?",
                    reply, notice, row["seq"])

    def sending(self, row):
        self._write("UPDATE mentions SET phase='sending' WHERE seq=?", row["seq"])

    def sent(self, row, length):
        offset = row["sent_chars"] + length
        phase = "done" if offset == len(row["reply"]) else "ready"
        self._write("UPDATE mentions SET phase=?, sent_chars=?, retries=0, retry_at=0 WHERE seq=?",
                    phase, offset, row["seq"])

    def retry(self, row, delay):
        self._write("UPDATE mentions SET phase='ready', retries=retries+1, retry_at=? WHERE seq=?",
                    time.time() + delay, row["seq"])

    def finish(self, row, *, discard_prompt=False):
        self._write("""
            UPDATE mentions SET phase='done', prompt=?, reply=substr(reply, 1, sent_chars) WHERE seq=?
        """, "" if discard_prompt else row["prompt"], row["seq"])

    def _write(self, sql, *params):
        with self.db:
            self.db.execute(sql, params)
