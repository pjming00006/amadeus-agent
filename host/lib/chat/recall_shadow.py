"""Measure fresh-chat recall locally. Only aggregate metadata leaves this module."""

from collections import Counter
from datetime import datetime, timedelta, timezone
import math
import re
import stat
import time
from typing import NamedTuple

from chat import board_share, chat_handoff, conversations
from ra_common import transcript_format
from tracing import tracing

DAYS = 7
MAX_BYTES = 1024 * 1024
MAX_LINES = 512
# Allow bounded look-through for appends at or after the cutoff, including the current answer.
MAX_SCAN_BYTES = 2 * MAX_BYTES
MAX_SCAN_LINES = 2 * MAX_LINES
MAX_DOCS = 128
MAX_CHARS = 4096
BUDGET = 0.080
RUNS = re.compile(r"[A-Za-z0-9]+|[\u3400-\u4dbf\u4e00-\u9fff]+")


def first_turn(chat, msg, session, sent):
    """Snapshot the exclusive cutoff before enrichment. Queue timestamps are milliseconds."""
    if (session or conversations.nonempty(chat) or not chat.get("conv_id")
            or any(chat.get(k) for k in ("handoff", "stalled", "last_reply", "title", "carry"))
            or msg.get("command") == "stay" or msg.get("rerun")):
        return None
    now = int(time.time())
    date = msg.get("date")
    queued = sent // 1000 if type(sent) is int and sent > 0 else now
    return min(now, queued, date if type(date) is int and date > 0 else now)


def check(deadline):
    if time.monotonic() >= deadline:
        raise TimeoutError


def lines(store, before, deadline):
    """Newest day tails first. Read only whole lines, including at the byte cap and during appends."""
    if not store.is_dir():
        raise FileNotFoundError
    day = datetime.fromtimestamp(before, timezone.utc).date()
    remaining = MAX_SCAN_BYTES
    count = 0
    for offset in range(-1, DAYS + 2):  # filenames use the owner's local date
        check(deadline)
        path = store / f"{day - timedelta(days=offset)}.jsonl"
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                raise OSError
            with path.open("rb") as f:
                size = f.seek(0, 2)
                start = max(0, size - remaining)
                f.seek(start)
                data = f.read(size - start)
        except FileNotFoundError:
            continue
        remaining -= len(data)
        end = data.rfind(b"\n")
        while end >= 0:
            check(deadline)
            prev = data.rfind(b"\n", 0, end)
            if prev < 0 and start:
                break
            count += 1
            if count > MAX_SCAN_LINES:
                raise TimeoutError
            if end - prev <= transcript_format.RECORD_BYTES:
                yield data[prev + 1:end]
            end = prev
        if start:  # We ran out of scan bytes before the caller filled its history window.
            raise TimeoutError


def history(store, before, trace_id, deadline):
    """Charge the sample limits only for complete records in the historical window."""
    since = before - DAYS * 86400
    remaining, count = MAX_BYTES, 0
    for line in lines(store, before, deadline):
        r = transcript_format.parse(line)
        if not r or not since <= r["at"].timestamp() < before or r.get("trace_id") == trace_id:
            continue
        remaining -= len(line) + 1
        if remaining < 0:
            return
        yield r
        count += 1
        if not remaining or count >= MAX_LINES:
            return


def earlier(store, before, conv_id, trace_id, *, deadline=math.inf):
    """Eligible records for replay and live measurement, newest first. Never trust a missing platform."""
    records = []
    for r in history(store, before, trace_id, deadline):
        if r.get("v") != 1 or r["kind"] != "chat" or r.get("outcome") != "ok":
            continue
        if (not tracing.valid_trace_id(r.get("trace_id"))
                or not all(isinstance(r.get(k), str) and r[k].strip() for k in
                           ("platform", "chat_id", "conv_id", "user_text", "reply_text"))
                or r["conv_id"] == conv_id or not board_share.shares(r["platform"], r["chat_id"])):
            continue
        records.append(r)
    records.sort(key=lambda r: (r["at"], r["trace_id"]), reverse=True)
    unique = {}
    for r in records:
        unique.setdefault(r["trace_id"], r)
    return list(unique.values())[:MAX_DOCS]


def terms(text):
    for run in RUNS.findall(text):
        if run.isascii():
            yield run.lower()
        else:
            for i in range(len(run) - 1):
                yield run[i:i + 2]


class Candidate(NamedTuple):
    record: dict
    source: str
    hours: float
    score: float


def rank(query, records, before, *, half_life=24, deadline=math.inf):
    """Rank earlier()'s ordered sample. Equal scores keep its time and trace order."""
    if not records:
        return []
    wanted = set(terms(query))
    docs = []
    df = Counter()
    for r in records:
        check(deadline)
        counts = Counter(terms(r["user_text"][:MAX_CHARS] + "\n" + r["reply_text"][:MAX_CHARS]))
        matches = {t: counts[t] for t in counts if t in wanted}
        df.update(matches.keys())
        docs.append((counts.total(), matches))
    avg = sum(length for length, _ in docs) / len(docs) or 1
    scores = []
    for r, (length, matches) in zip(records, docs):
        check(deadline)
        norm = 1.2 * (0.25 + 0.75 * length / avg)
        bm25 = sum(math.log1p((len(docs) - df[t] + 0.5) / (df[t] + 0.5)) * tf * 2.2 / (tf + norm)
                   for t, tf in matches.items())
        hours = (before - r["at"].timestamp()) / 3600
        score = bm25 * 2 ** (-hours / half_life)
        if not scores or score > 0:
            scores.append(Candidate(r, "bm25" if scores else "recent", hours, score))
    return scores[:1] + sorted(scores[1:], key=lambda c: -c.score)[:2]


def measure(query, platform, key, conv_id, trace_id, before):
    """After delivery, outside the state lock. Fail closed on sharing and never log input or exceptions."""
    started = time.monotonic()
    deadline = started + BUDGET
    meta = dict(before=before, count=0, candidates=[], estimated_chars=0)
    try:
        if not board_share.shares(platform, key):
            return
        if not isinstance(query, str) or len(query) > MAX_CHARS or not query.strip():
            outcome, reason = "refused", "invalid_query"
        else:
            docs = earlier(chat_handoff.STORE, before, conv_id, trace_id, deadline=deadline)
            hits = rank(query, docs, before, deadline=deadline)
            check(deadline)
            outcome = "ok"
            reason = "matched" if hits else "empty"
            if len(hits) == 1:
                reason = "recent_only" if hits[0].score > 0 else "no_match"
            meta.update(documents=len(docs), count=len(hits),
                        candidates=[dict(source=c.source, age_hours=round(c.hours, 3), score=round(c.score, 6))
                                    for c in hits],
                        estimated_chars=sum(len(c.record[k]) for c in hits for k in transcript_format.TEXT_FIELDS))
    except TimeoutError:
        outcome, reason = "error", "budget"
    except OSError:
        outcome, reason = "error", "store_unreadable"
    except Exception:  # noqa: BLE001
        outcome, reason = "error", "failed"
    try:
        tracing.write_action("bridge", "bridge.recall_shadow", outcome, reason, trace_id,
                             elapsed_ms=round((time.monotonic() - started) * 1000, 2), **meta)
    except Exception:  # noqa: BLE001
        pass
