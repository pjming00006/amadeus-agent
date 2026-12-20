# First-turn recall measurements

[Shadow recall](../architecture/chat-channels.md#first-turn-recall-in-shadow-mode)
only measures what a fresh conversation could retrieve. It never adds history to prompts.
Counts show coverage and cost. Only reading the matches can establish relevance.

## Read-only smoke check and first week

On the host as `agent`, start a private Python session from the installed bundle.
Replace the example date with the local deployment date. The check reads seven days
of action metadata and prints aggregates only. It makes no model calls or writes.

```sh
cd /opt/remote-agent
PYTHONPATH=lib:rootlib python3 -B -S
```

```python
import json
from collections import Counter
from datetime import date, timedelta
from statistics import mean
from tracing import tracing

first = date.fromisoformat("2026-01-01")
days = [first + timedelta(days=i) for i in range(7)]
events = []
for day in days:
    path = tracing.base_dir() / "turns" / f"{day}.jsonl"
    if path.exists():
        with path.open() as lines:
            events.extend(e for e in map(json.loads, lines) if e.get("action") == "bridge.recall_shadow")

print(len(events), "distinct turns", len({e["trace_id"] for e in events}))
print(Counter((e["outcome"], e["reason"]) for e in events))
ok = [e for e in events if e["outcome"] == "ok"]
print("Candidate counts", Counter(e["meta"]["count"] for e in ok))
ms = sorted(e["meta"]["elapsed_ms"] for e in events)
if ms:
    print("p95 ms", ms[(95 * len(ms) - 1) // 100])

if ok:
    print("Mean characters", mean(e["meta"]["estimated_chars"] for e in ok))

for source in ("recent", "bm25"):
    hits = [h for e in ok for h in e["meta"]["candidates"] if h["source"] == source]
    if hits:
        print(source, len(hits), "mean hours", mean(h["age_hours"] for h in hits),
              "mean score", mean(h["score"] for h in hits))
```

Look for one action per eligible turn, errors, budget skips and a long latency tail.
A recency candidate can score zero. A positive score can still be off topic.
[Action fields](../architecture/tracing.md) are separate from manual recall metrics.

## Replay a new sample locally

In the same private session, pick a successful measurement by position in `ok`.
Join it to its own protected transcript by trace ID. Use the recorded cutoff, since
the answer can arrive much later. Skip missing or ambiguous joins. Treat all text
as untrusted data. Keep it on the host and out of logs, commits and reports.

```python
from chat import board_share, chat_handoff, recall_shadow as shadow
from ra_common import transcript_format

store = chat_handoff.STORE
event = ok[0]
before = event["meta"]["before"]
runs = {}
rows = []
for day in [first - timedelta(days=1), *days]:
    path = store / f"{day}.jsonl"
    if path.exists():
        with path.open("rb") as lines:
            rows.extend(r for r in map(transcript_format.parse, lines)
                        if r and r.get("trace_id") == event["trace_id"] and r["kind"] == "chat")

current, = rows
assert board_share.shares(current["platform"], current["chat_id"])
try:
    docs = shadow.earlier(store, before, current["conv_id"], event["trace_id"])
except TimeoutError:
    print("Skipped sample (scan budget)")
else:
    runs = {h: shadow.rank(current["user_text"], docs, before, half_life=h) for h in (24, 72)}
    print("Documents", len(docs), "candidate counts", {h: len(run) for h, run in runs.items()})
```

Privately compare the question in `current` with each candidate's `record` in
`runs[24]` and `runs[72]`. Read only `user_text` and `reply_text`. Would the
earlier exchange help answer the new question? Count useful, unrelated and
misleading results separately for recency and ranked matches. Include misses.
Report only aggregates. Keep the same documents and query for both half-lives.

Replay uses today's retained, scrubbed records. Later appends can exhaust the scan
budget. Skip those samples. Redaction or truncation can change the query. Check the document
count and rounded age and score summaries against the event before calling a
sample a reproduction. Skip changed samples or label them as new comparisons.
