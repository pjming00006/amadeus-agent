"""Switch model ▸ on every agent answer: hand the current conversation to another profile through the transcript
store (docs/architecture/chat-channels.md "Protected transcripts"), for when the current model can't summarize it
(New + Summary asks the current model, so it fails at a usage limit).

Three neutral actions, each a (action, label, arg) button (owner_notice.CommandButton: command, label, token); the
chat adapter draws them (telegram_notices.CALLBACK_DATA) and the Lambda parses them (bridge_taps.REPLY_VERBS and
SWITCH_DATA). lib/chat/bridge_buttons.py ACTIONS routes the taps:
  MENU    "Switch model ▸": the tapped answer's buttons become menu(): one button per profile /new PROFILE takes
          (the catalog's profiles whose provider runs on this host), the current one marked, then "◂ Back"
  BACK    "◂ Back": the answer's buttons go back to the three reply buttons
  SWITCH  a profile's button (arg: its stable ID): bridge_handoff.run_switch_model, in the chat's turn lane like New +
          Summary, owner only. It reads this chat's current conversation from the store (turns(): its ok records,
          oldest first, whole turns, cut to CAP_TOKENS from the oldest), starts a new conversation on the picked
          profile with prompt() as its first turn, and that turn's reply is a normal agent answer. The old
          conversation is parked. Nothing to carry: refused. The new profile fails: the chat stays where it is.

Stdlib and host config only: no platform code (callback strings live in the adapter and the Lambda).
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from chat.notice_format import BUTTON, notice
from chat.owner_notice import CommandButton

MENU, BACK, SWITCH = "switch_menu", "switch_back", "switch_model"
STORE = Path("/srv/agent/transcripts")  # ra-transcript writes it (root:agent 0750, day files 0640)
CAP_TOKENS = 100_000  # tokens counted as chars / 4
CHARS_PER_TOKEN = 4
CURRENT = "▶ "  # the current profile's mark (docs/STYLE.md "Status marks inside a list")
ASK = "Summarize the conversation so far in a few lines, then wait for the owner's next message."


class Unreadable(Exception):
    """The transcript store couldn't be read (not: it has nothing for this conversation)."""


def profile_label(dest, current_id):
    """A profile's button label in the menu: its name, marked when it is the chat's current profile."""
    return f"{CURRENT}{dest.label}" if dest.ref.id == current_id else dest.label


def menu(registry, agents, current_id):
    """The menu's rows: one button per profile /new PROFILE takes (its provider runs here), in catalog order, then
    Back. Each a neutral CommandButton(label, SWITCH, profile ID)."""
    rows = [[CommandButton(profile_label(d, current_id), SWITCH, d.ref.id)]
            for d in registry.values() if d.agent in agents]
    return rows + [[CommandButton(BUTTON["back"], BACK, "")]]


def label_ok(label, dest):
    """The tapped label is the menu's own for that profile (marked or not: the current profile may have changed
    since the menu was drawn)."""
    return isinstance(label, str) and label in (dest.label, f"{CURRENT}{dest.label}")


def day_files(store, since):
    """The store's day files that may hold records from `since` (epoch s, or None: all), oldest first. The files are
    named by the owner's local date, so one day of margin covers any time zone."""
    try:
        names = sorted(p.name for p in store.iterdir() if p.suffix == ".jsonl")
    except FileNotFoundError:
        return []
    except OSError as e:
        raise Unreadable(type(e).__name__) from None
    first = None
    if since:
        first = (datetime.fromtimestamp(since, timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    return [store / n for n in names if first is None or n[:10] >= first]


def turns(chat_id, conv_id, *, since=None, store=None):
    """This chat's conversation conv_id from the store: [(owner message, reply)] of its ok chat records, oldest first.
    Only owner messages and delivered replies (no tool output: the store never has it)."""
    if not conv_id:
        return []
    found = []
    for path in day_files(store or STORE, since):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            continue  # pruned meanwhile
        except OSError as e:
            raise Unreadable(type(e).__name__) from None
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if (isinstance(r, dict) and r.get("chat_id") == str(chat_id) and r.get("conv_id") == conv_id
                    and r.get("kind") == "chat" and r.get("outcome") == "ok"):
                user, reply = r.get("user_text"), r.get("reply_text")
                if isinstance(user, str) and isinstance(reply, str) and (user or reply):
                    found.append((str(r.get("ts") or ""), len(found), user, reply))
    return [(user, reply) for _, _, user, reply in sorted(found)]


def fit(history, cap_tokens=None):
    """Whole turns, newest kept, within cap_tokens (default CAP_TOKENS; chars / 4): drops the oldest first.
    -> (kept, cut)"""
    cap_tokens = CAP_TOKENS if cap_tokens is None else cap_tokens
    kept, used = [], 0
    for user, reply in reversed(history):
        size = (len(user) + len(reply) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN
        if used + size > cap_tokens:
            break
        kept.append((user, reply))
        used += size
    kept.reverse()
    return kept, len(kept) < len(history)


def prompt(old_profile, history, cut):
    """The new conversation's first turn: where it comes from, what the history holds, the turns, then the ask."""
    lines = [f"[Handoff from {old_profile}] The owner switched this conversation to you from {old_profile}.",
             "The history below has the owner's messages and the replies only, no tool output"
             + (", and the oldest turns were cut to fit." if cut else "."),
             "\n=== Conversation so far (oldest first) ==="]
    for user, reply in history:
        if user:
            lines.append(f"--- Owner:\n{user}")
        if reply:
            lines.append(f"--- {old_profile}:\n{reply}")
    lines += ["=== End of conversation so far ===", "", ASK]
    return "\n".join(lines)


REASONS = {  # bridge_handoff.run_switch_model's reason -> the Reason line of its "Not switched" notice
    "not_owner": "only the owner can switch profiles",
    "catalog_unavailable": "the profile catalog is unreadable",
    "profile_unavailable": "the profile is unavailable",
    "transcripts_unreadable": "the conversation's transcripts are unreadable",
    "limited": "usage limit reached",
    "timeout": "it took too long",
    "provider_error": "provider error",
    "empty_reply": "the reply came back empty",
    "stopping": "the chat bridge restarted",
    "command_failed": "host error",
}


def failed(label, reason, detail=None, new_text=None):
    """The notice for a switch that didn't happen: the chat stays in its current conversation."""
    if reason == "no_records":
        return notice("❌ Nothing to carry over", ("Profile", label), new_text and f"Use {new_text} instead.")
    why = detail or REASONS.get(reason, "the switch failed")
    return notice("❌ Not switched", ("Profile", label), ("Reason", why),
                  "The chat stays in the current conversation.")


def switched(label, old_label, carried, cut):
    """The notice before the new profile's answer."""
    turns_line = f"{carried} turn{'s' if carried != 1 else ''}" + (" (oldest cut to fit)" if cut else "")
    return notice("🔀 Switched profile", ("Profile", label), ("From", old_label), ("Carried", turns_line),
                  "Reply to an old message to go back to it.")
