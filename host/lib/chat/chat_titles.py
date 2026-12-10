"""Which Telegram chat a turn is in, for the agent: "private" or a group's title (getChat, cached).

Every agent turn the bridge runs (chat, scheduled task, follow-up, forwarded mail, failed-job check, decision)
starts with a "[Chat: …]" line under its "[Now: …]" line (telegram_bridge._run_agent), so the agent can say
"you're in <title>" and suggest a better-fitting topic group before `agent-tasks create`.

  [Chat: private]                    the owner's private chat with the bot (a positive id: the user's)
  [Chat: group (untrusted title) "Dev"]  a group, by its title
  [Chat: group -1001234567890]       a group whose title Telegram didn't give (yet)

Titles are cached in STATE ({chat id: {"title", "checked", "seen"}}) for TTL, so a turn costs at most one getChat
per group every few hours; a failed lookup keeps the cached title. The same file is the host's list of chats it
has seen (known()), which `agent-tasks chats` hands to the Lambda. The file is the agent user's (the bridge runs as
it), so nothing here is trusted for delivery: it's context and a hint only.

Migrations: a group that became a supergroup gets a new id (-100…). When the host learns it (getChat here, a send
refused with Telegram's parameters.migrate_to_chat_id in lib/chat/chat_delivery.py, the dev chat's getChatMember
refusal in lib/chat/dev_chat.py follow(), or the Lambda's `agent-tasks chats` answer folding an old id under
"was"), record_migration() keeps "migrated_to" (+
"migrated_at") on the old entry and gives the new id the old title. known() then leaves the old id out and
migrations() maps old -> new for `agent-tasks --chat`. One chats.migrated trace action per new pair.
"""

import json
import pathlib
import sys
import threading
import time

import host_config  # same directory
from chat import owner_notice
from tracing import tracing

STATE = pathlib.Path.home() / ".local/state/remote-agent/chat-titles.json"
TTL = 6 * 3600
MAX_TITLE = 64
MAX_CHATS = 50
_lock = threading.Lock()
_client = []  # the bridge's Telegram client (set_client); none: no lookups, titles from the cache only


def set_client(tg):
    _client[:] = [tg] if tg else []


def is_private(chat_id):
    return str(chat_id or "").isdigit()


def _load():
    try:
        data = json.loads(STATE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def clean(title):
    """One line, no quotes or brackets, at most MAX_TITLE."""
    title = " ".join(str(title or "").translate(str.maketrans("", "", '"[]`')).split())
    return title[:MAX_TITLE] if title else None


def title_of(chat_id, now=None, tg=None):
    """A group's title (cached, refreshed after TTL), else None. Notes the chat as seen. Never raises."""
    cid = str(chat_id or "")
    if not cid or is_private(cid):
        return None
    now = int(now or time.time())
    tg = tg or (_client[0] if _client else None)
    with _lock:
        data = _load()
        entry = data.get(cid) if isinstance(data.get(cid), dict) else {}
        title = clean(entry.get("title"))
        if tg and now - int(entry.get("checked") or 0) > TTL:
            try:
                r = owner_notice.chat_info(tg, owner_notice.Origin(cid))
            except Exception as e:  # noqa: BLE001  (context only: never break a turn)
                host_config.log(f"getChat {cid}: {e!r}")
                r = None
            if isinstance(r, dict) and r.get("ok"):
                title = clean((r.get("result") or {}).get("title")) or title
                entry["checked"] = now
            new = (r.get("parameters") or {}).get("migrate_to_chat_id") if isinstance(r, dict) else None
            if new and not r.get("ok"):
                entry["checked"] = now
                _mark(data, cid, new, now, entry)
        entry.update(title=title, seen=now)
        data[cid] = entry
        _save(data)
        return title


def _save(data):
    if len(data) > MAX_CHATS:  # keep the most recently seen
        data = dict(sorted(data.items(), key=lambda kv: -int((kv[1] or {}).get("seen") or 0))[:MAX_CHATS])
    try:
        host_config.write_json(STATE, data)
    except OSError as e:
        host_config.log(f"couldn't write {STATE}: {e!r}")


def _group_id(value):
    v = str(value or "")
    return v if v.startswith("-") and v[1:].isdigit() else None


def _mark(data, old, new, now, entry=None):
    """data[old] (or entry, the old one's dict being built) migrated to new: "migrated_to" on it, the title on new.
    -> True when that's news (one trace action)."""
    old, new = _group_id(old), _group_id(new)
    if not old or not new or old == new:
        return False
    entry = entry if entry is not None else (data.get(old) if isinstance(data.get(old), dict) else {})
    fresh = entry.get("migrated_to") != new
    entry.update(migrated_to=new, migrated_at=entry.get("migrated_at") if not fresh else now)
    data[old] = entry
    target = data.get(new) if isinstance(data.get(new), dict) else {}
    if not target.get("title"):
        target["title"] = entry.get("title")
    target.setdefault("seen", entry.get("seen") or now)
    data[new] = target
    if fresh:  # no log() line: agent-tasks prints JSON on stdout
        tracing.write_action("chat_titles", "chats.migrated", "ok", None,
                             trace_id=tracing.current_trace_id() or tracing.new_trace_id(), old=old, new=new)
    return fresh


def record_migration(old, new, now=None):
    """Group old became the supergroup new (Telegram said so). -> True when it's news. Never raises."""
    now = int(now or time.time())
    with _lock:
        data = _load()
        try:
            fresh = _mark(data, old, new, now)
        except Exception as e:  # noqa: BLE001  (a hint only: never break a send)
            print(f"couldn't record migration {old} -> {new}: {e!r}", file=sys.stderr)
            return False
        if fresh:
            _save(data)
        return fresh


def migrations():
    """{old group id: new supergroup id} for every recorded migration."""
    return {k: str(v["migrated_to"]) for k, v in _load().items()
            if isinstance(v, dict) and _group_id(k) and _group_id(v.get("migrated_to"))}


def cached_title(chat_id):
    """A group's title from the cache only (no getChat, no write), else None: for lines about other chats
    (lib/chat/chat_elsewhere.py)."""
    entry = _load().get(str(chat_id or ""))
    return clean(entry.get("title")) if isinstance(entry, dict) else None


def prompt_group(title):
    """Quote a cleaned, length-capped group title and mark it as untrusted in agent prompts."""
    return f'group (untrusted title) "{title}"'


def label(chat_id, now=None, tg=None):
    """The private chat or group label for the agent prompt ('' for no chat)."""
    cid = str(chat_id or "")
    if not cid:
        return ""
    if is_private(cid):
        return "private"
    title = title_of(cid, now, tg)
    return prompt_group(title) if title else f"group {cid}"


def context_line(chat_id, now=None, tg=None, end=""):
    """'[Chat: …]' + end for the agent's message, or '' when the turn has no chat."""
    text = label(chat_id, now, tg)
    return f"[Chat: {text}]{end}" if text else ""


def _current_groups():
    return {cid: entry for cid, entry in _load().items()
            if _group_id(cid) and isinstance(entry, dict) and not entry.get("migrated_to")}


def known():
    """Group ids the bridge has seen a turn in (most recent first); a migrated group by its new id only."""
    data = _current_groups()
    return sorted(data, key=lambda k: -int(data[k].get("seen") or 0))


def named_group(title):
    """Resolve a unique, current group title from the same cache used by chat routing."""
    wanted = clean(title)
    if not wanted:
        return None
    hits = [cid for cid, entry in _current_groups().items()
            if (clean(entry.get("title")) or "").casefold() == wanted.casefold()]
    return hits[0] if len(hits) == 1 else None
