"""Which Telegram chat a turn is in, for the agent: "private" or a group's title (getChat, cached).

Every agent turn the bridge runs (chat, scheduled task, follow-up, forwarded mail, failed-job check, decision)
starts with a "[Chat: …]" line under its "[Now: …]" line (telegram_bridge._run_agent), so the agent can say
"you're in <title>" and suggest a better-fitting topic group before `agent-tasks create`.

  [Chat: private]                    the owner's private chat with the bot (a positive id: the user's)
  [Chat: group "Dev"]                a group, by its title
  [Chat: group -1001234567890]       a group whose title Telegram didn't give (yet)

Titles are cached in STATE ({chat id: {"title", "checked", "seen"}}) for TTL, so a turn costs at most one getChat
per group every few hours; a failed lookup keeps the cached title. The same file is the host's list of chats it
has seen (known()), which `agent-tasks chats` hands to the Lambda. The file is the agent user's (the bridge runs as
it), so nothing here is trusted for delivery: it's context and a hint only.
"""

import json
import pathlib
import threading
import time

import host_config  # same directory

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
    """One line, no quotes or brackets (it sits inside the '[Chat: group "…"]' line), at most MAX_TITLE."""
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
        title = entry.get("title")
        if tg and now - int(entry.get("checked") or 0) > TTL:
            try:
                r = tg.call("getChat", chat_id=int(cid))
            except Exception as e:  # noqa: BLE001  (context only: never break a turn)
                host_config.log(f"getChat {cid}: {e!r}")
                r = None
            if isinstance(r, dict) and r.get("ok"):
                title = clean((r.get("result") or {}).get("title")) or title
                entry["checked"] = now
        entry.update(title=title, seen=now)
        data[cid] = entry
        if len(data) > MAX_CHATS:  # keep the most recently seen
            data = dict(sorted(data.items(), key=lambda kv: -int((kv[1] or {}).get("seen") or 0))[:MAX_CHATS])
        try:
            host_config.write_json(STATE, data)
        except OSError as e:
            host_config.log(f"couldn't write {STATE}: {e!r}")
        return title


def cached_title(chat_id):
    """A group's title from the cache only (no getChat, no write), else None: for lines about other chats
    (lib/chat/chat_elsewhere.py)."""
    entry = _load().get(str(chat_id or ""))
    return clean(entry.get("title")) if isinstance(entry, dict) else None


def label(chat_id, now=None, tg=None):
    """'private', 'group "Dev"' or 'group -100…' ('' for no chat)."""
    cid = str(chat_id or "")
    if not cid:
        return ""
    if is_private(cid):
        return "private"
    title = title_of(cid, now, tg)
    return f'group "{title}"' if title else f"group {cid}"


def context_line(chat_id, now=None, tg=None, end=""):
    """'[Chat: …]' + end for the agent's message, or '' when the turn has no chat."""
    text = label(chat_id, now, tg)
    return f"[Chat: {text}]{end}" if text else ""


def known():
    """Group ids the bridge has seen a turn in (most recent first)."""
    data = {k: v for k, v in _load().items() if isinstance(v, dict) and k.startswith("-") and k[1:].isdigit()}
    return sorted(data, key=lambda k: -int(data[k].get("seen") or 0))
