"""Idle and context-size notices for the Telegram bridge.

A conversation's every turn re-reads all of its context, and after a long pause the provider's
prompt cache has expired, so a new topic sent into an old conversation costs the most. When the
chat's current conversation has had no new owner message for chat_idle_notice_minutes (agent_settings,
default 30, 0 = off) after the agent's last reply, the bridge shows ONE notice per idle period with a
"New Conversation" button (chat:idlenew:<token>, same as /new).
Size nudges use the same delivery and state immediately after a reply crosses a new threshold.
Both notices offer "New + Summary" (chat:idlesummary:<token>).

The notice must not ring the owner's phone, and a new message does even when silent (banner, badge). So it
is attached to the agent's last reply instead: that message (conversations "reply_msg") gets an idle line
appended ("💤 Idle 35 min · context ~170k · last reply $0.62", line()) and the button, by editMessageText,
which notifies nobody. Only when that can't be done (no known message, the reply is older than EDIT_MAX,
the text would get too long, or Telegram refuses the edit) is it a silent new message ("💤 Conversation
idle" card, due()). The Lambda accepts the button under either (handler.chat_button_ok). Once the notice
is out of date (a reply, an owner message, /new), the next idle_tick removes the edited reply's button
(stale_edit; the idle line stays); a tap before that is refused as out of date anyway.

Skipped: no session yet, a turn running or waiting for that chat, or the last turn's context
under MIN_CONTEXT_TOKENS. The numbers come from the last turn's "metrics" (provider_chat, see
lib/tracing/tracing.py); unknown ones are left out. State in the chat (survives a restart):
  last_reply (conversation)   epoch of the agent's last reply; a new one starts a new idle period
  ctx (conversation)          {"tokens", "cost"} of the last turn
  reply_msg (chat)            the last reply's last part as sent (lib/chat/conversations.py reply_sent)
  idle (chat)                 {"at", "conv", "reply"(, "msg")}: the notice shown for that conversation's
                              last_reply (msg: the reply it was attached to); a tap is current only while
                              at, conv and reply still match
  context_nudge (conversation)  last threshold reached by a size notice
  owner_sent (chat)           the owner's latest chat message (ms): no notice is due after it until
                              the next answered reply, and a tap after it is out of date
"""

import html
import secrets
import time

import host_config
from chat import owner_notice
from chat.notice_format import BUTTON as BUTTONS, notice
from chat.telegram_format import size
from tracing import tracing

MIN_CONTEXT_TOKENS = 50_000
CONTEXT_LINE_TOKENS = 80_000
NUDGE_STEP_TOKENS = 80_000
START_GRACE = 90  # s after the bridge starts: a message that woke the host arrives first
BUTTON = BUTTONS["new_conversation"]
EDIT_MAX = 48 * 3600  # s: older replies get the silent new message instead of an edit
TEXT_MAX = 4096  # Telegram's limit for an edited text (UTF-16 units)


def minutes(cfg=None):
    """agent_settings.chat_idle_notice_minutes (0 = off; default 30)."""
    return host_config.chat_idle_notice_minutes(cfg)


def nudge_tokens(cfg=None):
    return host_config.nonnegative_setting("chat_context_nudge_tokens", 120_000, cfg)


def context_of(metrics):
    """{"tokens", "cost"} from a turn's metrics (either may be None). tokens ~ the prompt size of
    one model call: input + cache reads + cache writes, divided by the turn's model calls
    (num_turns). Without num_turns (Codex: its usage sums every model call of the turn, so one
    tool-heavy turn would look huge) the size is unknown. Codex reports cached tokens as part of
    input_tokens (claude doesn't), so cache reads are only added when they're larger than input."""
    m = metrics if isinstance(metrics, dict) else {}
    u = m.get("usage") if isinstance(m.get("usage"), dict) else {}

    def num(v):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else 0

    inp, read, write = num(u.get("input_tokens")), num(u.get("cache_read_input_tokens")), \
        num(u.get("cache_creation_input_tokens"))
    total = inp + write + (read if read > inp else 0)
    calls = m.get("num_turns")
    calls = calls if isinstance(calls, int) and not isinstance(calls, bool) and calls > 0 else None
    cost = m.get("total_cost_usd")
    return {"tokens": int(total / calls) if total and calls else None,
            "cost": round(cost, 2) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None}


def owner_wrote_since(chat, t):
    """The owner sent a chat message after epoch t (owner_sent: its SentTimestamp in ms, set when
    the bridge takes it, lib/chat/conversations.py). Covers messages that got no answered reply: one
    that hit the usage limit, or ended early (a file that couldn't be read, an unavailable agent)."""
    return (chat.get("owner_sent") or 0) > float(t or 0) * 1000


def idle_info(chat, t, limit_minutes):
    """{"minutes", "tokens", "cost"} when the chat's current conversation is due a notice, else None."""
    if not limit_minutes or not chat.get("session") or not chat.get("last_reply"):
        return None
    if owner_wrote_since(chat, chat["last_reply"]):
        return None  # the owner wrote since the last reply: not idle (the next answer starts a period)
    idle = t - int(chat["last_reply"])
    if idle < limit_minutes * 60:
        return None
    sent = chat.get("idle") or {}
    if sent.get("conv") == chat.get("conv_id") and sent.get("reply") == chat["last_reply"]:
        return None  # one per idle period
    ctx = chat.get("ctx") or {}
    tokens, cost = ctx.get("tokens"), ctx.get("cost")
    if tokens is not None and tokens < MIN_CONTEXT_TOKENS:
        return None
    return {"minutes": int(idle // 60), "tokens": tokens, "cost": cost}


def nudge_threshold(chat, limit):
    """New threshold reached, including any steps passed in a single reply. Compaction keeps the watermark."""
    tokens = (chat.get("ctx") or {}).get("tokens")
    if not limit or tokens is None or tokens < limit:
        return None
    threshold = limit + (tokens - limit) // NUDGE_STEP_TOKENS * NUDGE_STEP_TOKENS
    return threshold if threshold > (chat.get("context_nudge") or 0) else None


def context_line(ctx):
    tokens = (ctx or {}).get("tokens")
    return f"[Context: ~{round(tokens / 1000)}K tokens per call]\n" if tokens and tokens >= CONTEXT_LINE_TOKENS else ""


def card(info):
    """The silent new message (the fallback): a system notice."""
    tokens, cost = info.get("tokens"), info.get("cost")
    idle = info.get("minutes")
    return notice("💤 Conversation idle" if idle is not None else "💬 Long conversation",
                  ("Idle", f"{idle} min" if idle is not None else None),
                  ("Context", f"~{round(tokens / 1000)}k tokens" if tokens else None),
                  ("Last reply", f"${cost:.2f}" if cost else None),
                  "The next message re-reads all of it: reply to keep going, or start fresh.")


def due(chat, t, limit_minutes):
    """The fallback card's text when the chat's current conversation is due a notice, else None."""
    info = idle_info(chat, t, limit_minutes)
    return card(info) if info else None


def line(info):
    """The idle line appended to the last reply: "💤 Idle 35 min · context ~170k · last reply $0.62"."""
    tokens, cost = info.get("tokens"), info.get("cost")
    idle = info.get("minutes")
    if idle is None:
        return f"💬 Long conversation · context ~{round(tokens / 1000)}k tokens per call"
    return " · ".join(x for x in (f"💤 Idle {idle} min",
                                  f"context ~{round(tokens / 1000)}k" if tokens else None,
                                  f"last reply ${cost:.2f}" if cost else None) if x)


def edit_target(chat, info, t):
    """Where the notice goes: (message_id, new text, html) to append line(info) to the last reply, or
    (None, None, reason) for the silent new message: no_message (unknown, another conversation or an
    older reply), too_old (over EDIT_MAX), too_long."""
    rm = chat.get("reply_msg") or {}
    if not (rm.get("id") and isinstance(rm.get("text"), str) and rm.get("conv") == chat.get("conv_id")
            and rm.get("reply") == chat.get("last_reply")):
        return None, None, "no_message"
    if t - float(rm["reply"]) > EDIT_MAX:
        return None, None, "too_old"
    extra = line(info)
    text = f"{rm['text']}\n\n{html.escape(extra, quote=False) if rm.get('html') else extra}"
    if size(text) > TEXT_MAX:
        return None, None, "too_long"
    return rm["id"], text, bool(rm.get("html"))


def mark(chat, t, msg=None, token=None):
    """Record the notice before publishing its buttons. Old idle notices use their timestamp as the token."""
    chat["idle"] = {"at": t, "conv": chat.get("conv_id"), "reply": chat.get("last_reply")}
    if token:
        chat["idle"]["token"] = token
    if msg:
        chat["idle"]["msg"] = msg
    return str(token or t)


def buttons(token):
    return [(BUTTON, f"chat:idlenew:{token}"), (BUTTONS["new_summary"], f"chat:idlesummary:{token}")]


def stale_edit(chat):
    """The reply an out-of-date notice was attached to (a reply, an owner message or /new since): its
    message_id, once (dropped from the state), so the bridge removes its button. Else None."""
    sent = chat.get("idle") or {}
    if not sent.get("msg"):
        return None
    return None if tap_current(chat, sent.get("token", sent.get("at")), False) else sent.pop("msg")


def tap_current(chat, token, busy):
    """A "New conversation" tap still matches the chat: same notice, same conversation, no reply
    since, no owner message since (even an unanswered one), nothing running or waiting, no /new since."""
    sent = (chat or {}).get("idle") or {}
    return bool(sent and token and not busy and str(sent.get("token", sent.get("at"))) == str(token)
                and sent.get("conv") == chat.get("conv_id") and sent.get("reply") == chat.get("last_reply")
                and not owner_wrote_since(chat, sent.get("reply"))
                and (chat.get("new_at") or 0) <= (sent.get("at") or 0) * 1000)


def show(notices, state, key, lock, save, chat_id, info, target, token, trace_id, threshold=None):
    """Edit the reply or send a silent card. Record only delivery metadata."""
    mid, text, how = target
    action = "chat.context_nudge" if threshold is not None else "chat.idle_notice"
    meta = {"tokens": info["tokens"], "threshold": threshold} if threshold is not None else {}
    keyboard = buttons(token)
    if mid and notices.edit_text(owner_notice.Origin(chat_id), mid, text, html=how, buttons=keyboard):
        if threshold is not None:  # /new can run while Telegram handles a worker's edit
            with lock:
                current = tap_current(state.get(key) or {}, token, False)
            if not current:
                notices.edit_buttons(owner_notice.Origin(chat_id), mid)
        tracing.write_action("bridge", action, "ok", None, trace_id, mode="edit", **meta)
        return True
    if mid:
        with lock:
            sent = (state.get(key) or {}).get("idle") or {}
            if str(sent.get("token", sent.get("at"))) == token and sent.get("msg") == mid:
                sent.pop("msg")
                save(state)
    ids = notices.send_text(owner_notice.Origin(chat_id), card(info), buttons=keyboard, silent=True).ids
    ok = ids is None or bool(ids)
    tracing.write_action("bridge", action, "ok" if ok else "error", "edit_failed" if mid else how,
                         trace_id, mode="send", **meta)
    return ok


def nudge(notices, state, key, turn, save, chat_id, conv, trace_id):
    """Check the just-sent reply and share the idle notice's delivery path."""
    limit = nudge_tokens()
    with turn.lock:
        chat = state.get(key) or {}
        if chat.get("conv_id") != conv or not chat.get("session") or owner_wrote_since(chat, chat.get("last_reply")):
            return
        threshold = nudge_threshold(chat, limit)
        if threshold is None:
            return
        t, info = time.time(), dict(chat["ctx"])
        target = edit_target(chat, info, t)
        stale = stale_edit(chat)
        previous = chat.get("context_nudge")
        token = mark(chat, t, target[0], secrets.token_hex(8))
        turn.nudge_token = token
        chat["context_nudge"] = threshold
        save(state)
    if stale:
        notices.edit_buttons(owner_notice.Origin(chat_id), stale)
    if not show(notices, state, key, turn.lock, save, chat_id, info, target, token, trace_id, threshold):
        with turn.lock:
            conv_state = chat if chat.get("conv_id") == conv else (chat.get("convs") or {}).get(conv)
            if conv_state is not None and conv_state.get("context_nudge") == threshold:
                if previous is None:
                    conv_state.pop("context_nudge")
                else:
                    conv_state["context_nudge"] = previous
                save(state)


SUMMARY_FAILED = {  # Controls.run_idle_summary's reason -> the Reason line of its failure notice
    "summary_timeout": "the summary timed out",
    "limited": "usage limit reached",
    "provider_error": "provider error",
    "empty_summary": "the summary came back empty",
    "out_of_date": "out of date, a newer message came first",
    "superseded": "a newer message or /new came first",
    "timeout": "it waited too long behind earlier messages",
    "profile_unavailable": "the profile is unavailable",
    "stopping": "the chat bridge restarted",
    "command_failed": "host error",
}


def summary_failed(reason):
    """The notice for a New + Summary tap that didn't start a new conversation."""
    return notice("❌ No new conversation", ("Reason", SUMMARY_FAILED.get(reason, "the summary failed")),
                  "The chat stays in the current conversation.")
