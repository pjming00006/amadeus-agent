"""Idle and context-size notices for the Telegram bridge.

A conversation's every turn re-reads all of its context, and after a long pause the provider's
prompt cache has expired, so a new topic sent into an old conversation costs the most. When the
chat's current conversation has had no new owner message for chat_idle_notice_minutes (agent_settings,
default 30, 0 = off) after the agent's last reply, the bridge shows ONE notice per idle period.
Size nudges use the same delivery and state immediately after a reply crosses a new threshold: past the
conversation's compaction point + 25% (nudge_tokens), so they only fire when compaction isn't working.

The notices have no buttons of their own: every agent answer already carries the stateless "New Conversation" and
"New + Summary" pair on its last part (lib/chat/bridge_buttons.py reply_buttons(); a tap acts on the chat as it is
when the bridge handles it). The notice must not ring the owner's phone, and a new message does even when silent
(banner, badge). So it is attached to the agent's last reply instead: that message (conversations "reply_msg") gets
an idle line appended ("💤 Idle 35 min · context ~170k · last reply $0.62", line()) by editMessageText, which
notifies nobody; the edit sends the same pair again, so the reply keeps it (a reply saved without the pair, such as
an error reply, gets the line and no buttons). Only when that can't be done (no known message, the reply is older
than EDIT_MAX, the text would get too long, or Telegram refuses the edit) is it a silent new message ("💤
Conversation idle" card, due()) with the same pair.

Skipped: no session yet, a turn running or waiting for that chat, or the last turn's context
under MIN_CONTEXT_TOKENS. The numbers come from the last turn's "metrics" (provider_chat, see
lib/tracing/tracing.py); unknown ones are left out. State in the chat (survives a restart):
  last_reply (conversation)   epoch of the agent's last reply; a new one starts a new idle period
  ctx (conversation)          {"tokens", "cost", "window", "compact_at"} of the last turn (context_of)
  reply_msg (chat)            the last reply's last part as sent (lib/chat/conversations.py reply_sent)
  idle (chat)                 {"at", "conv", "reply"}: the notice shown for that conversation's last_reply
  context_nudge (conversation)  last threshold reached by a size notice
  owner_sent (chat)           the owner's latest chat message (ms): no notice is due after it until
                              the next answered reply
"""

import html
import time

import host_config
from chat import owner_notice
from chat.notice_format import notice
from chat.telegram_format import size
from tracing import tracing

MIN_CONTEXT_TOKENS = 50_000
CONTEXT_LINE_TOKENS = 80_000
NUDGE_STEP_TOKENS = 80_000
START_GRACE = 90  # s after the bridge starts: a message that woke the host arrives first
EDIT_MAX = 48 * 3600  # s: older replies get the silent new message instead of an edit
TEXT_MAX = 4096  # Telegram's limit for an edited text (UTF-16 units)


def minutes(cfg=None):
    """agent_settings.chat_idle_notice_minutes (0 = off; default 30)."""
    return host_config.chat_idle_notice_minutes(cfg)


def nudge_tokens(ctx=None):
    """The context size past which the size nudge fires: the conversation's compaction point (the one its last
    turn launched with, else min(default setting, 2/3 of its window)) + 25%, i.e. compaction evidently isn't
    working. The old fixed threshold, agent_settings.chat_context_nudge_tokens, is ignored."""
    import model_capabilities  # not at import: model_capabilities -> chat_turn -> this module

    ctx = ctx if isinstance(ctx, dict) else {}
    point = ctx.get("compact_at")
    if not (type(point) is int and point > 0):
        point = model_capabilities.compact_at(model_capabilities.COMPACT_DEFAULT, ctx.get("window"))
    return model_capabilities.nudge_at(point)


def context_of(metrics):
    """{"tokens", "cost", "window", "compact_at"} from a turn's metrics (any may be None). tokens ~ the prompt size
    of one model call: the last call's input when the provider reports it (context_tokens: Codex, from its
    rollout), else input + cache reads + cache writes, divided by the turn's model calls (num_turns). Without
    either (Codex's usage sums every model call of the turn, so one tool-heavy turn would look huge) the size is
    unknown. Codex reports cached tokens as part of input_tokens (claude doesn't), so cache reads are only added
    when they're larger than input. window: the context window the CLI used; compact_at: the chat compaction point
    the turn launched with (lib/model_capabilities.py)."""
    m = metrics if isinstance(metrics, dict) else {}
    u = m.get("usage") if isinstance(m.get("usage"), dict) else {}

    def num(v):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else 0

    def count(v):
        return v if type(v) is int and v > 0 else None

    inp, read, write = num(u.get("input_tokens")), num(u.get("cache_read_input_tokens")), \
        num(u.get("cache_creation_input_tokens"))
    total = inp + write + (read if read > inp else 0)
    calls = m.get("num_turns")
    calls = calls if isinstance(calls, int) and not isinstance(calls, bool) and calls > 0 else None
    cost = m.get("total_cost_usd")
    tokens = count(m.get("context_tokens"))
    out = {"tokens": tokens or (int(total / calls) if total and calls else None),
           "cost": round(cost, 2) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None}
    for key, field in (("window", "context_window"), ("compact_at", "compact_at_tokens")):
        if count(m.get(field)):
            out[key] = m[field]
    return out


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
    """Where the notice goes: (message_id, new text, html, buttons) to append line(info) to the last reply, or
    (None, None, reason, True) for the silent new message: no_message (unknown, another conversation or an
    older reply), too_old (over EDIT_MAX), too_long. buttons: the reply carries the answer's button pair (saved with
    it in reply_msg), so the edit sends it again; an error reply, another channel's answer or one saved before the
    pair existed has none, and the edit adds none."""
    rm = chat.get("reply_msg") or {}
    if not (rm.get("id") and isinstance(rm.get("text"), str) and rm.get("conv") == chat.get("conv_id")
            and rm.get("reply") == chat.get("last_reply")):
        return None, None, "no_message", True
    if t - float(rm["reply"]) > EDIT_MAX:
        return None, None, "too_old", True
    extra = line(info)
    text = f"{rm['text']}\n\n{html.escape(extra, quote=False) if rm.get('html') else extra}"
    if size(text) > TEXT_MAX:
        return None, None, "too_long", True
    return rm["id"], text, bool(rm.get("html")), rm.get("buttons") is True


def mark(chat, t):
    """Record the notice for the conversation's last reply: one per idle period."""
    chat["idle"] = {"at": t, "conv": chat.get("conv_id"), "reply": chat.get("last_reply")}


def show(notices, chat_id, info, target, trace_id, threshold=None):
    """Edit the reply (keeping its button pair, when it has one) or send a silent card with the pair. Record only
    delivery metadata."""
    mid, text, how, has_pair = target
    action = "chat.context_nudge" if threshold is not None else "chat.idle_notice"
    meta = {"tokens": info["tokens"], "threshold": threshold} if threshold is not None else {}
    from chat import bridge_buttons  # not at import: bridge_buttons -> devjobs -> chat_turn -> this module

    keyboard = bridge_buttons.reply_buttons()
    if mid and notices.edit_text(owner_notice.Origin(chat_id), mid, text, html=how,
                                 buttons=keyboard if has_pair else None):
        tracing.write_action("bridge", action, "ok", None, trace_id, mode="edit", **meta)
        return True
    ids = notices.send_text(owner_notice.Origin(chat_id), card(info), buttons=keyboard, silent=True).ids
    ok = ids is None or bool(ids)
    tracing.write_action("bridge", action, "ok" if ok else "error", "edit_failed" if mid else how,
                         trace_id, mode="send", **meta)
    return ok


def nudge(notices, state, key, turn, save, chat_id, conv, trace_id):
    """Check the just-sent reply and share the idle notice's delivery path."""
    with turn.lock:
        chat = state.get(key) or {}
        if chat.get("conv_id") != conv or not chat.get("session") or owner_wrote_since(chat, chat.get("last_reply")):
            return
        threshold = nudge_threshold(chat, nudge_tokens(chat.get("ctx")))
        if threshold is None:
            return
        t, info = time.time(), dict(chat["ctx"])
        target = edit_target(chat, info, t)
        previous = chat.get("context_nudge")
        mark(chat, t)
        chat["context_nudge"] = threshold
        save(state)
    if not show(notices, chat_id, info, target, trace_id, threshold):
        with turn.lock:
            conv_state = chat if chat.get("conv_id") == conv else (chat.get("convs") or {}).get(conv)
            if conv_state is not None and conv_state.get("context_nudge") == threshold:
                if previous is None:
                    conv_state.pop("context_nudge")
                else:
                    conv_state["context_nudge"] = previous
                save(state)


SUMMARY_FAILED = {  # Controls.run_new_summary's reason -> the Reason line of its failure notice
    "summary_timeout": "the summary timed out",
    "limited": "usage limit reached",
    "provider_error": "provider error",
    "empty_summary": "the summary came back empty",
    "profile_unavailable": "the profile is unavailable",
    "stopping": "the chat bridge restarted",
    "command_failed": "host error",
}


def summary_failed(reason):
    """The notice for a New + Summary tap that didn't start a new conversation."""
    if reason == "no_session":
        return notice("❌ Nothing to summarize")
    return notice("❌ No new conversation", ("Reason", SUMMARY_FAILED.get(reason, "the summary failed")),
                  "The chat stays in the current conversation.")
