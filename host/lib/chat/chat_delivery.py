"""Deliver unattended messages to stored chats and explain private fallbacks."""

import datetime
import fcntl
import json
import pathlib
from dataclasses import dataclass, field

from chat import owner_notice
from peer_keyboard import FALLBACK_PREFIX

REASONS = {
    "bot_removed": "bot removed",
    "owner_absent": "owner not in it",
    "migrated": "group moved to a new id",
    "cannot_post": "cannot post",
    "check_failed": "check failed",
}
DESTINATIONS = {
    "approval": ("{id} approval", "Make your next request in {group} with just you and the bot."),
    "mail": ("mail", "Run /mailchat here in {group} with just you and the bot."),
    "peer_mail": ("mail", "Run /mailchat here in {group} with just you and the bot."),
    "devchat": ("dev", "Run /devchat here in {group}."),
    "job": ("dev", "Run /devchat here in {group}."),
    "jobfail": ("job {id}", "Run /devchat here in {group} for future job messages."),
    "decision": ("conversation {id}", "Continue in {group} and make the next request there."),
    "task": ("task {id}", "Ask the agent to move the task to {group}."),
    "followup": ("follow-up {id}", "Ask the agent to move the follow-up to {group}."),
    "todo": ("to-do {id}", "Ask the agent to move the to-do to {group}."),
}
REPORT_STATE = pathlib.Path.home() / ".local/state/remote-agent/chat-fallback-reports.json"


@dataclass(frozen=True)
class Fallback:
    chat_id: str
    reason: str
    title: str = None


@dataclass
class Delivery:
    ids: list = field(default_factory=list)  # the sent message ids ([] when nothing got through)
    chat_id: str = ""         # the chat that got it (or was tried last)
    reason: str = None        # why the stored chat couldn't be used (Telegram's words); None: it could
    moved_to: str = None      # a migrated group's new id, when it went there
    fell_back: bool = False   # sent to the owner's private chat instead
    asked: str = ""           # the stored chat id it was meant for
    fallback: Fallback = None  # kept with later messages for a delivery already routed elsewhere


def fallback_reason(fallback):
    from chat import chat_titles

    return "migrated" if str(fallback.chat_id) in chat_titles.migrations() else fallback.reason


def note(what, reason, title=None):
    """The shared line for a delivery that went to another chat."""
    kind, ident = what
    noun, hint = DESTINATIONS[kind]
    titled = f' "{title}"' if title else ""
    group = "the new group" if reason == "migrated" else "the group"
    return (f"{FALLBACK_PREFIX}{noun.format(id=ident)} chat{titled} is not usable "
            f"({REASONS[reason]}); {hint.format(group=group)}")


def fallback_note(what, fallback, *, reason=None):
    """Add a cached title and migration hint without making a chat API call."""
    from chat import chat_titles

    title = chat_titles.clean(fallback.title) or chat_titles.cached_title(fallback.chat_id)
    return note(what, reason or fallback_reason(fallback), title)


def with_note(text, line, markdown=False):
    """text with `line` after its first line (the title), escaped for Markdown text."""
    head, _, rest = text.partition("\n")
    if markdown:
        from chat.telegram_format import md_escape
        line = md_escape(line)
    return f"{head}\n{line}" + (f"\n{rest}" if rest else "")


def report(what, chat_id, reason, sent_to=None, *, notice_only=False, daily_fallback=False):
    """Tell the Lambda where the send went. A notice-only report records the route check in the activity log."""
    import host_config

    kind, ident = what
    try:
        cfg = host_config.chat_config()
        req = {"action": "chat_gone", "kind": kind, "id": str(ident), "chat_id": str(chat_id), "reason": reason}
        if notice_only:
            req["notice_only"] = True
        if daily_fallback:
            req["daily_fallback"] = True
        if sent_to:
            req["sent_to"] = str(sent_to)
        r = host_config.aws_client("lambda").invoke(FunctionName=cfg["function_name"],
                                                    Payload=json.dumps({"task_request": req}).encode())
        out = json.loads(r["Payload"].read() or "null")
        host_config.log(f"{kind} {ident}: chat {chat_id} gone; Lambda: {json.dumps(out)[:300]}")
    except Exception as e:  # noqa: BLE001  (the message went out anyway)
        host_config.log(f"{kind} {ident}: couldn't report chat {chat_id} as gone: {e!r}")


def claim_report(chat_id):
    """Claim the destination's daily report across bridge and worker processes."""
    import host_config

    REPORT_STATE.parent.mkdir(parents=True, exist_ok=True)
    with REPORT_STATE.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        day = datetime.datetime.now(datetime.UTC).date().isoformat()
        state = host_config.load(REPORT_STATE)
        chats = state.get("chats", []) if state.get("day") == day else []
        if not isinstance(chats, list):
            chats = []
        if str(chat_id) in chats:
            return False
        host_config.write_json(REPORT_STATE, {"day": day, "chats": [*chats, str(chat_id)]})
        return True


def send_fallback(tg, chat, text, what, fallback, *, exact=False, trace_id=None, report_what=None,
                  raw_reason=None, **kw):
    """Send to the already selected alternate chat and record the fallback."""
    import host_config
    from tracing import tracing

    reason = fallback_reason(fallback)
    line = fallback_note(what, fallback, reason=reason)
    # Peer approvals hash the original preview. The adapter removes only this footer before signing.
    text = f"{text}\n{line}" if exact else with_note(text, line, kw.get("markdown"))
    ids = owner_notice.send_text(tg, owner_notice.Origin(chat), text, **kw) or []
    action = "mailchat.fallback" if what[0] in ("mail", "peer_mail") else "chat_delivery.fallback"
    tracing.write_action("chat_delivery", action, "ok" if ids else "error", reason,
                         tracing.valid_trace_id(trace_id) or tracing.current_trace_id() or tracing.new_trace_id(),
                         kind=what[0])
    try:
        claimed = claim_report(fallback.chat_id)
    except OSError as e:
        host_config.log(f"chat fallback: couldn't claim report: {e!r}")
        claimed = False
    # A migration reported by the send itself still needs the Lambda's migration check.
    # A cached migration only changes the notice.
    if claimed or (raw_reason is not None and fallback.reason == "migrated"):
        report(report_what or what, str(fallback.chat_id), raw_reason or reason,
               sent_to=chat if ids else None, notice_only=raw_reason is None, daily_fallback=True)
    return Delivery(ids, str(chat), raw_reason or reason, fell_back=True, asked=str(fallback.chat_id),
                    fallback=fallback)


def send(tg, chat_id, text, owner, what, *, exact=False, check_migration=None, fallback=None,
         group_title=None, trace_id=None, report_what=None, **kw):
    """Send to the selected chat, or use the existing migration and private fallback routes."""
    import host_config
    from chat import chat_titles
    from chat.telegram_failures import chat_failure_reason

    if fallback:
        return send_fallback(tg, chat_id, text, what, fallback, exact=exact, trace_id=trace_id,
                             report_what=report_what, **kw)
    errors = []
    ids = owner_notice.send_text(tg, owner_notice.Origin(chat_id), text, errors=errors, **kw) or []
    gone = owner_notice.chat_gone(errors[-1]) if errors and not ids else None
    if not gone:
        return Delivery(ids, str(chat_id), asked=str(chat_id))
    reason, new = gone
    code = chat_failure_reason(errors[-1])
    if new and (check_migration is None or check_migration(tg, new, owner)):
        chat_titles.record_migration(chat_id, new)
        errors = []
        ids = owner_notice.send_text(tg, owner_notice.Origin(new), text, errors=errors, **kw) or []
        if ids:
            host_config.log(f"{what[0]} {what[1]}: chat {chat_id} became {new}; sent there")
            report(report_what or what, str(chat_id), reason, sent_to=new)
            return Delivery(ids, new, reason, moved_to=new, asked=str(chat_id))
        again = owner_notice.chat_gone(errors[-1]) if errors else None
        reason = again[0] if again else reason
    if not owner or str(owner) == str(chat_id):
        report(report_what or what, str(chat_id), reason)
        return Delivery([], str(chat_id), reason, asked=str(chat_id))
    return send_fallback(tg, owner, text, what, Fallback(str(chat_id), code, group_title), exact=exact,
                         trace_id=trace_id, report_what=report_what, raw_reason=reason, **kw)
