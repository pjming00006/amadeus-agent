"""Idle-conversation notice for the chat bridge (lib/telegram_bridge.py, Bridge.idle_tick).

A conversation's every turn re-reads all of its context, and after a long pause the provider's
prompt cache has expired, so a new topic sent into an old conversation costs the most. When the
chat's current conversation has had no new owner message for chat_idle_notice_minutes (agent_settings,
default 30, 0 = off) after the agent's last reply, the bridge sends ONE silent message per idle
period ("💤 Conversation idle", idle 35 min, context ~170k tokens, last reply $0.62) with a "New Conversation" button
(chat:idlenew:<at>, same as /new <same agent> <same account>).

Skipped: no session yet, a turn running or waiting for that chat, or the last turn's context
under MIN_CONTEXT_TOKENS. The numbers come from the last turn's "metrics" (provider_chat, see
lib/tracing.py); unknown ones are left out. State in the chat (survives a restart):
  last_reply (conversation)   epoch of the agent's last reply; a new one starts a new idle period
  ctx (conversation)          {"tokens", "cost"} of the last turn
  idle (chat)                 {"at", "conv", "reply"}: the notice sent for that conversation's
                              last_reply; a tap is current only while all three still match
  owner_sent (chat)           the owner's latest chat message (ms): no notice is due after it until
                              the next answered reply, and a tap after it is out of date
"""

import host_config  # same directory
from telegram_format import BUTTON as BUTTONS, notice  # same directory

DEFAULT_MINUTES = 30
MIN_CONTEXT_TOKENS = 50_000
START_GRACE = 90  # s after the bridge starts: a message that woke the host arrives first
BUTTON = BUTTONS["new_conversation"]


def minutes(cfg=None):
    """agent_settings.chat_idle_notice_minutes (0 = off; default DEFAULT_MINUTES)."""
    return host_config.chat_idle_notice_minutes(cfg)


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
    the bridge takes it, lib/conversations.py). Covers messages that got no answered reply: one
    that hit the usage limit, or ended early (a file that couldn't be read, an unavailable agent)."""
    return (chat.get("owner_sent") or 0) > float(t or 0) * 1000


def due(chat, t, limit_minutes):
    """The notice text when the chat's current conversation is due one, else None."""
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
    return notice("💤 Conversation idle", ("Idle", f"{int(idle // 60)} min"),
                  ("Context", f"~{round(tokens / 1000)}k tokens" if tokens else None),
                  ("Last reply", f"${cost:.2f}" if cost else None),
                  "The next message re-reads all of it: reply to keep going, or start fresh.")


def mark(chat, t):
    """Record the notice (one per idle period). -> the button's callback_data."""
    chat["idle"] = {"at": t, "conv": chat.get("conv_id"), "reply": chat.get("last_reply")}
    return f"chat:idlenew:{t}"


def tap_current(chat, token, busy):
    """A "New conversation" tap still matches the chat: same notice, same conversation, no reply
    since, no owner message since (even an unanswered one), nothing running or waiting, no /new since."""
    sent = (chat or {}).get("idle") or {}
    return bool(sent and not busy and str(sent.get("at")) == str(token)
                and sent.get("conv") == chat.get("conv_id") and sent.get("reply") == chat.get("last_reply")
                and not owner_wrote_since(chat, sent.get("at"))
                and (chat.get("new_at") or 0) <= (sent.get("at") or 0) * 1000)
