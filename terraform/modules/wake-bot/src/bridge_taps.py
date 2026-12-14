"""Taps on the bridge's own buttons: the cards the host's chat bridge sends (host/lib/chat, host/lib/devjobs).

Five button prefixes, each taken as a neutral cards.Tap (telegram_cards.parse makes it; CALLBACKS in handler.py
routes it here):
  chat:...         handle_chat_callback: New Conversation / New + Summary / Switch model ▸ (and its profile menu) on
                   every agent answer, usage-limit fallback and Wait, reply-switch Stay in Previous, a /chats number,
                   a failed dev job's Retry; chat:capabilities (handle_capabilities_callback) and the PR conflicts
                   card's Sync #N / Ignore (handle_sync_callback)
  joblease:...     handle_job_release_callback: Release on a job's lease or dependencies card
  jobdecision:...  handle_job_decision_callback: Continue / Accept / Stop / +N Rounds / Release on a finished job
  gcard:...        handle_group_card_callback: a tap on the group's pinned card or its menus
  todo:clear:...   handle_todo_callback: Clear on a to-do's own card

Each handler checks who tapped (the allowlist, and the owner where the card is theirs alone), where (the place:
private chat or group), the action's own pattern and, for chat, joblease and jobdecision, that the button's label
and the card's first line are the bridge's own (chat_button_ok; the reply buttons, on any agent answer, by their
label alone). The agent holds the bot token, so it could put this
data under a look-alike button or card. Then it hands the tap to the bridge on the chat queue (cards.bridge_body),
waking the host where the tap needs it, records it in the activity log and answers through the cards.py ops only
(toast, ack, append_result, clear). Refusals answer "Not allowed." or NOT_OWN_CARD, and change nothing.

This module never reads the platform's own tap (tap.raw) and never calls the chat platform: what a handler needs
from the card is a Tap field, and every answer is a cards.py op the adapter implements.
"""

import re
import time

import activity
import cards
import email_approval
import handler as h
from tgfmt import BUTTON

NOT_OWN_CARD = "This button isn't on the card it names. Nothing was done."
CARD_OUT_OF_DATE = "Card out of date. Nothing was queued; a new card comes if a PR still conflicts."
# The stateless buttons on every agent answer (host lib/chat/bridge_buttons.py reply_buttons(), drawn by
# telegram_notices.CALLBACK_DATA): verb -> (the bridge command, its BUTTON name, the activity action, the toast).
# Switch model ▸ (host lib/chat/chat_handoff.py) and its menu's Back only redraw the tapped answer's buttons: their
# envelope names that message (the toast is the host's wake note, if any).
REPLY_VERBS = {
    "new": ("new", "new_conversation", "new_conversation", "🆕 Starting a new conversation…"),
    "newsum": ("new_summary", "new_summary", "new_with_summary", "⏳ Summarizing the conversation…"),
    "model": ("switch_menu", "switch_model", "switch_model_menu", ""),
    "back": ("switch_back", "back", "switch_model_back", ""),
}
MENU_VERBS = ("model", "back")
REPLY_DATA = re.compile(r"chat:(new|newsum|model|back)")
# A profile's button in that menu: its stable profile ID (host ra_common.destinations.ID), owner only.
SWITCH_DATA = re.compile(r"chat:sw:([a-z][a-z0-9_-]{0,31})")
SWITCH = "switch_model"


def reply_data(command, token=""):
    """The tap data this Lambda takes for a reply button's bridge command ("new", "new_summary", "switch_menu",
    "switch_back", or "switch_model" with its profile ID as token): what a platform's adapter parses that button's
    tap to (Telegram: the callback data host telegram_notices.CALLBACK_DATA draws)."""
    if command == SWITCH:
        return f"chat:sw:{token}"
    return next(f"chat:{verb}" for verb, spec in REPLY_VERBS.items() if spec[0] == command)


# The idle notice's own buttons before every answer had the pair (they carried a one-time token): out of date.
OLD_NOTICE_DATA = re.compile(r"chat:(?:idlenew|idlesummary):[0-9a-f]{1,16}")
BUTTON_OUT_OF_DATE = "⚠️ Button out of date. Nothing changed."
# First lines of the bridge's cards (host/lib modules; tests/test_chat_buttons.py renders the real ones).
CHAT_CARD_TITLES = {
    "capabilities": re.compile(r"🤖 (?:Agents|Chat profile)"),
    "fallback": re.compile(r"⏳ Usage limit reached|⚠️ Profile unavailable"),       # turn_core.offer_fallback
    "wait": re.compile(r"⏳ Usage limit reached|⚠️ Profile unavailable"),
    "stay": re.compile(r"↩️ Switched conversation"),         # conversations.switch_notice
    "go": re.compile(r"💬 Recent conversations"),           # conversations.chats_report
    "sync": re.compile(r"⚠️ PRs? conflicts? with \S.*"),      # pr_sync.card_message
    "syncignore": re.compile(r"⚠️ PRs? conflicts? with \S.*"),
}
CHAT_DATA = re.compile(r"chat:(?:(fallback):([a-z0-9_-]{1,32})|(wait)|(stay|go):([0-9a-f]{1,16})|"
                       r"(retry):([a-z0-9]{6}))")
ROUTED_FALLBACK_DATA = re.compile(r"(chat:fallback:[a-z0-9_-]{1,32}):([0-9a-f]{8})")
SYNC_DATA = re.compile(r"chat:sync:([0-9a-f]{8}):([0-9]{1,6}|all)|chat:syncignore:([0-9a-f]{8})")
JOB_RELEASE_DATA = re.compile(r"joblease:(lease|after):([a-z0-9]{6})")
JOB_DECISION_DATA = re.compile(r"jobdecision:([a-z0-9]{6}):([a-z0-9]+)")
# Match the visible action on the card before accepting its callback token.
JOB_DECISION_LABELS = {"continue": "Continue", "accept": "Accept", "stop": "Stop",
                       "more3": "+3 Rounds", "more1": "+1 Round", "release": "Release"}
GROUP_CARD_DATA = re.compile(
    r"gcard:([a-f0-9]{12}):(conversations|usage|todos|back|(?:go|open|clear|resend|page):([a-f0-9]{1,16}))")
TODO_DATA = re.compile(r"todo:clear:([a-f0-9]{12})")


def msg_button(tap):
    """The label of the tapped button ("2" on the /chats list), else "it"."""
    return f"number {tap.labels[0]}" if tap.labels else "it"


def chat_button_ok(tap, verb, arg):
    """The tapped chat: button is one the bridge made: its label says what it does (the bridge's BUTTON
    names) and it sits under that card (its first line; a job's Retry under that job's failure message;
    a PR's Sync under the card that lists it). With the bot token the agent could put chat: data under a
    look-alike button or message ("Got it" that queues a sync job and is logged as the owner's choice),
    as for the email and deploy buttons. Not a MAC: the bridge runs as the agent's user, so no key there
    would be secret from it; the agent can still copy a whole card, and then the owner sees what it does."""
    labels, text = tap.labels, tap.text
    if not labels or not isinstance(text, str) or not text:
        return False
    first = text.split("\n", 1)[0]
    if verb == "retry":
        title_ok = first.startswith(f"🛠 Job {arg} failed")  # job_failures: the label of its reply or notice
    else:
        title_ok = bool(CHAT_CARD_TITLES[verb].fullmatch(first))
    if verb == "sync":
        want = lambda x: x == f"Sync #{arg}" and f"\n#{arg} · " in text  # noqa: E731
    elif verb == "go":
        want = lambda x: x.isdigit() and f"\n{x}. " in text  # noqa: E731
    elif verb == "fallback":
        if re.search(r":[0-9a-f]{8}$", tap.data) and f"Profile ID: {arg}" in text.splitlines():
            offered = next((line.removeprefix("Next profile: ") for line in text.splitlines()
                            if line.startswith("Next profile: ")), "")
            want = f"Continue with {offered}".__eq__ if offered else lambda _: False
        else:
            want = lambda x: x == f"Continue with {arg}" or x.startswith(f"Continue with {arg} (")  # noqa: E731
    else:
        want = {"wait": BUTTON["wait"], "stay": BUTTON["stay"],
                "capabilities": BUTTON["capabilities"], "retry": BUTTON["retry"], "syncignore": BUTTON["ignore"]}[verb].__eq__
    return title_ok and all(isinstance(x, str) and want(x) for x in labels)


def reply_envelope(tap, command, trace_id, **extra):
    """The queue body for a reply button: the command, the chat, the user, the trace and the platform that routes it.
    Nothing else from the tapped answer (no date, reply reference or group flag): the command acts on the chat, and
    its notices are new messages, not replies to that answer. extra: the answer's message id for the menu and Back
    (they redraw its buttons), a profile button's ID and label."""
    return {"command": command, "chat_id": cards.bridge_chat(tap), "user_id": tap.actor, "trace_id": trace_id,
            **extra, "platform": tap.platform}


def handle_reply_callback(tap):
    """New Conversation (chat:new) / New + Summary (chat:newsum) / Switch model ▸ (chat:model, and its menu's Back,
    chat:back) on every agent answer and the idle card: queue {"command": "new" | "new_summary" | "switch_menu" |
    "switch_back"} with the chat, user and a new trace id (reply_envelope; the menu and Back with the answer's message
    id, as they redraw its buttons). No state in the button: the bridge acts on whatever conversation is current when
    it handles the tap. Accepted from an allowed user, in a chat, under the bridge's own label for that verb (BUTTON
    names): the agent can't make a look-alike do anything else, and a copy only starts a new conversation, as /new
    would, or opens the menu. The answer keeps its text (New / New + Summary: and its buttons); the result is a
    toast."""
    user_id = tap.actor
    verb = REPLY_DATA.fullmatch(tap.data)[1]
    command, label, action, result = REPLY_VERBS[verb]
    trace_id = activity.new_trace_id()

    def record(outcome, subject="", **why):
        activity.record("chat", action, outcome, None, h.who(user_id), subject, {"trace_id": trace_id, **why})

    if user_id not in h.ALLOWED_USER_IDS or not tap.place:
        record("refused", "Not allowed")
        return cards.ack(tap, "Not allowed.")
    if not tap.label_is(BUTTON[label]):
        print(f"chat callback {tap.data} under a label that isn't the bridge's")
        record("refused", "not the bridge's own button")
        return cards.ack(tap, NOT_OWN_CARD)
    if not h.CHAT_QUEUE_URL:
        record("failed", reason="chat not set up")
        return cards.ack(tap, "⚠️ Telegram chat isn't set up")
    extra = {"message_id": tap.message} if verb in MENU_VERBS else {}
    if extra and tap.message in (None, ""):
        record("refused", "no message")
        return cards.ack(tap, NOT_OWN_CARD)
    try:
        note = h.queue_for_bridge(reply_envelope(tap, command, trace_id, **extra))
    except Exception as e:  # noqa: BLE001 (SQS/EC2 trouble: say so, and record it as failed)
        print(f"chat callback {tap.data}: not queued: {e!r}")
        record("failed", reason=e.__class__.__name__)
        return cards.ack(tap, "❌ Not sent to the host. Nothing changed; tap again in a minute.")
    record("started")  # handed to the bridge, which does it on the chat as it is then
    return cards.ack(tap, " ".join(p for p in (result, note and note.splitlines()[0]) if p))


def handle_switch_callback(tap):
    """A profile's button in the Switch model ▸ menu (chat:sw:<profile ID>): queue {"command": "switch_model",
    "token": <profile ID>, "label": <the tapped label>} for the bridge, which hands the chat's current conversation
    to that profile in the chat's turn lane (host bridge_handoff.run_switch_model). Owner only, as /new PROFILE. The
    label can't be checked here (the profile names are the host's): one label, not one of the bridge's other buttons;
    the bridge checks it is the menu's own for that profile. The answer keeps its buttons; the result is a toast."""
    user_id = tap.actor
    profile = SWITCH_DATA.fullmatch(tap.data)[1]
    trace_id = activity.new_trace_id()

    def record(outcome, subject="", **why):
        activity.record("chat", SWITCH, outcome, None, h.who(user_id), subject,
                        {"profile_id": profile, "trace_id": trace_id, **why})

    if user_id not in h.ALLOWED_USER_IDS or not email_approval.is_owner(user_id) or not tap.place:
        record("refused", "Not allowed")
        return cards.ack(tap, "Not allowed.")
    labels = set(tap.labels)
    label = next(iter(labels)) if len(labels) == 1 else None
    if not isinstance(label, str) or not label.strip() or label in BUTTON.values():
        print(f"chat callback {tap.data} under a label that isn't a profile's")
        record("refused", "not the bridge's own button")
        return cards.ack(tap, NOT_OWN_CARD)
    if not h.CHAT_QUEUE_URL:
        record("failed", reason="chat not set up")
        return cards.ack(tap, "⚠️ Telegram chat isn't set up")
    try:
        note = h.queue_for_bridge(reply_envelope(tap, SWITCH, trace_id, token=profile, label=label))
    except Exception as e:  # noqa: BLE001 (SQS/EC2 trouble: say so, and record it as failed)
        print(f"chat callback {tap.data}: not queued: {e!r}")
        record("failed", reason=e.__class__.__name__)
        return cards.ack(tap, "❌ Not sent to the host. Nothing changed; tap again in a minute.")
    record("started", f"switch to {profile}")
    result = f"🔀 Switching to {label.removeprefix('▶ ')}…"
    return cards.ack(tap, result + (f" {note.splitlines()[0]}" if note else ""))


def handle_chat_callback(tap):
    """Buttons the bridge puts under its messages:
    chat:new, chat:newsum  handle_reply_callback (every agent answer)
    chat:model, chat:back  handle_reply_callback: Switch model ▸ opens the profile menu on the answer, Back closes it
    chat:sw:<profile ID>   handle_switch_callback: hand the conversation to that profile (owner only)
    chat:idlenew:..., chat:idlesummary:...  the idle notice's old token buttons: refused as out of date
    chat:fallback:<agent>[:<offer>]  queue a command to continue with the offered agent or destination
    chat:wait              just acknowledge; the user sends the message again later
    chat:stay:<id>         (reply-switch notice) queue {"command": "stay"}: back to the previous conversation
    chat:go:<conv_id>      (/chats list) queue {"command": "go"}: make that conversation current
    chat:retry:<job id>    (failed dev job) queue {"command": "retry_job"}: the bridge re-queues the job once
    chat:capabilities      handle_capabilities_callback
    chat:sync:..., chat:syncignore:...  (PR conflicts card) handle_sync_callback
    The bridge checks conversation and retry taps against its state (an out-of-date one changes nothing)."""
    data = tap.data
    if REPLY_DATA.fullmatch(data):
        return handle_reply_callback(tap)
    if SWITCH_DATA.fullmatch(data):
        return handle_switch_callback(tap)
    if OLD_NOTICE_DATA.fullmatch(data) and tap.actor in h.ALLOWED_USER_IDS and tap.place:
        activity.record("chat", "tap", "refused", actor=h.who(tap.actor), subject="out of date")
        return cards.ack(tap, BUTTON_OUT_OF_DATE)
    if data == "chat:capabilities":
        return handle_capabilities_callback(tap)
    if data.startswith(("chat:sync:", "chat:syncignore:")):
        return handle_sync_callback(tap)
    user_id = tap.actor
    routed = ROUTED_FALLBACK_DATA.fullmatch(data)
    m = CHAT_DATA.fullmatch(routed[1] if routed else data)
    if user_id not in h.ALLOWED_USER_IDS or not m or not tap.place:
        activity.record("chat", "tap", "refused", actor=h.who(user_id), subject="Not allowed")
        return cards.ack(tap, "Not allowed.")
    note = None
    verb, token = (m[4], m[5]) if m[4] else (m[6], m[7])
    if not chat_button_ok(tap, verb or ("fallback" if m[1] else "wait"), token or m[2]):
        print(f"chat callback {data} on a message that isn't the bridge's own card")
        activity.record("chat", "tap", "refused", actor=h.who(user_id), subject="not the bridge's own card")
        return cards.ack(tap, NOT_OWN_CARD)
    action = {"retry": "retry_job"}.get(verb, verb) or m[3] or "fallback"

    trace_id = activity.new_trace_id() if m[1] or verb else None
    profile = next((line.removeprefix("Next profile: ") for line in (tap.text or "").splitlines()
                    if line.startswith("Next profile: ")), m[2]) if routed else m[2]

    def record(outcome, **why):
        activity.record("chat", action, outcome, token if verb == "retry" else None, h.who(user_id),
                        f"continue with {profile}" if m[1] else "wait for the usage-limit reset" if m[3] else "",
                        {"profile_id" if routed else "agent": m[2], "conversation": token if verb in ("stay", "go") else None,
                         "trace_id": trace_id, **why})

    if (m[1] or verb) and not h.CHAT_QUEUE_URL:
        record("failed", reason="chat not set up")
        result = "⚠️ Telegram chat isn't set up"
    elif m[1] or verb:
        body = (cards.bridge_body(tap, token=token,
                                  command={"retry": "retry_job"}.get(verb, verb)) if verb else
                cards.bridge_body(tap, command="fallback", agent=m[2]))
        body["trace_id"] = trace_id
        if routed:
            body["route_offer"] = routed[2]
        try:
            note = h.queue_for_bridge(body)
        except Exception as e:  # noqa: BLE001 (SQS/EC2 trouble: say so, and record it as failed)
            print(f"chat callback {data}: not queued: {e!r}")
            record("failed", reason=e.__class__.__name__)
            return cards.ack(tap, "❌ Not sent to the host. Nothing changed; tap again in a minute.")
        record("started")  # handed to the bridge, which checks it against its state and does it
        result = {"stay": "↩️ Going back to the previous conversation…", "go": f"↩️ Switching to {msg_button(tap)}…",
                  "retry": "🛠 Retrying the job…", None: f"🔀 Continuing with {profile}…"}[verb]
    else:
        record("done")
        result = "⏳ Waiting: send your message again after the reset"
    cards.toast(tap, result)
    return cards.append_result(tap, result + (f"\n\n{note}" if note else ""))  # the choice replaces the buttons


def handle_capabilities_callback(tap):
    """Open the read-only capability card for the chat's current selection."""
    user_id = tap.actor
    trace_id = activity.new_trace_id()
    kwargs = {"actor": h.who(user_id), "details": {"trace_id": trace_id}}
    if user_id not in h.ALLOWED_USER_IDS or not tap.place:
        activity.record("chat", "capabilities", "refused", **kwargs)
        return cards.ack(tap, "Not allowed.")
    if not chat_button_ok(tap, "capabilities", None):
        activity.record("chat", "capabilities", "refused", **kwargs)
        return cards.ack(tap, NOT_OWN_CARD)
    try:
        body = cards.bridge_body(tap, command="capabilities")
        note = h.queue_for_bridge(dict(body, trace_id=trace_id))
    except Exception as e:  # noqa: BLE001
        print(f"capabilities callback: not queued: {type(e).__name__}")
        activity.record("chat", "capabilities", "failed", **kwargs)
        return cards.ack(tap, "❌ Not sent to the host")
    activity.record("chat", "capabilities", "started", **kwargs)
    return cards.ack(tap, note or "Opening capabilities…")


def handle_sync_callback(tap):
    """The PR conflicts card (host lib/devjobs/pr_sync.py: one PR per card), owner only:
    chat:sync:<card>:<N>     queue {"command": "sync_pr", "token": "<card>:<N>"} (waking the host): the bridge
                             queues a sync job for PR #N if the card is still current; the buttons go
    chat:syncignore:<card>   queue {"command": "sync_ignore", "token": "<card>"} without waking the host: the bridge
                             skips that PR at this main commit and shows the next conflicting PR; the buttons go
    chat:sync:<card>:all     (Sync All, only on cards from before one-card-at-a-time) refused: out of date
    Every tap is recorded in the activity log (source "job": the host's chat bridge tells the dev job's
    conversation, host/lib/chat/chat_decisions.py); a sync only once the bridge has it (failed if the queue refused)."""
    user_id = tap.actor
    m = SYNC_DATA.fullmatch(tap.data)
    if user_id not in h.ALLOWED_USER_IDS or not m or not tap.place:
        activity.record("job", "ignore" if m and m[3] else "sync", "refused", m and (m[3] or m[1]), h.who(user_id),
                        "Not allowed")
        return cards.ack(tap, "Not allowed.")
    if m[2] == "all":
        activity.record("job", "sync", "refused", m[1], h.who(user_id), "Sync All: card out of date")
        cards.toast(tap, CARD_OUT_OF_DATE)
        return cards.append_result(tap, f"🗑 {CARD_OUT_OF_DATE}")
    if not chat_button_ok(tap, "syncignore" if m[3] else "sync", m[2]):
        print(f"sync callback {tap.data} on a message that isn't the PR conflicts card")
        activity.record("job", "ignore" if m[3] else "sync", "refused", m[3] or m[1], h.who(user_id),
                        "not the PR conflicts card")
        return cards.ack(tap, NOT_OWN_CARD)
    if m[3]:
        activity.record("job", "ignore", "discarded", m[3], h.who(user_id), "PR conflicts card")
        if h.CHAT_QUEUE_URL:
            try:  # the host shows the next conflicting PR; it doesn't need to wake for that
                h.send_to_bridge(cards.bridge_body(tap, command="sync_ignore", token=m[3]))
            except Exception as e:  # noqa: BLE001 (the next scan sends the same card again; nothing else lost)
                print(f"sync ignore {m[3]}: not queued: {e!r}")
        cards.toast(tap, "Ignored")
        return cards.append_result(tap, "🗑 Ignored. No sync job queued.")
    card, which = m[1], m[2]
    subject, details = f"sync #{which}", {"card": card, "pr": which}
    if not h.CHAT_QUEUE_URL:
        activity.record("job", "sync", "failed", card, h.who(user_id), subject, dict(details, reason="chat not set up"))
        return cards.append_result(tap, "⚠️ Telegram chat isn't set up")
    try:
        note = h.queue_for_bridge(cards.bridge_body(tap, command="sync_pr", token=f"{card}:{which}"))
    except Exception as e:  # noqa: BLE001 (SQS/EC2 trouble: the buttons stay, so the owner can tap again)
        print(f"sync callback {tap.data}: not queued: {e!r}")
        activity.record("job", "sync", "failed", card, h.who(user_id), subject,
                        dict(details, reason=e.__class__.__name__))
        return cards.ack(tap, "❌ Not sent to the host. Nothing changed; tap again in a minute.")
    activity.record("job", "sync", "started", card, h.who(user_id), subject, details)
    result = f"🛠 Queuing a sync job for #{which}…"
    cards.toast(tap, result)
    return cards.append_result(tap, result + (f"\n\n{note}" if note else ""))


def handle_job_release_callback(tap):
    """Release on a job's lease or dependencies card: queue {"command": "release_job"} for the bridge."""
    user_id = tap.actor
    match = JOB_RELEASE_DATA.fullmatch(tap.data)
    kind, jid = match.groups() if match else (None, None)
    action = "release_dependencies" if kind == "after" else "release_lease"
    actor = h.who(user_id)
    subject = "Release job dependencies" if kind == "after" else "Release PR lease"
    if user_id not in h.ALLOWED_USER_IDS or not match or not tap.place:
        activity.record("job", action, "refused", jid, actor, subject, {"reason": "not_allowed"})
        return cards.ack(tap, "Not allowed.")
    labels = tap.labels
    first = (tap.text or "").split("\n", 1)[0]
    titles = ({f"🛠 Job {jid} dependencies"} if kind == "after" else
              {f"⚠️ Job {jid} {status}" for status in ("done with findings", "needs attention")}
              | {f"❌ Job {jid} failed", f"🛠 Job {jid} lease"})
    if first not in titles or not labels or any(label != BUTTON["release"] for label in labels):
        activity.record("job", action, "refused", jid, actor, subject, {"reason": "wrong_card"})
        return cards.ack(tap, NOT_OWN_CARD)
    trace_id = activity.new_trace_id()
    details = {"trace_id": trace_id}
    if not h.CHAT_QUEUE_URL:
        activity.record("job", action, "failed", jid, actor, subject, dict(details, reason="not_setup"))
        return cards.ack(tap, "Telegram chat isn't set up.")
    try:
        note = h.queue_for_bridge(cards.bridge_body(tap, command="release_job", token=jid, release_kind=kind,
                                                    trace_id=trace_id))
    except Exception:  # noqa: BLE001
        activity.record("job", action, "failed", jid, actor, subject, dict(details, reason="dispatch_failed"))
        return cards.ack(tap, "❌ Release request failed. Try again.")
    activity.record("job", action, "started", jid, actor, subject, details)
    cards.toast(tap, "Release requested")
    return cards.append_result(tap, "⏳ Release requested" + (f"\n{note}" if note else ""))


def handle_job_decision_callback(tap):
    """The owner's choice on a finished dev job's decision card: queue {"command": "decide_job"} with the card as
    shown (the bridge checks it against the job), then wake the host. The buttons stay until the host answers."""
    user_id = tap.actor
    match = JOB_DECISION_DATA.fullmatch(tap.data)
    jid, choice = match.groups() if match else (None, None)
    label = JOB_DECISION_LABELS.get(choice)
    owner = email_approval.is_owner(user_id) and user_id in h.ALLOWED_USER_IDS
    trace_id = activity.new_trace_id()

    def record(outcome, reason=None):
        details = {"trace_id": trace_id, **({"choice": choice} if label else {})}
        if reason:
            details["reason"] = reason
        activity.record("job", "decide", outcome, jid, h.who(user_id) if owner else "system", details=details)

    if not owner or not label or not tap.place or not tap.message:
        record("refused", "not_allowed")
        return cards.ack(tap, "Not allowed.")
    text = tap.text or ""
    first = text.split("\n", 1)[0].strip("*")
    title = f"🛠 Job {jid} needs a decision"
    labels = tap.labels
    if (first != title and not first.startswith(title + " · ")) or not labels or any(
            button not in (label, f"⭐ {label}") for button in labels):
        record("refused", "wrong_card")
        return cards.ack(tap, NOT_OWN_CARD)
    if not h.CHAT_QUEUE_URL:
        record("failed", "not_setup")
        return cards.ack(tap, "Telegram chat isn't set up.")
    body = cards.bridge_body(tap, command="decide_job", token=f"{jid}:{choice}", card_text=text,
                             card_presentation=tap.formatting, trace_id=trace_id)
    try:
        h.send_to_bridge(body)
    except Exception:  # noqa: BLE001 (keep the buttons so the owner can retry)
        record("failed", "queue_failed")
        return cards.ack(tap, "❌ Decision request failed. Try again.")
    record("started")
    try:
        note = h.wake_for_bridge(trace_id)
    except Exception:  # noqa: BLE001 (the choice is already queued)
        record("failed", "wake_failed")
        return cards.ack(tap, "Decision queued. The host couldn't start.")
    return cards.ack(tap, note or "Decision requested")


def handle_group_card_callback(tap):
    """A tap on the group's pinned card or its menus (host lib/chat/group_cards.py), owner only, in a group, while
    the host runs: queued as a "tap" group-card event; the host checks the card's revision and answers in place."""
    user_id = tap.actor
    match = GROUP_CARD_DATA.fullmatch(tap.data)
    actor = "owner" if email_approval.is_owner(user_id) else "system"
    if (actor != "owner" or user_id not in h.ALLOWED_USER_IDS or tap.place != "group"
            or type(tap.message) is not int or not tap.shown_at or not match):
        activity.record("chat", "group_card_tap", "refused", actor=actor, details={"reason": "not_allowed"})
        return cards.ack(tap, "Not allowed.")
    if not h.CHAT_QUEUE_URL or h.instance()["State"]["Name"] != "running":
        activity.record("chat", "group_card_tap", "refused", actor=actor, details={"reason": "host_unavailable"})
        return cards.ack(tap, "Send /wake, then tap again.")
    action = match[2].split(":", 1)[0]
    body = {"chat_id": cards.bridge_chat(tap), "user_id": user_id, "message_id": tap.message,
            "event_date": int(time.time()), "revision": match[1], "action": action, "target": match[3]}
    if not h.queue_group_event("tap", body, button=action):
        return cards.ack(tap, "Could not reach the host. Tap again.")
    return cards.ack(tap, "")


def handle_todo_callback(tap):
    """Clear on a to-do's own card (host lib/chat/todos.py), in a group or the owner's private chat. Only the owner's
    tap is queued, with the card's chat and message id: the host clears the occurrence only for a card it sent for
    it in that chat. A host that is off is started for it (the tap waits in the queue), since the owner asked."""
    user_id = tap.actor
    match = TODO_DATA.fullmatch(tap.data)
    actor = "owner" if email_approval.is_owner(user_id) else "system"
    where_ok = tap.place == "group" or (tap.place == "private" and tap.destination == user_id)
    if (actor != "owner" or user_id not in h.ALLOWED_USER_IDS or not where_ok or not match
            or type(tap.message) is not int or not h.CHAT_QUEUE_URL):
        activity.record("chat", "group_card_todo_clear", "refused", actor=actor, details={"reason": "not_allowed"})
        return cards.ack(tap, "Not allowed.")
    body = {"chat_id": cards.bridge_chat(tap), "user_id": user_id, "message_id": tap.message,
            "event_date": int(time.time()), "occurrence": match[1]}
    if not h.queue_group_event("todo_clear", body):
        return cards.ack(tap, "Could not reach the host. Tap again.")
    state = h.instance()["State"]["Name"]
    if state == "running":
        return cards.ack(tap, "")
    if state == "stopped":
        h.ec2.start_instances(InstanceIds=[h.INSTANCE_ID])
    return cards.ack(tap, "Clears when the host is up.")
