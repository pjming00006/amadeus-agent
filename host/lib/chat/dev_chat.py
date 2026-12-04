"""The dev chat: one Telegram group that gets every dev-job message, set by the owner's /devchat.

  /devchat here    (in a group) dev-job messages go to this group from now on
  /devchat off     back to the default: each job's own chat (the chat it was queued from, else the owner's)
  /devchat         shows the current setting

What goes there when it's set (target() / send()): job progress and results (lib/devjobs/dev_jobs.py Runner and the
worker's restart notice), PR conflicts cards (lib/devjobs/pr_sync.py, after each job and at bridge start), the
pre-merge check status (lib/devjobs/pr_validate.py) and the
failed-job investigation turn (lib/devjobs/job_failures.py). Telegram /deploy results don't: the deploy build reads
neither this host's files nor a parameter the wake bot could write, so they still go to the chat /deploy was sent
from (send /deploy in the dev chat to get them there).

The Lambda lets only allowlisted users' commands through and records /devchat here|off in the activity log; the
bridge checks the user again and writes the trace event. STATE is the agent user's file (the bridge runs as that
user), so before using it target() asks Telegram whether the owner is in that chat (getChatMember, cached): a
dev chat the owner can't read is ignored. A dev chat that's gone falls back like any stored chat
(lib/chat/chat_delivery.py: a migrated group's new id, else the owner's private chat with a "↪️ Sent here" line).
"""

import json
import pathlib
import time

from chat import chat_delivery
import host_config  # same directory
from tracing import tracing
from chat.telegram_format import notice

STATE = pathlib.Path.home() / ".local/state/remote-agent/dev-chat.json"
MEMBER = ("creator", "administrator", "member", "restricted")
CHECK_TTL = 3600
_checked = {}  # (chat, owner) -> (monotonic time, True/False)
log = host_config.log


def get():
    """The dev chat's id (str), or None when it isn't set."""
    try:
        data = json.loads(STATE.read_text())
    except (OSError, ValueError):
        return None
    cid = str((data or {}).get("chat_id") or "") if isinstance(data, dict) else ""
    return cid if cid.startswith("-") and cid[1:].isdigit() else None


def title():
    try:
        return (json.loads(STATE.read_text()) or {}).get("title") or None
    except (OSError, ValueError, AttributeError):
        return None


def owner_in(tg, chat_id, owner):
    """Telegram says the owner is in chat_id (True), isn't (False); None when it couldn't be asked."""
    key = (str(chat_id), str(owner))
    hit = _checked.get(key)
    if hit and time.monotonic() - hit[0] < CHECK_TTL:
        return hit[1]
    try:
        r = tg.call("getChatMember", chat_id=int(chat_id), user_id=int(owner))
    except Exception as e:  # noqa: BLE001
        log(f"dev chat: getChatMember failed: {e!r}")
        return None
    if not isinstance(r, dict):
        return None
    ok = bool(r.get("ok")) and ((r.get("result") or {}).get("status") in MEMBER)
    _checked[key] = (time.monotonic(), ok)
    return ok


def target(tg, default, owner=None):
    """Where a dev-job message goes: the dev chat when one is set (and the owner is in it, when owner and tg are
    given), else default."""
    dev = get()
    if not dev:
        return default
    if owner and tg is not None and owner_in(tg, dev, owner) is False:
        log(f"dev chat {dev}: the owner isn't in it; using the job's chat")
        return default
    return dev


def send(tg, default, text, owner, job_id, **kw):
    """tg.send to target(); the dev chat goes through chat_delivery (fallback when it's gone). -> message ids."""
    chat = target(tg, default, owner)
    if not chat:
        return []
    if chat == get() and str(chat) != str(default or ""):
        return chat_delivery.send(tg, chat, text, owner, ("job", job_id), **kw).ids
    return tg.send(chat, text, **kw) or []


# --- /devchat (the chat bridge, lib/chat/bridge_controls.py) -----------------------------------------------

def save(chat_id, name):
    host_config.write_json(STATE, {"chat_id": str(chat_id), "title": name, "set_at": int(time.time())})


def where_text(cid, name):
    return f'"{name}"' if name else str(cid)


def command(chat_id, text, chat_title=None):
    """/devchat [here|off] sent in chat_id (the owner's: the bridge checked) -> the reply. chat_title: the group's
    title (lib/chat/chat_titles.py). One trace action event per change (or refusal)."""
    words = text.split()[1:]
    word = words[0].lower() if words else ""
    cur = get()
    if not word:
        if not cur:
            return notice("🛠 Dev chat", ("Chat", "not set"),
                          "Dev job messages go to the chat each job was started from.",
                          "Send /devchat here in a group to get them all there.")
        return notice("🛠 Dev chat", ("Chat", where_text(cur, title())),
                      "Dev job progress and results, PR sync cards and failed-job checks go there.",
                      "/devchat off sends them back to each job's own chat.")
    trace = tracing.new_trace_id()
    if word == "here":
        if not str(chat_id).startswith("-"):
            tracing.write_action("bridge", "devchat.set", "refused", "private_chat", trace_id=trace)
            return notice("❌ Dev chat not set", ("Reason", "this is your private chat"),
                          "Send /devchat here in a group (just you and the bot).")
        save(chat_id, chat_title)
        tracing.write_action("bridge", "devchat.set", "ok", None, trace_id=trace, replaced=bool(cur))
        return notice("✅ Dev chat set", ("Chat", where_text(chat_id, chat_title)),
                      "Dev job progress and results, PR sync cards and failed-job checks now come here.",
                      "/devchat off undoes it.")
    if word == "off":
        if not cur:
            tracing.write_action("bridge", "devchat.off", "ok", "not_set", trace_id=trace)
            return notice("✅ Dev chat already off", "Dev job messages go to the chat each job was started from.")
        STATE.unlink(missing_ok=True)
        tracing.write_action("bridge", "devchat.off", "ok", None, trace_id=trace)
        return notice("✅ Dev chat off", "Dev job messages go to the chat each job was started from again.")
    return notice("❓ Unknown /devchat option", "Use /devchat, /devchat here or /devchat off.")
