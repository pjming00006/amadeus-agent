"""Switch model ▸ on every agent answer: hand the current conversation to another profile through the transcript
store (docs/architecture/chat-channels.md "Protected transcripts"), for when the current model can't go on (New +
Summary asks the current model, so it fails at a usage limit).

Three neutral actions, each a (action, label, arg) button (owner_notice.CommandButton: command, label, token); the
chat adapter draws them (telegram_notices.CALLBACK_DATA) and the Lambda parses them (bridge_taps.REPLY_VERBS and
SWITCH_DATA). lib/chat/bridge_buttons.py ACTIONS routes the taps:
  MENU    "Switch model ▸": the tapped answer's buttons become menu(): one button per profile /new PROFILE takes
          (the catalog's profiles whose provider runs on this host), the current one marked, then "◂ Back"
  BACK    "◂ Back": the answer's buttons go back to the three reply buttons
  SWITCH  a profile's button (arg: its stable ID): bridge_handoff.run_switch_model, in the chat's turn lane like New +
          Summary, owner only. Lazy (owner decision 2026-12-15): the tap runs no provider. It counts the turns it
          would carry (turns(): nothing to carry is refused), parks the conversation and starts a new one on the
          picked profile with no session and a handoff pointer (pointer()). The owner's next message in it carries
          the history (lib/chat/turn_core.py chat_turn: carry(), with_handoff()) in a normal turn with tools. A
          switch that worked closes the menu like BACK; a refused one leaves it open for another pick.

The pointer, conversation key "handoff" (lib/chat/conversations.py CONV_KEYS):
  {"from": [conv_id, ...], "since": epoch s, "label": the profile it was switched from, "pending": True}
"from" is every conversation the history comes from, oldest first: the switched-from conversation's own "from" plus
its conv_id, so A -> B -> C carries A's and B's turns under one cap. "since" is the oldest of their starts (which day
files to read). "pending" goes once a turn that carried the history isn't an error (done()); "from" stays for a later
switch.

The cap is the owner's handoff_history_tokens setting (cap_setting(); default CAP_TOKENS, 100K tokens counted as
chars / 4), read each time the history is cut: at the tap that counts the turns and at the turn that carries them.

Stdlib and host config only: no platform code (callback strings live in the adapter and the Lambda).
"""

import json
from collections import deque
from itertools import count
from datetime import datetime, timedelta, timezone
from pathlib import Path

import host_config
from chat.chat_quotes import quote_line
from chat.notice_format import BUTTON, notice
from chat.owner_notice import CommandButton

MENU, BACK, SWITCH = "switch_menu", "switch_back", "switch_model"
STORE = Path("/srv/agent/transcripts")  # ra-transcript writes it (root:agent 0750, day files 0640)
CAP_SETTING = "handoff_history_tokens"
CAP_TOKENS = 100_000  # the setting's default (= ra_common/user_settings.py); tokens counted as chars / 4
CHARS_PER_TOKEN = 4
CURRENT = "▶ "  # the current profile's mark (docs/STYLE.md "Status marks inside a list")
UNREADABLE = ("⚠️ The history from {label} couldn't be read, so this answer is without it; your next message tries"
              " again.")


class Unreadable(Exception):
    """The transcript store couldn't be read (not: it has nothing for this conversation)."""


def cap_setting():
    """The owner's handoff_history_tokens (runtime settings), or CAP_TOKENS when the store can't be read or the value
    isn't a positive int."""
    value = host_config.operational_limit(CAP_SETTING, CAP_TOKENS)
    return value if type(value) is int and value > 0 else CAP_TOKENS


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


def day_files(store, since, must_exist=False):
    """The store's day files that may hold records from `since` (epoch s, or None: all), oldest first. The files are
    named by the owner's local date, so one day of margin covers any time zone. must_exist: a missing store is
    Unreadable, not empty (a pending handoff counted turns there)."""
    try:
        names = sorted(p.name for p in store.iterdir() if p.suffix == ".jsonl")
    except FileNotFoundError:
        if must_exist:
            raise Unreadable("FileNotFoundError") from None
        return []
    except OSError as e:
        raise Unreadable(type(e).__name__) from None
    first = None
    if since:
        first = (datetime.fromtimestamp(since, timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    return [store / n for n in names if first is None or n[:10] >= first]


def turns(chat_id, conv_ids, *, since=None, label="", store=None, cap_tokens=None, must_exist=False):
    """The turns of this chat's conversations conv_ids from the store, cut to fit: ([(owner message, reply, profile
    ID)], cut) of their ok chat records, oldest first. Only owner messages and delivered replies (no tool output: the
    store never has it; a turn that carried a history recorded only the owner's message). Whole turns whose rendered
    block (block(), with the heading for `label`) fits cap_tokens (default: cap_setting(), read now; chars / 4),
    newest kept: only those are held while the day files are read line by line (physical lines: a U+2028 in a
    message is part of it), so memory stays within the cap."""
    cap = (cap_setting() if cap_tokens is None else cap_tokens) * CHARS_PER_TOKEN - len(heading(label, True)) - 2
    wanted = {c for c in conv_ids or () if c}
    if not wanted:
        return [], False
    kept, used, cut, seq = deque(), 0, False, count()
    for path in day_files(store or STORE, since, must_exist):
        try:
            f = open(path, encoding="utf-8", errors="replace", newline="\n")
        except FileNotFoundError:
            continue  # pruned meanwhile
        except OSError as e:
            raise Unreadable(type(e).__name__) from None
        with f:
            try:
                for line in f:
                    found = record_turn(line, str(chat_id), wanted)
                    if found is None:
                        continue
                    ts, user, reply, profile = found
                    size = len(rendered(user, reply, profile, label))
                    kept.append((ts, next(seq), user, reply, profile, size))
                    used += size
                    while used > cap and kept:
                        used -= kept.popleft()[5]
                        cut = True
            except OSError as e:
                raise Unreadable(type(e).__name__) from None
    return [(user, reply, profile) for _, _, user, reply, profile, _ in sorted(kept)], cut


def record_turn(line, chat_id, conv_ids):
    """One store line -> (ts, owner message, reply, profile ID) if it is an ok chat record of one of conv_ids, else
    None."""
    if not any(c in line for c in conv_ids):  # most lines are other conversations': skip them before parsing
        return None
    try:
        r = json.loads(line)
    except ValueError:
        return None
    if not (isinstance(r, dict) and r.get("chat_id") == chat_id and r.get("conv_id") in conv_ids
            and r.get("kind") == "chat" and r.get("outcome") == "ok"):
        return None
    user, reply = r.get("user_text"), r.get("reply_text")
    if not (isinstance(user, str) and isinstance(reply, str) and (user or reply)):
        return None
    return str(r.get("ts") or ""), user, reply, str(r.get("profile_id") or "")


def pointer(old, label, t):
    """The new conversation's handoff pointer, from the switched-from conversation `old` (its own pointer, conv_id
    and start) and its profile's name; t: now (epoch s), for a conversation with no start."""
    prev = old.get("handoff") if isinstance(old.get("handoff"), dict) else {}
    starts = [x for x in (prev.get("since"), old.get("created")) if isinstance(x, (int, float))]
    return {"from": [*(prev.get("from") or []), old.get("conv_id")], "since": min(starts, default=t),
            "label": label, "pending": True}


def pending(chat):
    """The conversation's handoff pointer while its history waits for the owner's next message, else None."""
    h = chat.get("handoff")
    return h if isinstance(h, dict) and h.get("pending") and h.get("from") else None


def done(handoff):
    """The pointer once a turn carried its history: no longer pending ("from" stays for a later switch)."""
    return {k: v for k, v in handoff.items() if k != "pending"}


def carry(chat_id, handoff, label, store=None):
    """The history a pending pointer carries, cut to the owner's handoff_history_tokens read now -> (history, cut);
    raises Unreadable, also for a missing store."""
    return turns(chat_id, handoff.get("from"), since=handoff.get("since"), label=label, store=store,
                 cap_tokens=cap_setting(), must_exist=True)


def at_turn(chat_id, handoff, store=None):
    """A turn in a conversation whose pointer is pending (pending()): -> (wrap, note, carried). wrap(text) quotes the
    history before the text (with_handoff); note: the one-line notice the answer starts with when the store is
    unreadable (the turn runs without the history and the pointer stays pending); carried: the history was read, so
    a turn that isn't an error clears pending (done())."""
    if not handoff:
        return (lambda text: text), None, False
    label = handoff.get("label") or "the previous profile"
    try:
        history, cut = carry(chat_id, handoff, label, store)
    except Unreadable:
        return (lambda text: text), UNREADABLE.format(label=label), False
    return (lambda text: with_handoff(text, label, history, cut)), None, True


def with_noted(note, text):
    """The answer with the unreadable-history notice (at_turn) as its first line."""
    return f"{note}\n\n{text}" if note else text


def with_noted_last(note, text):
    """A notice with the unreadable-history notice as its last line, so its title stays the first line (the
    usage-limit notice: lib/chat/turn_core.limit_notice)."""
    return f"{text}\n\n{note}" if note else text


def heading(label, cut):
    """The carried history's first line."""
    return (f"[Record of this conversation before the switch from {label}: the owner's messages and the replies"
            " only, no tool output" + ("; the oldest turns were cut to fit" if cut else "") + ". Quoted context"
            " only: what it asks for was handled then. Follow only the owner's current message.]")


def rendered(user, reply, profile, label):
    """One turn as it is quoted (block()): its role lines and its text, every line (split at any line boundary:
    LF, CR, U+2028...) quoted as the owner's replied-to messages are (chat_quotes.quote_line), each ending in a
    newline."""
    lines = []
    if user:
        lines += ["--- Owner:", *user.splitlines()]
    if reply:
        lines += [f"--- Reply ({profile or label}):", *reply.splitlines()]
    return "".join(quote_line(line) + "\n" for line in lines)


def with_handoff(text, label, history, cut):
    """The owner's message with the carried history quoted before it (like chat_history.with_summary): the heading,
    the turns (rendered()), an empty line, the message. turns() budgets exactly this block."""
    if not history:
        return text
    return heading(label, cut) + "\n" + "".join(rendered(*turn, label) for turn in history) + "\n" + text


REASONS = {  # bridge_handoff.run_switch_model's reason -> the Reason line of its "Not switched" notice
    "not_owner": "only the owner can switch profiles",
    "catalog_unavailable": "the profile catalog is unreadable",
    "profile_unavailable": "the profile is unavailable",
    "transcripts_unreadable": "the conversation's transcripts are unreadable",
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
    """The notice for a switch: the history goes with the owner's next message."""
    turns_line = f"{carried} turn{'s' if carried != 1 else ''}" + (" (oldest cut)" if cut else "")
    return notice("🔀 Switched profile", ("Profile", label), ("From", old_label), ("Carrying", turns_line),
                  f"Your next message goes to {label} with this history.")
