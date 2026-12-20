"""What happened in the owner's OTHER chats and conversations, as one background line in front of a chat turn.

In an enabled owner chat, a turn gets, after its time, chat and optional context-size headers, at most one line like

    [Feed since 22:40: 23:12 deploy 253e53b ok · 23:10 job m1lke7 done (PR #125) · 23:05 task t9a1 confirmed in group (untrusted title) "Reminders" · +2 more]

newest first, at most MAX_ITEMS items ("+N more" for the rest), times in the owner's zone (chat_reactions.when),
chat names from chat_titles' cache (no getChat in a turn). No line when nothing happened. The digest contains
a source word, an id, an outcome, a PR number and where it happened. Group titles are quoted untrusted text.

What counts (RELEVANT, first match wins): task created / confirmed / moved / cancelled, follow-up set /
cancelled, deploy result / rollback, email sent / discarded, Drive share done, calendar change approved, repo
created, ra-app request approved; plus dev jobs queued / done / failed and Subscription updates.
Requests made in THIS conversation are left out (its decision lines, chat_decisions, already say it), and so is anything chat_decisions put in this
conversation as a line (e.g. a deploy result in the owner's current conversation). Pure reads never count.

Where the items come from, without slowing a turn:
- activity events: chat_decisions already reads both halves of the log (host files every 15 s, the Lambda's
  bucket every 5 min plus the pushes and a turn's catch_up) and hands every new event to note() (its apply()).
  note() keeps a small digest in the decision state file (chat_decisions.DONE, key "elsewhere": [{"at" (event
  time), "noted" (when the bridge saw it), "key", "src", "rid", "word", "chat", "conv", "shown": [conv ids
  that got it as a decision line]}]), at most KEEP_ITEMS, none older than LOOKBACK. A turn only reads that
  file (atomic writes, so no lock and no wait on a running S3 read).
- Subscriptions: the bounded "elsewhere" list in pr_subscriptions.STATE, written under its own lock.
- dev jobs: the job records (dev_jobs.JOBS_DIR, local files; only those changed since the window opened are
  parsed). Origin conversation: job["origin"]["conv_id"], chat: job["chat_id"].
Origin of an activity event: the agent's own request carries it (ra_common.activity.origin(),
the Lambda's tasks.request_origin: "conv", "chat"); the owner's tap carries only the request id, so it takes
its request's origin (chat_decisions' "reqs"). The owner's own commands (/at, /every, /deploy) and deploy
results have none and are shown in conversations where chat_decisions didn't put their line.

Watermark: per conversation in the chat state ("elsewhere": {conv_id: epoch of its last turn's start}); an
item counts when the bridge noted it after that (a late bucket read still shows up once). A conversation
without one (fresh, or older than this feature) looks back FIRST_LOOKBACK; none looks back more than LOOKBACK.

Never fails a turn: any problem is logged and traced (action "elsewhere.digest", outcome "error", the
exception's class name) and the turn goes on without the line. Enabled turns trace sizes and counts.
Disabled turns trace setting_off.
"""

import calendar
import json
import pathlib
import secrets
import time

import host_config  # same directory
from chat import board_share, chat_titles
from tracing import tracing

MAX_ITEMS = 5
FIRST_LOOKBACK = 2 * 3600
LOOKBACK = 24 * 3600
KEEP_ITEMS = 300
JOBS_DIR = pathlib.Path.home() / ".local/state/remote-agent/jobs"  # = dev_jobs.JOBS_DIR (that import is heavy)
JOB_WORDS = {"queued": "queued", "done": "done", "failed": "failed"}
# (source, action or None for any, outcome, word): which activity events count, first match wins.
RELEVANT = (
    ("task", "create", "proposed", "created"),
    ("task", "move", "confirmed", "moved"),
    ("task", None, "confirmed", "confirmed"),
    ("task", None, "cancelled", "cancelled"),
    ("task", None, "done", "created"),          # the owner's /at, /every
    ("followup", "followup", "started", "set"),
    ("followup", "move", "confirmed", "moved"),
    ("followup", None, "cancelled", "cancelled"),
    ("deploy", "result", "done", "ok"),
    ("deploy", "result", "failed", "failed"),
    ("deploy", "rollback", "done", "rolled back"),
    ("deploy", "rollback", "failed", "rollback failed"),
    ("email", None, "sent", "sent"),
    ("email", None, "discarded", "discarded"),
    ("drive", None, "done", "shared"),
    ("calendar", None, "approved", "approved"),
    ("repo", "create", "done", "created"),
    ("app", None, "approved", "approved"),
)
NOUNS = {"email": "email draft", "drive": "Drive share", "calendar": "calendar change", "app": "app request",
         "repo": "repo", "task": "task", "followup": "follow-up", "deploy": "deploy", "job": "job"}
log = host_config.log


def word_of(ev):
    if ev.get("action") == "cancel_intent":
        return None
    for src, action, outcome, word in RELEVANT:
        if ev.get("source") == src and ev.get("outcome") == outcome and action in (None, ev.get("action")):
            return word
    return None


# --- Noting events (the caller holds its decision or Subscription state lock) ---------------------------

def add(state, item, trace_id):
    """Keep and trace one Feed item. A shared key replaces the previous state of the same request."""
    item["id"] = secrets.token_hex(4)
    sub = item.get("sub")
    tool = "pr_sub" if sub else "bridge"
    trace_id = tracing.valid_trace_id(trace_id) or tracing.new_trace_id()
    try:
        items = state.get("elsewhere") or []
        if key := item.get("key"):
            items = [i for i in items if isinstance(i, dict) and i.get("key") != key]
        state["elsewhere"] = prune([*items, item], item["noted"])
    except Exception as exc:  # noqa: BLE001 (a digest problem never costs a delivery)
        tracing.write_action(tool, "elsewhere.add", "error", type(exc).__name__, trace_id, sub=sub, item=item["id"])
        return False
    tracing.write_action(tool, "elsewhere.add", "ok", None, trace_id, sub=sub, item=item["id"])
    return True


def note(st, ev, origin, shown, at, now):
    """Keep one activity event for other conversations' digests when it counts. st: the decision state;
    origin: {"conv", "chat"} or None; shown: conv ids that got it as a decision line; at: its epoch.
    A request's newer state replaces its older item. -> kept? Never raises."""
    try:
        word = word_of(ev)
        if not word:
            return False
        rid = str(ev.get("request_id") or "")
        key = f"{ev['source']}:{rid or ev['action'] + ':' + ev['ts']}"
        origin = origin or {}
        item = {"at": at, "noted": now, "key": key, "src": ev["source"], "rid": rid, "word": word,
                "chat": str(origin.get("chat") or "") or None, "conv": origin.get("conv") or None,
                "shown": sorted({c for c in shown if c})}
        return add(st, item, (ev.get("details") or {}).get("trace_id"))
    except Exception as e:  # noqa: BLE001  (a digest problem never costs a decision line)
        log(f"elsewhere: couldn't note an event: {e!r}")
        return False


def prune(items, now):
    fresh = [i for i in items if isinstance(i, dict) and now - int(i.get("noted") or 0) <= LOOKBACK]
    return sorted(fresh, key=lambda i: i.get("noted") or 0)[-KEEP_ITEMS:]


# --- Reading (a chat turn's worker) ------------------------------------------------------------------

def stored(path):
    """A decision or Subscription digest (read without the lock: the file is replaced atomically)."""
    try:
        data = json.loads(pathlib.Path(path).read_text())
    except (OSError, ValueError):
        return []
    items = data.get("elsewhere") if isinstance(data, dict) else None
    return [i for i in items or [] if isinstance(i, dict)]


def job_epoch(value):
    try:
        return calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return None


def job_item_id(job):
    return f"job:{job['id']}:{job['status']}"


def trace_job_item(job):
    """The job file is the Feed entry. Trace its publication once, at the writer."""
    if job["status"] in JOB_WORDS:
        trace_id = tracing.valid_trace_id(job.get("trace_id")) or tracing.new_trace_id()
        tracing.write_action("dev_job", "elsewhere.add", "ok", None, trace_id, item=job_item_id(job))


def job_items(since, jobs_dir=None):
    """Dev jobs queued or finished after since -> items (one per job: its latest state). Only files changed
    since then are read."""
    out = []
    for p in (jobs_dir or JOBS_DIR).glob("*.json"):
        try:
            if p.stat().st_mtime < since:
                continue
            job = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(job, dict) or not job.get("id"):
            continue
        status = job.get("status")
        when = job_epoch(job.get("finished")) if status in ("done", "failed") else job_epoch(job.get("created"))
        if status not in JOB_WORDS or not when or when <= since:
            continue
        origin = job.get("origin") if isinstance(job.get("origin"), dict) else {}
        pr = job.get("pr_number")
        out.append({"id": job_item_id(job), "at": when, "noted": when, "key": f"job:{job['id']}", "src": "job",
                    "rid": str(job.get("id") or ""), "word": JOB_WORDS[status],
                    "pr": pr if isinstance(pr, int) else None,
                    "chat": str(job.get("chat_id") or "") or None, "conv": origin.get("conv_id"), "shown": []})
    return out


def where(item, chat_key):
    """Describe a digest item's origin for the chat prompt."""
    chat = item.get("chat")
    if not chat:
        return ""
    if chat == str(chat_key):
        return " here (another conversation)"
    return f" in {chat_titles.cached_origin(chat)}"


def text_of(item, chat_key, tz, now):
    from chat import chat_decisions, chat_reactions  # chat_decisions imports this module
    src = item.get("src")
    if src == "subscription":
        from devjobs import pr_sub_context
        return f"{chat_reactions.when(item['at'], tz, now)} {pr_sub_context.summary(item)}{where(item, chat_key)}"
    rid = chat_decisions.plain(item.get("rid"), 64)
    ident = f"deploy {rid[:7]}" if src == "deploy" and rid else f"{NOUNS.get(src, src)} {rid}".strip()
    pr = f" (PR #{item['pr']})" if isinstance(item.get("pr"), int) else ""
    return (f"{chat_reactions.when(item.get('at'), tz, now)} {ident} {chat_decisions.plain(item.get('word'), 20)}"
            f"{pr}{where(item, chat_key)}")


def digest(items, chat_key, conv_id, since, tz, now):
    """The line for conversation conv_id from items noted after since (else ""), and (shown, more, subscriptions) counts."""
    from chat import chat_reactions
    mine = [i for i in items
            if float(i.get("noted") or 0) > since and int(i.get("at") or 0) > now - LOOKBACK
            and not (conv_id and (i.get("conv") == conv_id or conv_id in (i.get("shown") or [])))]
    if not mine:
        return "", 0, 0, 0
    mine.sort(key=lambda i: -float(i.get("at") or 0))
    shown, more = mine[:MAX_ITEMS], len(mine) - MAX_ITEMS
    parts = [text_of(i, chat_key, tz, now) for i in shown] + ([f"+{more} more"] if more > 0 else [])
    line = f"[Feed since {chat_reactions.when(since, tz, now)}: {' · '.join(parts)}]"
    return line, len(shown), max(more, 0), sum(i["src"] == "subscription" for i in shown)


def since_for(chat, conv_id, now):
    marks = chat.get("elsewhere") if isinstance(chat.get("elsewhere"), dict) else {}
    last = marks.get(conv_id) if isinstance(marks.get(conv_id), (int, float)) else None
    return max(last, now - LOOKBACK) if last else now - FIRST_LOOKBACK


def mark(chat, conv_id, now):
    """Move conv_id's watermark to now; forget conversations the chat no longer has."""
    marks = chat.get("elsewhere") if isinstance(chat.get("elsewhere"), dict) else {}
    alive = {chat.get("conv_id"), *(chat.get("convs") or {})}
    chat["elsewhere"] = {c: t for c, t in marks.items() if c in alive and c != conv_id}
    chat["elsewhere"][conv_id] = now


def enabled(kind):
    """Use the registry default when runtime settings are unavailable."""
    from ra_common import user_settings
    key = "feed_" + kind.replace("-", "_")
    try:
        store, state = host_config.owner_settings_snapshot()
        return store.effective(key, state)[0] == "on"
    except Exception:  # noqa: BLE001 (the Feed is background context)
        return user_settings.REGISTRY[key].default == "on"


def for_turn(state, key, turn, text, tz, save, trace_id=None, now=None, decisions_file=None, jobs_dir=None,
             platform=None):
    """Add the Feed and advance the conversation's watermark when its adapter and setting allow it."""
    now = now or time.time()
    trace_id = tracing.valid_trace_id(trace_id) or tracing.new_trace_id()
    try:
        kind = board_share.feed_kind(platform, key)
        conv_id = getattr(turn, "conv_id", None)
        if not kind or not conv_id:
            return text
        with turn.lock:
            if turn.aborted:
                return text
            chat = state.get(str(key)) or {}
            since = since_for(chat, conv_id, now)
        if not enabled(kind):
            tracing.write_action("bridge", "elsewhere.digest", "skipped", "setting_off", trace_id,
                                 chat_kind=kind, chars=0, items=0, more=0, subscriptions=0)
            return text
        if decisions_file is None:
            from chat import chat_decisions
            decisions_file = chat_decisions.DONE
        from devjobs import pr_subscriptions
        items = stored(decisions_file) + job_items(since, jobs_dir) + stored(pr_subscriptions.STATE)
        line, shown, more, subscriptions = digest(items, key, conv_id, since, tz, now)
        with turn.lock:
            if not turn.aborted:
                mark(state.setdefault(str(key), {}), conv_id, now)
                save(state)
        tracing.write_action("bridge", "elsewhere.digest", "ok", None, trace_id, items=shown, more=more,
                             chars=len(line), subscriptions=subscriptions, chat_kind=kind)
        if line:
            return f"{line}\n{text}"
        return text
    except Exception as e:  # noqa: BLE001  (background context only: never fail a turn)
        log(f"elsewhere: no line for chat {key}: {e!r}")
        tracing.write_action("bridge", "elsewhere.digest", "error", e.__class__.__name__, trace_id)
        return text
