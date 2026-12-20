"""Deliver unattended messages to stored chats and explain private fallbacks."""

import datetime
import fcntl
import json
import pathlib
from dataclasses import dataclass, replace

from chat import DEFAULT_PLATFORM, channel_platform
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
    "prsub": ("PR subscription {id}", "Ask for the subscription again in {group}."),
    "task": ("task {id}", "Ask the agent to move the task to {group}."),
    "followup": ("follow-up {id}", "Ask the agent to move the follow-up to {group}."),
    "checkin": ("check-in {id}", "Continue this check-in here."),
    "todo": ("to-do {id}", "Ask the agent to move the to-do to {group}."),
}
REPORT_STATE = pathlib.Path.home() / ".local/state/remote-agent/chat-fallback-reports.json"


@dataclass(frozen=True)
class Fallback:
    chat_id: str
    reason: str
    title: str = None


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
        from chat.notice_format import md_escape
        line = md_escape(line)
    shown = f"{head}\n{line}" + (f"\n{rest}" if rest else "")
    return text.restore(shown) if getattr(text, "detail", "") else shown


def report(what, chat_id, reason, sent_to=None, *, notice_only=False, daily_fallback=False, platform=DEFAULT_PLATFORM):
    """Tell the Lambda where the send went. A notice-only report records the route check in the activity log.
    platform: the chat ids' (the channel's the send went through); a Telegram request names none, as before."""
    import host_config

    kind, ident = what
    try:
        cfg = host_config.chat_config(platform=platform)
        req = {"action": "chat_gone", "kind": kind, "id": str(ident), "chat_id": str(chat_id), "reason": reason}
        if platform != DEFAULT_PLATFORM:
            req["platform"] = platform
        if notice_only:
            req["notice_only"] = True
        if daily_fallback:
            req["daily_fallback"] = True
        if sent_to:
            req["sent_to"] = str(sent_to)
        r = host_config.aws_client("lambda").invoke(FunctionName=cfg["function_name"],
                                                    Payload=json.dumps({"task_request": req}).encode())
        out = json.loads(r["Payload"].read() or "null")
        if not isinstance(out, dict) or out.get("ok") is not True:
            host_config.log(f"{kind} {ident}: chat failure report unconfirmed")
    except Exception as e:  # noqa: BLE001  (the message went out anyway)
        host_config.log(f"{kind} {ident}: chat failure report failed ({type(e).__name__})")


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


def send_fallback(notices, chat, text, what, fallback, *, exact=False, trace_id=None, report_what=None,
                  raw_reason=None, **kw):
    """Send to the already selected alternate chat and record the fallback."""
    import host_config
    from chat.owner_notice import Origin  # host-only; the wake-bot Lambda ships this module without it
    from tracing import tracing

    reason = fallback_reason(fallback)
    line = fallback_note(what, fallback, reason=reason)
    # Peer approvals hash the original preview. The adapter removes only this footer before signing.
    if exact:
        text = text.with_footer(line) if getattr(text, "detail", "") else f"{text}\n{line}"
    else:
        text = with_note(text, line, kw.get("markdown"))
    sent = notices.send_text(Origin(chat), text, **kw)
    ids = sent.ids or []
    action = "mailchat.fallback" if what[0] in ("mail", "peer_mail") else "chat_delivery.fallback"
    tracing.write_action("chat_delivery", action, "ok" if sent.complete else "error", reason,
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
               sent_to=chat if ids else None, notice_only=raw_reason is None, daily_fallback=True,
               platform=channel_platform(notices))
    return replace(sent, ids=ids, reason=raw_reason or reason, fell_back=True, asked=str(fallback.chat_id),
                    fallback=fallback)


def send(notices, chat_id, text, owner, what, *, exact=False, check_migration=None, fallback=None,
         group_title=None, trace_id=None, report_what=None, alternate=None, **kw):
    """Send to the selected chat, following migrations and trying an alternate route before private fallback."""
    import host_config
    from chat.owner_notice import Origin  # host-only; the wake-bot Lambda ships this module without it
    from chat import chat_titles

    if fallback:
        return send_fallback(notices, chat_id, text, what, fallback, exact=exact, trace_id=trace_id,
                             report_what=report_what, **kw)
    sent = notices.send_text(Origin(chat_id), text, **kw)
    gone = sent.failure
    if not gone:
        return replace(sent, ids=sent.ids or [], asked=str(chat_id))
    reason, new = gone.reason, gone.moved_to
    if new and (check_migration is None or check_migration(notices, new, owner)):
        chat_titles.record_migration(chat_id, new)
        moved = notices.send_text(Origin(new), text, **kw)
        if moved.ids:
            host_config.log(f"{what[0]} {what[1]}: chat {chat_id} became {new}; sent there")
            report(report_what or what, str(chat_id), reason, sent_to=new, platform=channel_platform(notices))
            return replace(moved, reason=reason, moved_to=new, asked=str(chat_id))
        if moved.failure:
            reason = moved.failure.reason
        else:
            # The migrated send may already have landed. Only a definite refusal can reroute the card.
            return replace(moved, asked=str(chat_id))
    if alternate:
        fallback = Fallback(str(chat_id), gone.code, group_title)
        line = fallback_note(what, fallback)
        rerouted = alternate(with_note(text, line, kw.get("markdown")), **kw)
        if rerouted is not None:
            report(report_what or what, str(chat_id), reason, sent_to=rerouted.chat_id if rerouted.ids else None,
                   platform=channel_platform(notices))
            return replace(rerouted, asked=str(chat_id), fell_back=True)
    if not owner or str(owner) == str(chat_id):
        report(report_what or what, str(chat_id), reason, platform=channel_platform(notices))
        return replace(sent, ids=[], reason=reason, asked=str(chat_id))
    return send_fallback(notices, owner, text, what, Fallback(str(chat_id), gone.code, group_title), exact=exact,
                         trace_id=trace_id, report_what=report_what, raw_reason=reason, **kw)
