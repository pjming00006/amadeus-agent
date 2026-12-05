"""The dev chat: one Telegram group that gets every dev-job message, set by the owner's /devchat.

  /devchat here    (in a group) dev-job messages go to this group from now on
  /devchat off     back to the default: each job's own chat (the chat it was queued from, else the owner's)
  /devchat         shows the current setting

What goes there when it's set (route() / send() / deliver()): job progress and results (lib/devjobs/dev_jobs.py Runner and the
worker's restart notice), PR conflicts cards (lib/devjobs/pr_sync.py, after each job and at bridge start), the
pre-merge check status (lib/devjobs/pr_validate.py) and the
failed-job investigation turn (lib/devjobs/job_failures.py). Telegram /deploy results don't: the deploy build reads
neither this host's files nor a parameter the wake bot could write, so they still go to the chat /deploy was sent
from (send /deploy in the dev chat to get them there).

The Lambda lets only allowlisted users' commands through and records /devchat here|off in the activity log; the
bridge checks the user again and writes the trace event. STATE is the agent user's file (the bridge runs as that
user), so before using it route() asks Telegram whether the owner is in that chat (getChatMember, owner_in):
  - a member: the dev chat (cached CHECK_TTL);
  - left or kicked: not used (cached); the message goes to the job's chat with one line under its title,
    "↪️ Sent here: you aren't in the dev chat "Dev"; /devchat here in a group sets a new one." (away_note);
  - a group that became a supergroup (Telegram's parameters.migrate_to_chat_id, on getChatMember or on a send):
    follow() points STATE at the new id (title and set_at kept, migrated_at + migrated_from added), writes one
    devchat.migrated trace action (old and new id) and reports it to the Lambda (chat_delivery.report, kind
    "devchat": activity log), and chat_titles records the pair (`agent-tasks chats` / --chat); then the new id
    is checked and used;
  - any other answer (Telegram unreachable, chat not found, bot kicked): unknown, not cached; the dev chat is
    used and chat_delivery handles a chat that's gone.
Every send to the dev chat goes through deliver(): lib/chat/chat_delivery.py (a migrated group's new id, else the
owner's private chat with a "↪️ Sent here" line), and a migration seen there moves STATE too (follow()). Callers:
send() (job messages), lib/devjobs/pr_sync.py (cards), lib/devjobs/pr_validate.py (status, failures) and
lib/devjobs/job_failures.py (chat_of + the turn's note line).
"""

import json
import pathlib
import time

from chat import chat_delivery
from chat import chat_titles
import host_config  # same directory
from tracing import tracing
from chat.telegram_format import notice

STATE = pathlib.Path.home() / ".local/state/remote-agent/dev-chat.json"
MEMBER = ("creator", "administrator", "member", "restricted")
NOT_MEMBER = ("left", "kicked")
CHECK_TTL = 3600
_checked = {}  # (chat, owner) -> (monotonic time, True/False); None answers aren't kept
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


def owner_in(tg, chat_id, owner, follow_migration=True, cached=True):
    """Telegram says the owner is in chat_id (True) or left / was kicked (False); None when it couldn't tell (not
    cached). A group that became a supergroup: follow() it, then the answer for the new id."""
    key = (str(chat_id), str(owner))
    hit = _checked.get(key)
    if cached and hit and time.monotonic() - hit[0] < CHECK_TTL:
        return hit[1]
    try:
        r = tg.call("getChatMember", chat_id=int(chat_id), user_id=int(owner))
    except Exception as e:  # noqa: BLE001
        log(f"dev chat: getChatMember failed: {e!r}")
        return None
    if not isinstance(r, dict):
        return None
    if not r.get("ok"):
        new = (r.get("parameters") or {}).get("migrate_to_chat_id")
        if new and follow_migration:
            new = follow(chat_id, new, r.get("description"))
            return owner_in(tg, new, owner, follow_migration=False)
        log(f"dev chat {chat_id}: getChatMember refused ({r.get('description')}); not cached")
        return None
    member = r.get("result") or {}
    status = member.get("status")
    if status in NOT_MEMBER or (status == "restricted" and member.get("is_member") is False):
        ok = False
    elif status in MEMBER:
        ok = True
    else:
        return None
    _checked[key] = (time.monotonic(), ok)
    return ok


def follow(old, new, reason=None, report=True):
    """The dev chat `old` became the supergroup `new`: STATE points there (title and set_at kept), one
    devchat.migrated trace action, and (report) the Lambda hears about it (activity log). -> the new id (str)."""
    new = str(new)
    chat_titles.record_migration(old, new)  # `agent-tasks chats` / --chat fold the old id (a repeat is a no-op)
    try:
        data = json.loads(STATE.read_text())
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict) or str(data.get("chat_id")) != str(old):
        return new  # changed meanwhile (/devchat, or another thread followed it already)
    data.update(chat_id=new, migrated_at=int(time.time()), migrated_from=str(old))
    host_config.write_json(STATE, data)
    tracing.write_action("bridge", "devchat.migrated", "ok", None, trace_id=tracing.new_trace_id(),
                         old=str(old), new=new)
    log(f"dev chat {old} became supergroup {new}; dev-chat.json follows")
    if report:
        chat_delivery.report(("devchat", "migrated"), str(old), reason or "the group became a supergroup")
    return new


def away_note():
    """The line under the title of a dev-job message that went to the job's chat: the owner isn't in the dev chat."""
    return f"↪️ Sent here: you aren't in the dev chat {where_text(get(), title())}; /devchat here in a group sets a new one."


def route(tg, default, owner=None):
    """Where a dev-job message goes -> (chat, note): the dev chat when one is set (and the owner is in it, when
    owner and tg are given), else (default, None); default with away_note() when the owner isn't in the dev chat."""
    dev = get()
    if not dev:
        return default, None
    if owner and tg is not None and owner_in(tg, dev, owner) is False:
        dev = get() or dev  # owner_in may have followed a migration
        if str(dev) == str(default or ""):
            return default, None
        log(f"dev chat {dev}: the owner isn't in it; using the job's chat")
        return default, away_note()
    return get() or dev, None


def target(tg, default, owner=None):
    """route()'s chat only."""
    return route(tg, default, owner)[0]


def deliver(tg, chat, text, owner, what, note=None, **kw):
    """tg.send(chat, text, **kw) for a route() answer -> chat_delivery.Delivery. note: route()'s line, put under the
    title. The dev chat goes through chat_delivery (owner: the fallback; what: its (kind, id)), and a migration it
    hits moves STATE too (follow())."""
    if note:
        text = chat_delivery.with_note(text, note, kw.get("markdown"))
    dev = get()
    if dev and str(chat) == dev and str(chat) != str(owner or ""):
        d = chat_delivery.send(tg, chat, text, owner, what, **kw)
        if d.moved_to:
            follow(chat, d.moved_to, d.reason, report=False)  # chat_delivery reported it already
        return d
    return chat_delivery.Delivery(tg.send(chat, text, **kw), str(chat), asked=str(chat))


def send(tg, default, text, owner, job_id, **kw):
    """A job message to route()'s chat, through deliver(). -> message ids."""
    chat, note = route(tg, default, owner)
    if not chat:
        return []
    return deliver(tg, chat, text, owner, ("job", job_id), note, **kw).ids or []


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
