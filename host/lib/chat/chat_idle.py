"""Idle-conversation notice for the chat bridge (lib/chat/telegram_bridge.py, Bridge.idle_tick).

A conversation's every turn re-reads all of its context, and after a long pause the provider's
prompt cache has expired, so a new topic sent into an old conversation costs the most. When the
chat's current conversation has had no new owner message for chat_idle_notice_minutes (agent_settings,
default 30, 0 = off) after the agent's last reply, the bridge shows ONE notice per idle period with a
"New Conversation" button (chat:idlenew:<at>, same as /new <same agent> <same account>).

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
  owner_sent (chat)           the owner's latest chat message (ms): no notice is due after it until
                              the next answered reply, and a tap after it is out of date
"""

import host_config  # same directory
import html
from chat.telegram_format import BUTTON as BUTTONS, notice, size

DEFAULT_MINUTES = 30
MIN_CONTEXT_TOKENS = 50_000
START_GRACE = 90  # s after the bridge starts: a message that woke the host arrives first
BUTTON = BUTTONS["new_conversation"]
EDIT_MAX = 48 * 3600  # s: older replies get the silent new message instead of an edit
TEXT_MAX = 4096  # Telegram's limit for an edited text (UTF-16 units)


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


def card(info):
    """The silent new message (the fallback): a system notice."""
    tokens, cost = info.get("tokens"), info.get("cost")
    return notice("💤 Conversation idle", ("Idle", f"{info['minutes']} min"),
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
    return " · ".join(x for x in (f"💤 Idle {info['minutes']} min",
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


def mark(chat, t, msg=None):
    """Record the notice (one per idle period); msg: the reply it was attached to. -> the button's callback_data."""
    chat["idle"] = {"at": t, "conv": chat.get("conv_id"), "reply": chat.get("last_reply")}
    if msg:
        chat["idle"]["msg"] = msg
    return f"chat:idlenew:{t}"


def stale_edit(chat):
    """The reply an out-of-date notice was attached to (a reply, an owner message or /new since): its
    message_id, once (dropped from the state), so the bridge removes its button. Else None."""
    sent = chat.get("idle") or {}
    if not sent.get("msg"):
        return None
    current = (sent.get("conv") == chat.get("conv_id") and sent.get("reply") == chat.get("last_reply")
               and not owner_wrote_since(chat, sent.get("at"))
               and (chat.get("new_at") or 0) <= (sent.get("at") or 0) * 1000)
    return None if current else sent.pop("msg")


def tap_current(chat, token, busy):
    """A "New conversation" tap still matches the chat: same notice, same conversation, no reply
    since, no owner message since (even an unanswered one), nothing running or waiting, no /new since."""
    sent = (chat or {}).get("idle") or {}
    return bool(sent and not busy and str(sent.get("at")) == str(token)
                and sent.get("conv") == chat.get("conv_id") and sent.get("reply") == chat.get("last_reply")
                and not owner_wrote_since(chat, sent.get("at"))
                and (chat.get("new_at") or 0) <= (sent.get("at") or 0) * 1000)
