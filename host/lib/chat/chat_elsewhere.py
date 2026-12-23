"""What happened in the owner's OTHER chats and conversations, as one background line in front of a chat turn.

In an enabled owner chat, a turn gets, after its time, chat and optional context-size headers, at most one line like

    [Feed since 22:40: 23:12 deploy 253e53b ok · 23:10 job m1lke7 done (PR #125) · 23:05 task t9a1 confirmed in group (untrusted title) "Reminders" · +2 more]

newest first, at most MAX_ITEMS items ("+N more" for the rest), times in the owner's zone (chat_reactions.when),
chat names from chat_titles' cache (no getChat in a turn). No line when nothing happened. The digest contains
a source word, an id, an outcome, a PR number and where it happened. Group titles are quoted untrusted text.

What counts (RELEVANT, first match wins): task created / confirmed / moved / cancelled, follow-up set /
cancelled, deploy result / rollback, email sent / discarded, Drive share done, calendar change approved, repo
created, ra-app request approved or direct write done / failed, dev jobs queued / done / failed and a Subscription's start, delivered
events and ending, an owner override recorded or applied, and an outside review (ra_common/loop_events.py
feed_item()). A job that leaves the queue (root let it run, or the owner stopped it) loses its queued entry, and nothing
else shows until it's done or failed (drop()).
Requests made in THIS conversation are left out (its decision lines, chat_decisions, already say it), and so is anything chat_decisions put in this
conversation as a line (e.g. a deploy result in the owner's current conversation). Pure reads never count.

Where the items come from, without slowing a turn: the activity log only. chat_decisions already reads both halves
of the log (host files every 15 s, the Lambda's bucket every 5 min plus the pushes and a turn's catch_up) and hands
every new event to note() (its apply()). note() keeps a small digest in the decision state file (chat_decisions.DONE,
key "elsewhere": [{"at" (event time), "noted" (when the bridge saw it), "key", "src", "rid", "word", "chat", "conv",
"shown": [conv ids that got it as a decision line]}, plus "sub", "kind", "pr", ... for a Subscription]), at most
KEEP_ITEMS, none older than LOOKBACK. A turn only reads that file (atomic writes, so no lock and no wait on a
running S3 read). Dev jobs and Subscriptions reach the log through root (`ra-turn note job|sub`, `end sub`,
`check job`, `control job`).
Origin of an activity event: the agent's own request carries it (ra_common.activity.origin(),
the Lambda's tasks.request_origin: "conv", "chat"); the owner's tap carries only the request id, so it takes
its request's origin (chat_decisions' "reqs"); a job or Subscription event carries the one root took from its signed
copy (loop_events.origin()). The owner's own commands (/at, /every, /deploy) and deploy results have none and are
shown in conversations where chat_decisions didn't put their line.

Watermark: per conversation in the chat state ("elsewhere": {conv_id: epoch of its last turn's start}); an
item counts when the bridge noted it after that (a late bucket read still shows up once). A conversation
without one (fresh, or older than this feature) looks back FIRST_LOOKBACK; none looks back more than LOOKBACK.

Never fails a turn: any problem is logged and traced (action "elsewhere.digest", outcome "error", the exception's
class name) and the turn goes on without the line. Enabled turns trace sizes and counts.
Disabled turns trace setting_off.
"""

import json
import pathlib
import secrets
import sys
import time

import host_config  # same directory
from chat import board_share, chat_titles
from tracing import tracing

_ROOTLIB = str(pathlib.Path(__file__).resolve().parent.parent.parent / "rootlib")
if _ROOTLIB not in sys.path:
    sys.path.append(_ROOTLIB)
from ra_common import loop_events  # noqa: E402

MAX_ITEMS = 5
FIRST_LOOKBACK = 2 * 3600
LOOKBACK = 24 * 3600
KEEP_ITEMS = 300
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
         "repo": "repo", "task": "task", "followup": "follow-up", "deploy": "deploy", "job": "job",
         "override": "owner override"}
log = host_config.log


def word_of(ev):
    if ev.get("action") == "cancel_intent":
        return None
    if (ev.get("source") == "app" and ev.get("actor") == "agent" and (ev.get("details") or {}).get("app")
            and ev.get("outcome") in ("done", "failed")):
        return ev["outcome"]  # Direct write. Pin and approval results keep their existing rules.
    for src, action, outcome, word in RELEVANT:
        if ev.get("source") == src and ev.get("outcome") == outcome and action in (None, ev.get("action")):
            return word
    return None


# --- Noting events (the caller holds the decision state lock) ------------------------------------------

def add(state, item, trace_id):
    """Keep and trace one Feed item. A shared key replaces the previous state of the same request."""
    item["id"] = secrets.token_hex(4)
    sub = item.get("sub")
    trace_id = tracing.valid_trace_id(trace_id) or tracing.new_trace_id()
    try:
        items = state.get("elsewhere") or []
        if key := item.get("key"):
            items = [i for i in items if isinstance(i, dict) and i.get("key") != key]
        state["elsewhere"] = prune([*items, item], item["noted"])
    except Exception as exc:  # noqa: BLE001 (a digest problem never costs a delivery)
        tracing.write_action("bridge", "elsewhere.add", "error", type(exc).__name__, trace_id, sub=sub, item=item["id"])
        return False
    tracing.write_action("bridge", "elsewhere.add", "ok", None, trace_id, sub=sub, item=item["id"])
    return True


def drop(state, key, trace_id):
    """Take a request's entry out of the Feed (a queued job that started or was stopped). -> dropped?"""
    trace_id = tracing.valid_trace_id(trace_id) or tracing.new_trace_id()
    try:
        items = state.get("elsewhere") or []
        kept = [i for i in items if not (isinstance(i, dict) and i.get("key") == key)]
        if len(kept) == len(items):
            return False
        state["elsewhere"] = kept
    except Exception as exc:  # noqa: BLE001 (a digest problem never costs a delivery)
        tracing.write_action("bridge", "elsewhere.drop", "error", type(exc).__name__, trace_id)
        return False
    tracing.write_action("bridge", "elsewhere.drop", "ok", None, trace_id, items=len(items) - len(kept))
    return True


def note(st, ev, origin, shown, at, now):
    """Keep one activity event for other conversations' digests when it counts. st: the decision state;
    origin: {"conv", "chat"} or None; shown: conv ids that got it as a decision line; at: its epoch.
    A job or Subscription event (loop_events) carries its own origin; a job's start or the owner's stop of it only
    takes its queued entry out. A request's newer state replaces its older
    item. -> kept? Never raises."""
    try:
        loop = loop_events.feed_item(ev)
        if loop and loop.get("drop"):
            drop(st, loop["key"], (ev.get("details") or {}).get("trace_id"))
            loop = None
        word = None if loop else word_of(ev)
        if not (loop or word):
            return False
        if loop:
            origin = loop_events.origin(ev)
            item = loop
        else:
            rid = str(ev.get("request_id") or "")
            item = {"key": f"{ev['source']}:{rid or ev['action'] + ':' + ev['ts']}", "src": ev["source"], "rid": rid,
                    "word": word}
            if ev["source"] == "app" and word in ("done", "failed"):
                item.update(app=ev["details"]["app"], verb=ev["action"])
        origin = origin or {}
        item.update(at=at, noted=now, chat=str(origin.get("chat") or "") or None, conv=origin.get("conv") or None,
                    shown=sorted({c for c in shown if c}))
        return add(st, item, (ev.get("details") or {}).get("trace_id"))
    except Exception as e:  # noqa: BLE001  (a digest problem never costs a decision line)
        log(f"elsewhere: couldn't note an event: {e!r}")
        return False


def prune(items, now):
    fresh = [i for i in items if isinstance(i, dict) and now - int(i.get("noted") or 0) <= LOOKBACK]
    return sorted(fresh, key=lambda i: i.get("noted") or 0)[-KEEP_ITEMS:]


# --- Reading (a chat turn's worker) ------------------------------------------------------------------

def stored(path):
    """The decision state's digest (read without the lock: the file is replaced atomically)."""
    try:
        data = json.loads(pathlib.Path(path).read_text())
    except (OSError, ValueError):
        return []
    items = data.get("elsewhere") if isinstance(data, dict) else None
    return [i for i in items or [] if isinstance(i, dict)]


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
    if src == "outside_review":
        from devjobs import pr_sub_context
        return (f"{chat_reactions.when(item['at'], tz, now)} {loop_events.repo_of(item)} {pr_sub_context.summary(item)}"
                f"{where(item, chat_key)}")
    rid = chat_decisions.plain(item.get("rid"), 64)
    ident = f"deploy {rid[:7]}" if src == "deploy" and rid else f"{NOUNS.get(src, src)} {rid}".strip()
    if src == "app" and item.get("app"):
        ident = f"app {chat_decisions.plain(item['app'], 40)} {chat_decisions.plain(item['verb'], 32)}"
    pr = f" (PR #{item['pr']})" if isinstance(item.get("pr"), int) else ""
    word = chat_decisions.plain(item.get("word"), 20)
    if src == "override":
        word += f", {item['decisions']} decision{'s' if item['decisions'] != 1 else ''}"
        pr = f" ({loop_events.repo_of(item)} #{item['pr']})"
    if src == "job":
        from devjobs import dev_job_cards as cards
        word = chat_decisions.plain(cards.result_words(item), 40)
        if item.get("reviewed_head") and item.get("outcome") in ("approve", "changes"):
            word += f" at {cards.short_head(item['reviewed_head'])}"
        if pr and (repo := loop_events.repo_of(item)):
            pr = f" ({repo} #{item['pr']})"
    return (f"{chat_reactions.when(item.get('at'), tz, now)} {ident} {word}"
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


def for_turn(state, key, turn, text, tz, save, trace_id=None, now=None, decisions_file=None, platform=None):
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
        line, shown, more, subscriptions = digest(stored(decisions_file), key, conv_id, since, tz, now)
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
