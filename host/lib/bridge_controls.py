"""The chat bridge's main-thread controls (a mixin of lib/telegram_bridge.py's Bridge): slash commands
answered at once (/new, /agent, /host, /usage, /jobs..., /here, /where), the conversation buttons
and the idle notice.

  /here <text>          (sent as a reply) run <text> in the current conversation with the quote as
                        context: queued like a chat message with "here": true, never switches
  /where                the current conversation: title, agent/account, started, last active
  chat:stay:<id>        the reply-switch notice's "stay" button (lib/conversations.py): stops the
                        switched turn (as /new does), goes back to the previous conversation and runs
                        the same text there; out of date once another message or switch followed
  chat:idlenew:<at>     the idle notice's "New conversation" (lib/chat_idle.py): exactly
                        /new <same agent> <same account>; out of date once anything happened since
  idle_tick()           called by the main loop: sends due idle notices (silent)

The Lambda turns both button taps into {"command": "stay"|"idle_new", "token": ...} queue messages.
Bridge functions (chat_agents, save_state, ...) are reached through self.tb, the bridge module, so
tests that patch them there patch them here too. Lock order as in the bridge: lock, then cond.
"""

import threading
import time

import accounts  # same directory
import chat_idle  # same directory
import chat_selection  # same directory
import conversations  # same directory
from host_config import log  # same directory
from telegram_format import notice  # same directory

IDLE_EVERY = 30  # s between idle checks
OUT_OF_DATE = notice("⚠️ Button out of date", "Something happened in this chat since; nothing changed.")


class Controls:
    tb = None  # the bridge module (set by Bridge)

    def chat_copy(self, chat_id):
        with self.lock:
            return dict(self.state.get(str(chat_id)) or {})

    def cmd_agent(self, chat_id, text):  # login checks take seconds: own thread, like /usage
        chat = self.chat_copy(chat_id)  # now, so it's right straight after a /new
        threading.Thread(target=self.answer, args=(chat_id, "/agent", self.tb.agent_report, chat,
                                                   self.tb.chat_agents()), daemon=True).start()

    def answer(self, chat_id, name, fn, *args):
        try:
            self.tg.send(chat_id, fn(*args))
        except Exception as e:  # noqa: BLE001
            log(f"error answering {name}: {e!r}")

    def cmd_report(self, chat_id, text):
        self.answer_fast(chat_id, text, self.bridge_note(), self.chat_copy(chat_id))

    def cmd_slow(self, chat_id, text):
        args = (chat_id, text, self.bridge_note(), self.chat_copy(chat_id))
        threading.Thread(target=self.answer_fast, args=args, daemon=True).start()

    def answer_fast(self, chat_id, text, note, chat):
        try:
            self.tg.send(chat_id, self.tb.fast_reply(text, note, chat))
        except Exception as e:  # noqa: BLE001
            log(f"error answering {text.split()[0]}: {e!r}")

    def cmd_where(self, chat_id, text):
        self.tg.send(chat_id, conversations.where_report(self.chat_copy(chat_id), self.tb.TIMEZONE,
                                                         self.tb.default_agent()))

    def cmd_here(self, body, text, mid, receipt, sent):
        """/here <text>: a chat message that never switches conversations (queued like one)."""
        rest = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
        if not rest:
            self.delete(receipt)
            self.tg.send(body["chat_id"], notice("ℹ️ /here", "Usage: reply to a message with /here <text>",
                                                 "Answers in the current conversation (the quote as context), "
                                                 "never switches."))
            return
        with self.cond:
            self.pending[mid] = {"handle": receipt, "sent": sent, "body": dict(body, text=rest, here=True)}
            self.cond.notify()

    def cmd_new(self, body, text, mid, receipt, sent):
        """/new [agent] [account] [message]: a new conversation, made current, so this throws away
        whatever is unfinished right now: the chat's running turn and its waiting messages
        (sent before this /new). The old conversation is parked: replying to its messages goes
        back to it. Scheduled task runs and dev jobs aren't touched. Other chats
        aren't either: each has its own agent and account. An account that can't be used is
        refused before anything is thrown away."""
        tb = self.tb
        chat_id = body["chat_id"]
        key, agents, dropped, stopped = str(chat_id), tb.chat_agents(), [], False
        w_agent, w_account, rest = tb.parse_new(text, agents)
        with self.lock:
            new_at = (self.state.get(key) or {}).get("new_at") or 0
            if sent and sent <= new_at:
                # Older than the chat's latest /new (SQS reordering), or this very /new again
                # after a bridge restart: never reset a conversation a newer message started.
                # A repeated "/new <message>" whose message hasn't run yet still queues it.
                # Checked before the account: a replay was valid when it was applied.
                rest = rest if sent == new_at else ""
                if rest:
                    with self.cond:
                        self.pending[mid] = {"handle": receipt, "sent": sent, "body": dict(body, text=rest)}
                        self.cond.notify()
                else:
                    self.delete(receipt)
                log(f"chat {key}: ignored a /new {'already applied' if sent == new_at else 'older than the latest'}")
                return
            try:  # before anything is stopped or dropped: a refused /new changes nothing
                picked = chat_selection.choose(self.state.get(key), agents, w_agent, w_account, tb.default_agent())
            except ValueError as e:
                self.delete(receipt)
                self.tg.send(chat_id, notice("❌ Nothing changed", ("Reason", str(e)), chat_selection.NEW_USAGE))
                return
            with self.cond:
                cur = self.current
                if cur and cur.key == key and cur.kind == "chat" and not cur.committed:
                    cur.abort()
                    if cur.sent <= sent:
                        stopped = True
                    else:
                        # Sent after this /new but received first (SQS doesn't keep order):
                        # it belongs to the new conversation, so run it again there. Its SQS
                        # message is already deleted, so this copy lives in memory only.
                        self.pending[f"rerun-{mid}"] = {"handle": None, "sent": cur.sent, "body": cur.body}
                        self.cond.notify()
                for other, item in list(self.pending.items()):
                    b = item["body"]
                    if str(b.get("chat_id")) == key and not b.get("task") and item["sent"] <= sent:
                        del self.pending[other]
                        self.done.append(other)
                        dropped.append(item["handle"])
            kept = conversations.nonempty(self.state.get(key))  # parked by new_conversation
            want, account, rest = tb.new_conversation(self.state, key, text, agents, sent, picked)
            if rest:  # the message after /new is the conversation's first turn
                with self.cond:
                    self.pending[mid] = {"handle": receipt, "sent": sent, "body": dict(body, text=rest)}
                    self.cond.notify()
        for h in dropped:
            if h:  # None: an in-memory re-run (see above), nothing in SQS
                self.delete(h)
        if not rest:
            self.delete(receipt)
        reply = notice("🆕 New conversation", ("Agent", accounts.label(want, account)),
                       kept and "Reply to an old message to go back to it.",
                       stopped and "Stopped the unfinished reply.",
                       dropped and f"Dropped {len(dropped)} waiting message{'s' if len(dropped) > 1 else ''}.")
        log(f"chat {key}: /new with {accounts.label(want, account)}{', stopped a turn' if stopped else ''}"
            f"{f', dropped {len(dropped)}' if dropped else ''}")
        self.tg.send(chat_id, reply)

    # Buttons (from the Lambda: {"command": "stay" | "idle_new", "token"}) -----------------------

    def waiting(self, key, after=None):
        """A chat turn of that chat is running or waiting (sent after `after`, when given). With cond held."""
        cur = self.current
        if cur and cur.key == key and cur.kind == "chat" and (after is None or (cur.sent or 0) > after):
            return True
        return any(str(i["body"].get("chat_id")) == key and not i["body"].get("task")
                   and (after is None or (i["sent"] or 0) > after) for i in self.pending.values())

    def button(self, body, mid, receipt, sent):
        self.delete(receipt)
        if str(body.get("user_id")) not in self.allowed:
            log(f"ignored a button from user {body.get('user_id')}")
            return
        if body.get("command") == "stay":
            self.tap_stay(body, mid, sent)
        else:
            self.tap_idle_new(body, mid, receipt, sent)

    def tap_stay(self, body, mid, sent):
        """Back to the conversation a reply-switch left; the switched turn is stopped (unless it's
        already answered) and the same text runs in the previous conversation."""
        chat_id, key, back, later, rerun = body["chat_id"], str(body["chat_id"]), None, None, None
        with self.lock:
            chat = self.state.get(key) or {}
            with self.cond:
                sw = conversations.stay_check(chat, body.get("token"),
                                              self.waiting(key, (chat.get("switch") or {}).get("sent") or 0))
                if sw and sw.get("prompt") is None and not sw.get("no_turn"):
                    # Its file is still downloading: handle() goes back once the prompt is ready.
                    later = conversations.request_stay(chat, sw)
                elif sw:
                    cur = self.current
                    if cur and cur.key == key and cur.kind == "chat" and cur.sent == sw["sent"] and not cur.committed:
                        cur.abort()  # what /new does to a running turn: nothing from it is sent or saved
                    rerun = None if sw.get("no_turn") else {k: sw.get(k) for k in ("prompt", "brief", "images", "need")}
                    back = conversations.go_back(chat, sw["id"])
                    if rerun:
                        self.pending[f"stay-{mid}"] = {"handle": None, "sent": sent, "body": {
                            "chat_id": chat_id, "user_id": body.get("user_id"), "text": "", "command": "stay",
                            "message_id": sw.get("message_id"), "rerun": rerun}}
                        self.cond.notify()
            if back or later is not None:
                self.tb.save_state(self.state)
        if back:
            log(f"chat {key}: stay tapped, back to {back[1]!r}")
            self.tg.send(chat_id, conversations.stay_notice(back[1], rerun=bool(rerun)))
        elif later is not None:
            log(f"chat {key}: stay tapped while the message was being prepared")
            self.tg.send(chat_id, conversations.stay_notice(later, later=True))
        else:
            self.tg.send(chat_id, OUT_OF_DATE)

    def tap_idle_new(self, body, mid, receipt, sent):
        """The idle notice's "New conversation": /new on the same agent and account, if still current."""
        key = str(body["chat_id"])
        with self.lock:
            chat = self.state.get(key) or {}
            with self.cond:
                ok = chat_idle.tap_current(chat, body.get("token"), self.waiting(key))
            agent, account = chat.get("agent"), chat_selection.chat_account(chat, self.tb.default_agent())
        if not ok or agent not in self.tb.chat_agents():
            self.tg.send(body["chat_id"], OUT_OF_DATE)
            return
        self.cmd_new(body, f"/new {agent} {account}", mid, None, sent)

    def idle_tick(self, t=None):
        """Send the idle notices that are due (lib/chat_idle.py); at most every IDLE_EVERY s."""
        mono = time.monotonic()
        start = self.__dict__.setdefault("idle_start", mono)
        if t is None and (mono - start < chat_idle.START_GRACE or mono < self.__dict__.get("idle_next", 0)):
            return
        self.idle_next = mono + IDLE_EVERY
        limit = chat_idle.minutes()
        if not limit:
            return
        t, due = int(t or time.time()), []
        with self.lock:
            for key, chat in self.state.items():
                if not isinstance(chat, dict):
                    continue
                with self.cond:
                    busy = self.waiting(key)
                text = None if busy else chat_idle.due(chat, t, limit)
                if text:
                    due.append((key, text, chat_idle.mark(chat, t)))
            if due:
                self.tb.save_state(self.state)
        for key, text, data in due:
            log(f"chat {key}: idle notice")
            self.tg.send(int(key) if key.lstrip("-").isdigit() else key, text, buttons=[(chat_idle.BUTTON, data)],
                         silent=True)
