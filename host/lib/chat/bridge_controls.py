"""The chat bridge's main-thread controls (a mixin of lib/chat/chat_bridge.py's Bridge): slash commands
answered at once (/new, /agent, /host, /usage, /jobs..., /here, /where, /chats), the conversation
buttons and the idle notice.

  /here <text>          (sent as a reply) run <text> in the current conversation with the quote as
                        context: queued like a chat message with "here": true, never switches.
                        A bare /here as a reply keeps the quote for the next message (conversations.carry)
  /new [PROFILE] [-- message]    (sent as a reply) the quote goes to the NEW conversation as context: the message
                        is queued with "here": true (never switches back); a bare /new keeps it for the
                        next message, like a bare /here
  /where                the current conversation: title, agent/account, started, last active
  /devchat [here|off]   where dev-job messages go (lib/chat/dev_chat.py): shows it, sets this group, or clears it
  /overview [on|off]    the pinned overview in the owner's private chat (lib/chat/overview.py): status, on, off
  /chats [n]            the 5 most recent conversations, numbered, with a button each; /chats <n> or a
                        tap (chat:go:<conv_id>) makes that one current. Refused while a chat turn of
                        this chat runs or waits: its reply would land in the wrong conversation
  chat:stay:<id>        the reply-switch notice's "stay" button (lib/chat/conversations.py): stops the
                        switched turn (as /new does), goes back to the previous conversation and runs
                        the same text there; out of date once another message or switch followed
  chat:idlenew:<at>     the idle notice's "New conversation" (lib/chat/chat_idle.py): exactly
                        /new; out of date once anything happened since
  chat:idlesummary:<token>  queue one summary turn, then park the conversation and start a new one
  chat:retry:<job id>   a failed dev job's Retry (lib/devjobs/job_failures.py): re-queues it once, on a thread
                        (the branch lookup asks GitHub); only ever on this tap
  chat:sync:<card>:<N>  the PR conflicts card's Sync #N (lib/devjobs/pr_sync.py): queues a sync job for the PR if
                        the card is still current, on a thread; only ever on this tap
  chat:syncignore:<card>  its Ignore: the PR is skipped at this main commit, the next PR's card follows
  idle_tick()           called by the main loop: due idle notices, appended to the last reply (no
                        notification) or else a silent new message; out-of-date ones lose their button
  {"command": "pr_rescan"}  the GitHub webhook (no user, from the Lambda): unattended() hands it to
                        lib/devjobs/pr_sync.py request_rescan (own thread); never a turn, a reply or owner activity

The Lambda turns the button taps into {"command": "stay"|"idle_new"|"idle_summary"|"go"|"retry_job"|"sync_pr"|"sync_ignore",
"token": ...}
queue messages.
Bridge functions (chat_agents, save_state, ...) are reached through self.tb, the turn core (lib/chat/turn_core.py), so
tests that patch them there patch them here too. Lock order as in the bridge: lock, then cond.
"""

import re
import threading
import time
from copy import deepcopy
from pathlib import Path

import named_profiles
import accounts  # same directory
import host_config
from chat.settings_barrier import current_change, unchanged
from chat import owner_notice
from chat import capability_card
from chat import chat_decisions
from chat import chat_idle
from chat import chat_kind
from chat import chat_reactions
from chat import chat_selection
from chat import chat_titles
from chat import conversations
from chat import dev_chat
from chat import group_cards
from chat.chat_turn import run_with_typing
from chat import overview
from devjobs import ci_results, dev_job_gates, job_failures
from devjobs import pr_sync
from ra_common import Failed, Refused
from tracing import tracing
from host_config import log  # same directory
from chat.notice_format import BUTTON, notice

IDLE_EVERY = 30  # s between idle checks
OUT_OF_DATE = notice("⚠️ Button out of date", "Something happened in this chat since; nothing changed.")
SUMMARY_PROMPT = Path(__file__).resolve().parents[1] / "prompts" / "chat-summary.md"
SUMMARY_MAX_CHARS, SUMMARY_MAX_WORDS = 2400, 300
SUMMARY_FAILED = {  # run_idle_summary's reason -> the Reason line of its failure notice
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


# Slash commands the bridge answers (name -> Bridge.cmd_<value>). The main loop answers all
# of them as soon as they arrive (Bridge.command), even while an agent turn runs, so none
# waits behind one. Anything else starting with "/" gets UNKNOWN at once. Only chat text,
# "Continue with" taps and scheduled tasks go to the worker. Which commands reach the bridge
# at all is the Lambda's table (COMMANDS in terraform/modules/wake-bot/src/handler.py).
#   new     resets the chat now (and picks its agent/account): stops its running turn, drops
#           its waiting messages
#   agent   copies the chat state (under the lock, so it's right straight after /new), then
#           checks logins (seconds) on its own short-lived thread
#   report  local reads, well under a second: answered inline
#   slow    /usage asks the providers' usage APIs (up to ~10 s): its own short-lived thread
#   here    queues its text as a chat message that never switches (bare, as a reply: carry); where: inline
#   chats   the recent conversations (lib/chat/conversations.py), or switches to one: inline; devchat: lib/chat/dev_chat.py
#   overview  /overview [on|off]: the pinned overview in the owner's private chat (lib/chat/overview.py), own thread
COMMANDS = {"new": "new", "agent": "agent", "host": "report", "jobs": "report", "job": "report",
            "stopjob": "report", "usage": "slow", "here": "here", "where": "where",
            "chats": "chats", "devchat": "devchat", "mailchat": "mailchat", "overview": "overview"}


def command_name(text):
    """'/Usage@my_bot now' -> 'usage'."""
    return text.split()[0].split("@")[0].lstrip("/").lower()


def record_queued_here(body, outcome, reason):
    if body.get("queued_here") is True:
        tracing.write_action("bridge", "bridge.here", outcome, reason, tracing.valid_trace_id(body.get("trace_id")))


class Controls:
    tb = None  # the bridge module (set by Bridge)
    BUTTONS = ("stay", "idle_new", "idle_summary", "go", "retry_job", "sync_pr", "sync_ignore",
               "capabilities", "release_job", "decide_job")

    def start_setting(self, body, sent, action, operation, receipt):
        key = str(body["chat_id"])
        body["trace_id"] = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()

        def run():
            change = current_change.get()
            with self.cond:
                self.cond.wait_for(lambda: self.stopping or change.done or not self.settings_predecessors(key, sent))
            if self.stopping or change.expired:
                self.delete(receipt)
                return "refused", "stopping" if self.stopping else "timeout"
            return operation()

        return self.settings_barrier.submit(key, sent, body, action, lambda change: change.threaded(run),
                                            skip=lambda: self.delete(receipt))

    def setting_report(self, body, action, outcome, reason):
        trace_id = body.get("trace_id") or tracing.new_trace_id()
        tracing.write_action("bridge", "chat.settings", outcome, reason, trace_id, control=action)
        if outcome in ("ok", "noop"):
            return
        if action == "idle_summary":
            text = notice("❌ No new conversation", ("Reason", SUMMARY_FAILED.get(reason, "the summary failed")),
                          "The chat stays in the current conversation.")
        else:
            chat = self.chat_copy(body["chat_id"])
            dest = chat_selection.current(chat, self.tb.default_agent())
            text = notice(unchanged(dest.label if dest else chat_selection.profile_id(chat, self.tb.default_agent())))
        try:
            self.notices.send_text(owner_notice.Origin(body["chat_id"]), text, reply_to=body.get("message_id"))
        except Exception as e:  # noqa: BLE001
            log(f"couldn't send settings result: {type(e).__name__}")

    def setting_result(self, outcome, reason=None):
        change = current_change.get()
        return change is None or change.finish(outcome, reason)

    def setting_reply(self, chat_id, text, outcome="ok", reason=None):
        if self.setting_result(outcome, reason):
            self.notices.send_text(owner_notice.Origin(chat_id), text)

    def chat_copy(self, chat_id):
        with self.lock:
            return dict(self.state.get(str(chat_id)) or {})

    def control(self, body, action, fn, *args):
        """Trace the bridge's result with the Lambda's queue trace, or a fresh id for an old message."""
        trace_id = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()
        try:
            result = fn(*args)
        except Exception as e:  # noqa: BLE001
            log(f"error handling {action}: {e!r}")
            result = "error", "command_failed"
        if result is not None:  # a queued /here leaves its outcome to the worker or /new
            tracing.write_action("bridge", f"bridge.{action}", *result, trace_id)
        return result

    def cmd_agent(self, chat_id, body, sent):  # login checks take seconds: own thread, like /usage
        def run():
            with self.cond:
                self.cond.wait_for(lambda: not self.settings_barrier.blocked(str(chat_id), sent))
            chat = self.chat_copy(chat_id)
            delivered = self.notices.send_text(owner_notice.Origin(chat_id),
                                               self.tb.agent_report(chat, self.tb.chat_agents()),
                                               buttons=[(BUTTON["capabilities"], "chat:capabilities")]).ids
            return ("ok", None) if delivered else ("error", "send_failed")

        threading.Thread(target=self.control, args=(body, "agent", run), daemon=True).start()

    def show_capabilities(self, body):
        chat_id = body["chat_id"]
        chat = self.chat_copy(chat_id)
        cfg = host_config.load()
        dest = chat_selection.current(chat, self.tb.default_agent())
        if dest is None:
            self.notices.send_text(owner_notice.Origin(chat_id), notice("⚠️ Profile unavailable"))
            tracing.write_action("bridge", "bridge.capabilities", "refused", "profile_unavailable", body["trace_id"])
            return
        report = named_profiles.report(dest, cfg)
        sent = self.notices.send_text(owner_notice.Origin(chat_id), capability_card.render(report, dest.label)).ids
        tracing.write_action("bridge", "bridge.capabilities", "ok" if sent else "error",
                             None if sent else "send_failed", body["trace_id"],
                             destination=report.destination.id)

    def answer(self, chat_id, name, fn, *args):
        try:
            self.notices.send_text(owner_notice.Origin(chat_id), fn(*args))
        except Exception as e:  # noqa: BLE001
            log(f"error answering {name}: {e!r}")

    def command(self, body, text, mid, receipt, sent):
        """A slash command: answered now, never queued behind an agent turn."""
        name = self.tb.command_name(text)
        traced = name in ("new", "here", "chats", "where", "agent", "stopjob")
        if str(body.get("user_id")) not in self.allowed:
            self.delete(receipt)
            if traced:
                trace_id = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()
                tracing.write_action("bridge", f"bridge.{name}", "refused", "not_allowed", trace_id)
            log(f"ignored command from user {body.get('user_id')}")
            return
        how = self.tb.COMMANDS.get(name)
        if how == "overview" and group_cards.group_id(body.get("chat_id")):
            cards = getattr(self, "group_cards", None)
            if not cards:
                self.delete(receipt)
                return self.notices.send_text(owner_notice.Origin(body["chat_id"]),
                                              notice("❌ Conversation card unavailable")).ids
            cards.submit("command", body, receipt)
            return
        if how == "overview" and (str(body.get("chat_id")) != str(self.owner)
                                  or str(body.get("user_id")) != str(self.owner)):
            self.delete(receipt)
            tracing.write_action("bridge", "overview.set", "refused", "not_owner_chat", tracing.new_trace_id())
            return self.notices.send_text(owner_notice.Origin(body["chat_id"]), notice("⛔ Owner only")).ids
        if how == "slow" and group_cards.group_id(body.get("chat_id")) and getattr(self, "group_cards", None):
            self.group_cards.submit("usage", body, receipt)
            return
        if how == "mailchat" and str(body.get("user_id")) != str(self.owner):
            self.delete(receipt)
            tracing.write_action("bridge", "mailchat.command", "refused", "not_owner",
                                 trace_id=tracing.new_trace_id())
            return self.notices.send_text(owner_notice.Origin(body["chat_id"]), notice("⛔ Owner only")).ids
        if how in ("new", "here"):  # may queue a turn: keep the SQS message until it runs
            body = dict(body, trace_id=tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id())
            result = self.control(body, name, getattr(self, f"cmd_{how}"), body, text, mid, receipt, sent)
            if how == "new" and result == ("error", "command_failed"):
                with self.cond:
                    queued = mid in self.pending or mid in self.done
                if not queued:
                    self.delete(receipt)
            return result
        self.delete(receipt)
        if how is None:
            self.notices.send_text(owner_notice.Origin(body["chat_id"]), self.tb.UNKNOWN)
            return
        if how == "mailchat":
            return self.cmd_mailchat(body["chat_id"], text, mail_order(body))
        if name == "agent":
            return self.cmd_agent(body["chat_id"], body, sent)
        if name == "stopjob":
            return self.control(body, name, self.cmd_stopjob, body["chat_id"], text)
        if traced:
            return self.control(body, name, getattr(self, f"cmd_{how}"), body["chat_id"], text)
        getattr(self, f"cmd_{how}")(body["chat_id"], text)

    def cmd_mailchat(self, chat_id, text, order=None):
        """Its own thread (membership checks call Telegram); mail_turns.command orders here/off by order."""
        from chat import mail_turns

        def run():
            return mail_turns.command(self.notices, self.owner, chat_id, text, order)

        threading.Thread(target=self.answer, args=(chat_id, "/mailchat", run), daemon=True).start()

    def cmd_devchat(self, chat_id, text):  # the owner's (Bridge.command checked the user); getChat: own thread
        def run():
            name = chat_titles.title_of(chat_id, groups=self.groups) if chat_kind.is_group(chat_id) else None
            return dev_chat.command(chat_id, text, name)
        threading.Thread(target=self.answer, args=(chat_id, "/devchat", run), daemon=True).start()

    def cmd_overview(self, chat_id, text):  # the owner's (Bridge.command checked the user); unpin: own thread
        ov = overview.of(self) or overview.Overview(self)
        threading.Thread(target=self.answer, args=(chat_id, "/overview", ov.command, text), daemon=True).start()

    def cmd_report(self, chat_id, text):
        self.answer_fast(chat_id, text, self.bridge_note(), self.chat_copy(chat_id))
        parts = text.split()
        if self.tb.command_name(text) == "job" and len(parts) > 1:
            card = dev_job_gates.release_card(parts[1])
            if card:
                message, buttons = card
                self.notices.send_text(owner_notice.Origin(chat_id), message, buttons=buttons, silent=True)

    def cmd_stopjob(self, chat_id, text):
        outcome = ("error", "missing_outcome")

        def record(status, reason=None):
            nonlocal outcome
            outcome = status, reason

        self.notices.send_text(owner_notice.Origin(chat_id), self.tb.job_command(text, on_outcome=record))
        return outcome

    def cmd_slow(self, chat_id, text):
        args = (chat_id, text, self.bridge_note(), self.chat_copy(chat_id))
        threading.Thread(target=self.answer_fast, args=args, daemon=True).start()

    def add_pending(self, mid, receipt, sent, body):
        """Hand a message to the workers (Bridge.pick: oldest first, one turn per chat at a time)."""
        item = {"handle": receipt, "sent": sent, "body": body}
        change = current_change.get()
        if change and change.action == "new":
            # Inline /new text is part of this command, and can be superseded by a later /new.
            item.update(at=change.arrived, settings_waited=False)
        with self.cond:
            self.enqueue(mid, item)

    def answer_fast(self, chat_id, text, note, chat):
        self.answer(chat_id, text.split()[0], self.tb.fast_reply, text, note, chat)

    def cmd_where(self, chat_id, text):
        report = conversations.where_report(self.chat_copy(chat_id), self.tb.timezone_name(), self.tb.default_agent())
        sent = self.notices.send_text(owner_notice.Origin(chat_id), report).ids
        return ("ok", None) if sent else ("error", "send_failed")

    def cmd_chats(self, chat_id, text):
        """/chats: the recent list; /chats <n>: switch to number n of it."""
        arg = text.split()[1] if len(text.split()) > 1 else ""
        if not arg:
            tz_name = self.tb.timezone_name()
            with self.lock:
                chat = self.state.get(str(chat_id))
                text, buttons = conversations.chats_report(chat if chat is not None else {}, tz_name,
                                                           self.tb.default_agent())
                if chat is not None:
                    self.tb.save_state(self.state)
            sent = self.notices.send_text(owner_notice.Origin(chat_id), text, buttons=buttons).ids
            return ("ok", None) if sent else ("error", "send_failed")
        with self.lock:
            chat = self.state.get(str(chat_id)) or {}
            try:
                cid = conversations.pick_recent(chat, int(arg)) if arg.isdigit() else None
            except ValueError:
                cid = None
        if not cid:
            self.setting_reply(chat_id, notice("❌ Not switched", ("Reason", f"no conversation number {arg}"),
                                               "Send /chats for the list."), "refused", "not_found")
            return "refused", "not_found"
        return self.switch_to(chat_id, cid)

    def switch_to(self, chat_id, cid, *, menu=None, change=None):
        """Make a conversation current. The pinned menu also checks the list the owner saw."""
        tb, key = self.tb, str(chat_id)
        change = change or current_change.get()
        with self.lock, self.cond:
            previous = deepcopy(self.state.get(key) or {})
            busy = self.waiting(key, before=change.sent if change else None)
        chat = deepcopy(previous)
        prev = conversations.current(chat)
        if menu is not None and tuple(menu) != group_cards.menu_context(chat):
            target, why = None, "the conversation list changed; open it again"
        elif busy and cid != chat.get("conv_id"):
            target, why = (chat.get("convs") or {}).get(cid), "a reply is still running; try again once it's answered"
        else:
            agents = tb.chat_agents()
            target, why = conversations.go_to(chat, cid, agents, chat_selection.check_resume)
            if not why and cid != prev.get("conv_id"):
                with self.lock, self.cond:
                    if change and (change.expired or self.waiting(key, before=change.sent)
                                   or (self.state.get(key) or {}) != previous):
                        why = "the conversation changed"
                    else:
                        tb.save_chat(self.state, key, chat, change=change)
        if why:
            if not (menu is not None and change):
                self.setting_reply(chat_id, notice("❌ Not switched", ("Conversation", target and conversations.quoted(
                    conversations.title(target))), ("Reason", why)), "refused",
                    "busy" if busy and cid != prev.get("conv_id") else "unavailable")
            if menu is not None:
                return False
            return "refused", "busy" if busy and cid != prev.get("conv_id") else "unavailable"
        if menu is not None:
            return True
        if cid == prev.get("conv_id"):
            self.setting_reply(chat_id, notice("💬 Already here", ("Conversation", conversations.quoted(
                conversations.title(target)))), "noop", "already_current")
            return "noop", "already_current"
        log(f"chat {key}: /chats switched to conversation {cid}")
        self.setting_reply(chat_id, conversations.went_notice(target, prev, tb.timezone_name()))
        return "ok", None

    def cmd_here(self, body, text, mid, receipt, sent):
        """/here <text>: a chat message that never switches conversations (queued like one)."""
        rest = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
        reply = body.get("reply_to")
        if not rest and isinstance(reply, dict):  # bare /here as a reply: the quote goes with the next message
            self.delete(receipt)
            key = str(body["chat_id"])
            with self.lock:
                chat = conversations.ensure(self.state.setdefault(key, self.tb.new_chat()), self.tb.default_agent())
                conversations.carry(chat, reply, sent)
                self.tb.save_state(self.state)
                where = conversations.title(conversations.current(chat))
            log(f"chat {key}: /here kept a quote for the next message")
            reply = notice("📎 Quote kept", ("Conversation", conversations.quoted(where)),
                           "Your next message here gets it as context.")
            self.notices.send_text(owner_notice.Origin(body["chat_id"]), reply)
            return "ok", "quote_kept"
        if not rest:
            self.delete(receipt)
            reply = notice("ℹ️ /here", "Usage: reply to a message with /here [text]",
                           "Answers in the current conversation (the quote as context), "
                           "never switches. Without text, the quote goes with your next message.")
            self.notices.send_text(owner_notice.Origin(body["chat_id"]), reply)
            return "noop", "usage"
        self.add_pending(mid, receipt, sent, dict(body, text=rest, here=True, queued_here=True))

    def cmd_new(self, body, text, mid, receipt, sent):
        """Start a new conversation on an explicit or retained profile."""
        tb = self.tb
        chat_id = body["chat_id"]
        key, agents, dropped, stopped = str(chat_id), tb.chat_agents(), [], False
        selector, rest = chat_selection.parse_new(text)
        carry = body.get("reply_to") if not rest and isinstance(body.get("reply_to"), dict) else None

        def replay(current):
            if sent == current and rest:
                self.add_pending(mid, receipt, sent, dict(body, text=rest, here=True))
            else:
                self.delete(receipt)
            return "noop", "already_applied" if sent == current else "superseded"

        chat = self.chat_copy(chat_id)
        current = chat.get("new_at") or 0
        if sent and sent <= current:
            return replay(current)
        registry = {}
        try:
            if selector and str(body.get("user_id")) != str(self.owner):
                raise Refused("Only the owner can switch profiles.")
            _, registry = chat_selection.catalog()
            dest = chat_selection.pick_new(chat, agents, selector, tb.default_agent(), registry)
        except (Failed, Refused, ValueError) as e:
            self.delete(receipt)
            self.setting_reply(chat_id, notice("❌ Nothing changed", ("Reason", str(e)), chat_selection.NEW_USAGE,
                                              *chat_selection.choices(registry)), "refused", "selection_unavailable")
            return "refused", "selection_unavailable"
        change = current_change.get()
        idle_new = body.get("command") == "idle_new"
        allow_late = bool(change and change.expired and not idle_new)
        if allow_late:
            # If selection completed late, let the released turn finish before changing its destination.
            with self.cond:
                self.cond.wait_for(lambda: self.stopping or key not in self.running)

        def update_queue():
            nonlocal stopped
            cur = self.running.get(key)  # this chat's turn only: other chats' turns run on
            if cur and cur.kind == "chat" and not cur.committed:
                cur.abort()
                if cur.sent <= sent:
                    stopped = True
                else:
                    # Sent after this /new but received first (SQS doesn't keep order):
                    # it belongs to the new conversation, so run it again there. Its SQS
                    # message is already deleted, so this copy lives in memory only.
                    self.enqueue(f"rerun-{mid}", {"handle": None, "sent": cur.sent, "body": cur.body})
            for other, item in list(self.pending.items()):
                b = item["body"]
                if str(b.get("chat_id")) == key and tb.turn_kind(b) == "chat" and item["sent"] < sent:
                    del self.pending[other]
                    self.done.append(other)
                    dropped.append(item)
            if rest:  # the message after /new is the conversation's first turn; a quote stays context only
                self.add_pending(mid, receipt, sent, dict(body, text=rest, here=True))

        try:
            with self.lock, self.cond:
                if idle_new and not self.idle_new_current(key, body.get("token"), change):
                    return "refused", "out_of_date"
                previous = self.state.get(key) or {}
                current = previous.get("new_at") or 0
                superseded = bool(sent and sent <= current)
                expired = change and change.expired and not (
                    allow_late and not self.stopping and key not in self.running)
                if not superseded and not expired:
                    chat = tb.fresh_conversation(previous, dest.ref.id, sent, carry=carry)
                    tb.save_chat(self.state, key, chat, change=change)
                    update_queue()
        except OSError:
            self.delete(receipt)
            raise
        if superseded:
            return replay(current)
        if expired:
            self.delete(receipt)
            return "refused", "superseded"
        kept = conversations.nonempty(previous)
        confirm = self.setting_result("ok")
        for item in dropped:
            record_queued_here(item["body"], "refused", "superseded")
            if item["body"].get("command") == "idle_summary":
                tracing.write_action("bridge", "chat.handoff_summary", "refused", "superseded",
                                     item["body"].get("trace_id"))
            h = item["handle"]
            if h:  # None: an in-memory re-run (see above), nothing in SQS
                self.delete(h)
        if not rest:
            self.delete(receipt)
        reply = notice("🆕 New conversation", ("Profile", dest.label),
                       carry and "The quoted message goes along with your next message.",
                       kept and "Reply to an old message to go back to it.",
                       stopped and "Stopped the unfinished reply.",
                       dropped and f"Dropped {len(dropped)} waiting message{'s' if len(dropped) > 1 else ''}.")
        log(f"chat {key}: /new with profile {dest.ref.id}"
            f"{', stopped a turn' if stopped else ''}"
            f"{f', dropped {len(dropped)}' if dropped else ''}")
        if confirm:
            self.notices.send_text(owner_notice.Origin(chat_id), reply)
        return "ok", None

    def init_ci(self, bucket=None, path=None):
        self.ci_lock = threading.Lock()
        self.ci_next_replay = 0
        self.ci_inbox = ci_results.CompletionInbox(bucket, path) if bucket else None

    def ci_worker(self, work):
        if not self.ci_lock.acquire(blocking=False):
            return

        def run():
            try:
                work()
            finally:
                self.ci_lock.release()

        threading.Thread(target=run, name="ci-results", daemon=True).start()

    def ci_tick(self):
        now = time.monotonic()
        if self.ci_inbox and now >= self.ci_next_replay and not self.ci_lock.locked():
            self.ci_next_replay = now + ci_results.REPLAY_INTERVAL
            self.ci_worker(self.ci_inbox.replay)

    def unattended(self, body, receipt):
        """An emoji reaction (kept for the next turn, lib/chat/chat_reactions.py), an owner decision the Lambda
        pushed (lib/chat/chat_decisions.py receive) or a GitHub webhook rescan (lib/devjobs/pr_sync.py): never
        a turn, a reply or owner activity."""
        if body.get("command") == "ci_run":
            def collect():
                complete = (self.ci_inbox.collect(body) if self.ci_inbox
                            else ci_results.record_actions(body) is None)
                if complete:
                    self.delete(receipt)

            self.ci_worker(collect)
            return
        if body.get("command") == "pr_rescan" and body.get("unmerged_close"):
            pr_sync.record_webhook_close(body.get("repo"), body["unmerged_close"], body.get("trace_id"))
        self.delete(receipt)
        if "reaction" in body:
            return chat_reactions.receive(self, body, self.tb.save_state)
        if chat_decisions.PUSH_KEY in body:
            return chat_decisions.receive(self, body)
        pr_sync.request_rescan(body.get("repo"), self.notices, getattr(self, "owner", None), body.get("trace_id"))

    # Buttons (from the Lambda: {"command": one of BUTTONS, "token"}) ----

    def waiting(self, key, after=None, *, before=None, notice_token=None):
        """A chat turn is running or waiting, optionally after a timestamp. With cond held."""
        def in_range(sent):
            return (after is None or sent > after) and (before is None or sent < before)

        cur = self.running.get(key)
        if cur and cur.kind == "chat" and in_range(cur.sent or 0) and not (
            notice_token and cur.committed and cur.nudge_token == notice_token
        ):
            return True
        return any(str(i["body"].get("chat_id")) == key and self.tb.turn_kind(i["body"]) == "chat"
                   and in_range(i["sent"] or 0) for i in self.pending.values())

    def button(self, body, mid, receipt, sent):
        action = body.get("command")
        if action != "decide_job":
            self.delete(receipt)
        trace_id = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()
        body = dict(body, trace_id=trace_id)
        user_id = str(body.get("user_id"))
        if user_id not in self.allowed or (action == "decide_job" and user_id != str(self.owner)):
            if action == "decide_job":
                self.delete(receipt)
            tracing.write_action("bridge", f"bridge.{action}", "refused", "not_allowed", trace_id)
            log(f"ignored a button from user {body.get('user_id')}")
            return
        if action == "capabilities":
            self.control(body, action, self.show_capabilities, body)
        elif action == "stay":
            return self.control(body, action, self.tap_stay, body, mid, sent)
        elif action == "go":
            return self.control(body, action, self.switch_to, body["chat_id"], str(body.get("token") or ""))
        elif action == "retry_job":
            def retry(job):
                try:
                    return job_failures.retry(job, trace_id=trace_id)
                except Exception:
                    tracing.write_action("bridge", "bridge.retry_job", "error", "retry_failed", trace_id)
                    raise

            threading.Thread(target=self.answer, args=(body["chat_id"], "retry", retry,
                                                       str(body.get("token") or "")), daemon=True).start()
        elif action == "decide_job":
            def decide():
                self.control(body, action, job_failures.tap_decision, self.notices, body)
                self.delete(receipt)  # keep the queued tap until its command has run

            threading.Thread(target=decide, daemon=True).start()
        elif action == "release_job":
            self.answer(body["chat_id"], "release", dev_job_gates.request_release,
                        str(body.get("token") or ""), body.get("release_kind"), trace_id)
        elif body.get("command") == "sync_pr":
            threading.Thread(target=self.answer, args=(body["chat_id"], "sync", pr_sync.tap,
                                                       str(body.get("token") or ""), body["chat_id"]),
                             daemon=True).start()
        elif body.get("command") == "sync_ignore":  # the Lambda already said "Ignored": no reply
            threading.Thread(target=pr_sync.ignore, args=(str(body.get("token") or ""), self.notices, getattr(self, "owner", None)),
                             daemon=True).start()
        else:
            return self.control(body, action, self.tap_idle_new, body, mid, sent)

    def tap_stay(self, body, mid, sent):
        """Back to the conversation a reply-switch left; the switched turn is stopped (unless it's
        already answered) and the same text runs in the previous conversation."""
        chat_id, key, back, later, rerun = body["chat_id"], str(body["chat_id"]), None, None, None
        change = current_change.get()
        with self.lock, self.cond:
            chat = deepcopy(self.state.get(key) or {})
            after = (chat.get("switch") or {}).get("sent") or 0
            before = sent if change else None
            busy = self.waiting(key, after, before=before)
            sw = None if change and change.expired else conversations.stay_check(chat, body.get("token"), busy)
            if sw and sw.get("prompt") is None and not sw.get("no_turn"):
                # The running turn goes back once its attachment prompt is ready.
                later = conversations.request_stay(chat, sw)
                sw["stay_trace_id"] = body["trace_id"]
            elif sw:
                rerun = None if sw.get("no_turn") else {
                    k: sw.get(k) for k in (
                        "prompt", "brief", "images", "need", "message", "saved_paths", "saved_files", "reply_to")}
                back = conversations.go_back(chat, sw["id"])

            if back or later is not None:
                self.tb.save_chat(self.state, key, chat, change=change)
            if back:
                cur = self.running.get(key)
                if cur and cur.kind == "chat" and cur.sent == sw["sent"] and not cur.committed:
                    cur.abort()
                if rerun:
                    self.enqueue(f"stay-{mid}", {"handle": None, "sent": sent, "settings_waited": False, "body": {
                        "chat_id": chat_id, "user_id": body.get("user_id"), "text": "", "command": "stay",
                        "message_id": sw.get("message_id"), "rerun": rerun, "trace_id": body["trace_id"]}})
        if back:
            log(f"chat {key}: stay tapped, back to {back[1]!r}")
            self.setting_reply(chat_id, conversations.stay_notice(back[1], rerun=bool(rerun and not rerun.get("images"))))
            return "ok", None
        if later is not None:
            log(f"chat {key}: stay tapped while the message was being prepared")
            self.setting_reply(chat_id, conversations.stay_notice(later, later=True), reason="deferred")
            return "ok", "deferred"
        self.setting_reply(chat_id, OUT_OF_DATE, "refused", "out_of_date")
        return "refused", "out_of_date"

    def idle_new_current(self, key, token, change):
        """Check the notice under the state lock and queue condition."""
        # The buttons can display before the publishing worker frees its lane.
        before = change.sent if change and not change.expired else None
        busy = self.waiting(key, before=before, notice_token=token)
        return chat_idle.tap_current(self.state.get(key) or {}, token, busy)

    def tap_idle_new(self, body, mid, sent):
        """Start fresh if the conversation notice is still current."""
        key = str(body["chat_id"])
        token = body.get("token")
        change = current_change.get()
        with self.lock, self.cond:
            chat = dict(self.state.get(key) or {})
            ok = self.idle_new_current(key, token, change)
        ok = ok and chat_selection.chat_agent(chat, self.tb.default_agent()) in self.tb.chat_agents()
        if change and change.expired:
            return "error", "timeout"
        if not ok:
            self.setting_reply(body["chat_id"], OUT_OF_DATE, "refused", "out_of_date")
            return "refused", "out_of_date"
        return self.cmd_new(body, "/new", mid, None, sent)

    @host_config.turn_settings()
    def run_idle_summary(self, body, turn):
        """Run in the tapped session within the chat's worker lane, then switch atomically."""
        tb, key, chat_id = self.tb, turn.key, body["chat_id"]
        change = current_change.get()
        trace = {"trace_id": body["trace_id"], "entry": "telegram"}

        def record(outcome, reason=None):
            tracing.write_action("bridge", "chat.handoff_summary", outcome, reason, trace["trace_id"])

        with self.lock:
            chat = dict(self.state.get(key) or {})
            current = (not turn.aborted and not change.expired and not tb.older_than_new(self.state, key, turn)
                       and chat_idle.tap_current(chat, body.get("token"), False))
            turn.conv_id = chat.get("conv_id")
        agents = tb.chat_agents()
        agent, session = chat_selection.chat_agent(chat, tb.default_agent()), chat.get("session")
        launch_account = tb.chat_account(chat)
        model = chat_selection.chat_model(chat, agent)
        profile_id = chat_selection.profile_id(chat, tb.default_agent())
        current = current and session and agent in agents and not change.expired
        if not current:
            record("refused", "out_of_date")
            return "refused", "out_of_date"

        try:
            options = named_profiles.launch_options(profile_id, agent)
            if accounts.saved_gateway_work(agent, launch_account, session):
                options.pop("destination", None)
        except ValueError:
            record("refused", "profile_unavailable")
            return "refused", "profile_unavailable"
        if not change.release():  # from here only the turn timeout ends it (newer taps, /new still win)
            record("error", "timeout")
            return "error", "timeout"
        summary, reason = "", "provider_error"
        try:
            resumed, reply, limit = run_with_typing(tb.run_agent, self.notices, agent, session, SUMMARY_PROMPT.read_text(),
                                                   body, turn, account=launch_account, trace=trace, model=model,
                                                   **options)
            if limit is not None:
                reason = "limited"
            elif trace.get("reason") == "timeout":
                reason = "summary_timeout"
            elif trace.get("outcome") == "ok":
                summary = reply.strip()
                reason = "empty_summary"
        except Exception as e:  # noqa: BLE001
            log(f"chat summary failed: {type(e).__name__}")
        words = list(re.finditer(r"\S+", summary))
        end = min(SUMMARY_MAX_CHARS, words[SUMMARY_MAX_WORDS].start() if len(words) > SUMMARY_MAX_WORDS else len(summary))
        if end < len(summary):
            summary = summary[:end].rstrip() + "…"
        with self.lock, self.cond:
            if turn.aborted or (self.state.get(key) or {}).get("conv_id") != turn.conv_id:
                reason = "stopping" if turn.abort_reason == "stopping" else "superseded"
                record("refused", reason)
                return "refused", reason
            if not summary:  # the chat stays where it is; setting_report says why
                record("error", reason)
                return "error", reason
            previous = self.state[key]
            parked = dict(previous, session=resumed) if resumed else previous
            fresh = tb.fresh_conversation(parked, profile_id, turn.sent, previous_summary=summary)
            tb.save_chat(self.state, key, fresh, change=change)
            turn.committed = True
        record("ok")
        self.setting_reply(chat_id, notice("🆕 New conversation", ("Profile", chat_selection.name(profile_id)),
                                    "Your next message gets the previous conversation's summary.",
                                    "Reply to an old message to go back to it."))

    def idle_tick(self, t=None):
        """Show the idle notices that are due and remove out-of-date ones' buttons (lib/chat/chat_idle.py); at
        most every IDLE_EVERY s."""
        mono = time.monotonic()
        start = self.__dict__.setdefault("idle_start", mono)
        if t is None and (mono - start < chat_idle.START_GRACE or mono < self.__dict__.get("idle_next", 0)):
            return
        self.idle_next = mono + IDLE_EVERY
        limit = chat_idle.minutes()
        t, due, stale = int(t or time.time()), [], []
        with self.lock:
            for key, chat in self.state.items():
                if not isinstance(chat, dict):
                    continue
                old = chat_idle.stale_edit(chat)
                if old:
                    stale.append((key, old))
                with self.cond:
                    busy = self.waiting(key)
                info = None if busy else chat_idle.idle_info(chat, t, limit)
                if info:
                    mid, text, how = chat_idle.edit_target(chat, info, t)
                    due.append((key, info, (mid, text, how), chat_idle.mark(chat, t, mid)))
            if due or stale:
                self.tb.save_state(self.state)
        for key, mid in stale:  # an out-of-date notice on a reply: its button goes (the idle line stays)
            self.notices.edit_buttons(owner_notice.Origin(chat_ref(key)), mid)
        for key, info, target, token in due:
            chat_idle.show(self.notices, self.state, key, self.lock, self.tb.save_state, chat_ref(key), info, target,
                           token, tracing.new_trace_id())


def chat_ref(key):
    """A state key -> the chat id Telegram takes (numeric ids as int)."""
    return int(key) if key.lstrip("-").isdigit() else key


def mail_order(body):
    """A /mailchat command's place in the owner's sequence: (message date, Telegram update id), or None when
    the Lambda didn't send both (then commands go in arrival order). Date first: Telegram may restart update
    ids after a quiet week."""
    date, update = body.get("date"), body.get("update_id")
    if type(date) is int and type(update) is int and date >= 0 and update >= 0:
        return (date, update)
    return None
