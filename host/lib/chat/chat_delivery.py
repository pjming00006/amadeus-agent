"""Unattended messages to a stored chat id: when that chat is gone, they still reach the owner.

Scheduled task and follow-up runs (lib/chat/unattended_turn.py, lib/task_alerts.py), failed-job investigations
(lib/devjobs/job_failures.py), decision turns (lib/chat/chat_decisions.py) and dev-job messages to the dev chat (lib/chat/dev_chat.py
deliver(): kind "job", or "devchat" for PR cards and pre-merge checks; a migrated dev chat moves dev-chat.json) send to a chat id stored long before. When
Telegram refuses it because the chat itself is gone or unusable (telegram_api.chat_gone: chat not found, bot
kicked, not a member or blocked, no right to post, a group migrated to a supergroup), send() delivers it anyway:

- a migrated group: the same message to the new supergroup (Telegram's migrate_to_chat_id);
- otherwise, or when that fails too: the owner's private chat, with one line under the title:
  "↪️ Sent here: task t1a2b's chat isn't reachable (Forbidden: bot was kicked from the group chat)."

Every such case is reported to the wake-bot Lambda through the agent-tasks path ({"task_request":
{"action": "chat_gone", "kind", "id", "chat_id", "reason", "sent_to"}}, tasks.chat_gone_request). The bridge runs as the
agent user and can't write the activity log; the Lambda can. It asks Telegram about the chat itself (getChat),
records the event (with "sent_to": where the message went instead), and for a migrated group moves every task and
follow-up on the old id to the new one at once, so later runs of all of them go straight there. A report that fails is only logged: the message was delivered either way.

The caller gets a Delivery (where it went and why): task_alerts.Run emails the owner when a task's chat is gone,
and the callers park the reply's conversation in the chat that actually got it.
"""

import json
from dataclasses import dataclass, field

import host_config  # same directory
from chat import chat_titles
from chat.telegram_api import chat_gone
from chat.telegram_format import md_escape

NOUNS = {"task": "task", "followup": "follow-up", "jobfail": "job", "decision": "conversation", "job": "job",
         "devchat": "dev chat"}  # devchat: lib/chat/dev_chat.py's own messages (PR cards, checks) and migrations
log = host_config.log


@dataclass
class Delivery:
    ids: list = field(default_factory=list)  # the sent message ids ([] when nothing got through)
    chat_id: str = ""         # the chat that got it (or was tried last)
    reason: str = None        # why the stored chat couldn't be used (Telegram's words); None: it could
    moved_to: str = None      # a migrated group's new id, when it went there
    fell_back: bool = False   # sent to the owner's private chat instead
    asked: str = ""           # the stored chat id it was meant for


def note(what, reason):
    """The one line in front of a message that came to the owner's chat instead."""
    kind, ident = what
    if kind == "devchat":
        return f"↪️ Sent here: the dev chat isn't reachable ({reason})."
    return f"↪️ Sent here: {NOUNS.get(kind, kind)} {ident}'s chat isn't reachable ({reason})."


def with_note(text, line, markdown=False):
    """text with `line` after its first line (the title), escaped for Markdown text."""
    head, _, rest = text.partition("\n")
    line = md_escape(line) if markdown else line
    return f"{head}\n{line}" + (f"\n{rest}" if rest else "")


def report(what, chat_id, reason, sent_to=None):
    """Tell the Lambda (activity log; a migrated group's tasks all move to its new id). sent_to: the chat that got
    the message instead (None: none). Never raises."""
    kind, ident = what
    try:
        cfg = host_config.chat_config()
        req = {"action": "chat_gone", "kind": kind, "id": str(ident), "chat_id": str(chat_id), "reason": reason}
        if sent_to:
            req["sent_to"] = str(sent_to)
        r = host_config.aws_client("lambda").invoke(FunctionName=cfg["function_name"],
                                                    Payload=json.dumps({"task_request": req}).encode())
        out = json.loads(r["Payload"].read() or "null")
        log(f"{kind} {ident}: chat {chat_id} gone; Lambda: {json.dumps(out)[:300]}")
    except Exception as e:  # noqa: BLE001  (the message went out anyway)
        log(f"{kind} {ident}: couldn't report chat {chat_id} as gone: {e!r}")


def send(tg, chat_id, text, owner, what, *, exact=False, check_migration=None, **kw):
    """tg.send(chat_id, text, **kw), falling back as the module docstring says. owner: the owner's private
    chat (an allowlisted user id; None: no fallback). what: (kind, id) with kind a NOUNS key.
    check_migration, when supplied, must verify a migrated destination before any send. -> Delivery."""
    errors = []
    ids = tg.send(chat_id, text, errors=errors, **kw) or []
    gone = chat_gone(errors[-1]) if errors and not ids else None
    if not gone:
        return Delivery(ids, str(chat_id), asked=str(chat_id))
    reason, new = gone
    if new and (check_migration is None or check_migration(tg, new, owner)):
        chat_titles.record_migration(chat_id, new)  # `agent-tasks chats` / --chat fold the old id into it
        errors = []
        ids = tg.send(new, text, errors=errors, **kw) or []
        if ids:
            log(f"{what[0]} {what[1]}: chat {chat_id} became {new}; sent there")
            report(what, str(chat_id), reason, sent_to=new)
            return Delivery(ids, new, reason, moved_to=new, asked=str(chat_id))
        again = chat_gone(errors[-1]) if errors else None
        reason = again[0] if again else reason
    if not owner or str(owner) == str(chat_id):
        report(what, str(chat_id), reason)
        return Delivery([], str(chat_id), reason, asked=str(chat_id))
    fallback = text if exact else with_note(text, note(what, reason), kw.get("markdown"))
    ids = tg.send(owner, fallback, **kw) or []
    log(f"{what[0]} {what[1]}: chat {chat_id} gone ({reason}); sent to the owner's chat")
    report(what, str(chat_id), reason, sent_to=owner if ids else None)
    return Delivery(ids, str(owner), reason, fell_back=True, asked=str(chat_id))
