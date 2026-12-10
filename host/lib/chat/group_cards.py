"""One owner-authorized pin per Telegram group. Only the card worker talks to Telegram or writes card state.

The worker also owns the owner's fired to-dos (lib/chat/todos.py): it delivers each occurrence's card, lists the
group's open ones under the pinned card's To-dos menu and clears them (the card's own Clear or the menu's)."""

import hashlib
import json
import pathlib
import secrets
import threading
import time
from queue import Empty, SimpleQueue

import host_config
import job_routes
import idle_stop
import usage_limits
from chat import owner_notice
from chat import chat_delivery, chat_selection, conversations, pinned_card, todos
from chat.telegram_format import notice
from tracing import tracing

STATE = pathlib.Path.home() / ".local/state/remote-agent/group-cards.json"
DEBOUNCE = 5
VERIFY_EVERY = 300
RETRY = 30
BEFORE_EVENTS = [-1, 0]
PLACEHOLDER = notice("📌 Conversation card", "Waiting for the current conversation.")
PAUSED = notice("📌 Conversation card paused")
OFF = notice("📌 Conversation card off")


def group_id(value):
    return type(value) is int and value < 0


def order(body):
    return [body.get("event_date") or body.get("date") or 0, body.get("update_id") or 0]


def menu_context(chat):
    return chat.get("conv_id"), [c["conv_id"] for c in conversations.recent(chat)]


class TodoNotSent(Exception):
    """A to-do's card got nowhere: the queue message stays for SQS to deliver again."""


class GroupCards:
    def __init__(self, bridge, path=None, quota=None, todo_path=None):
        self.bridge = bridge
        self.path = path or STATE
        self.todos = todos.Store(todo_path or (pathlib.Path(path).parent / "todos.json" if path else None))
        try:
            self.cards = json.loads(self.path.read_text())
            if not isinstance(self.cards, dict):
                self.cards = {}
        except (OSError, ValueError):
            self.cards = {}
        self.quota = quota or usage_limits.AccountCache()
        self.events = SimpleQueue()
        self.worker_lock = threading.Lock()
        self.thread = None
        self.next_tick = 0
        self.bot = None
        self.permissions = {}
        self.checked = {}
        self.edited_check = {}
        self.due = {}

    def save(self):
        host_config.write_json(self.path, self.cards)

    def submit(self, kind, body, receipt=None, *, change=None):
        self.events.put((kind, body, receipt, change))

    def tick(self):
        with self.worker_lock:
            if self.thread:
                return
            if self.events.empty() and (not self.cards or time.monotonic() < self.next_tick):
                return
            self.next_tick = time.monotonic() + DEBOUNCE
            self.thread = threading.Thread(target=self.run_worker, daemon=True)
            self.thread.start()

    def run_worker(self):
        try:
            while True:
                self.work()
                # Hand off to tick atomically so an event arriving during refresh
                # either gets drained here or starts a new worker.
                with self.worker_lock:
                    if self.events.empty():
                        self.thread = None
                        return
        except BaseException:
            with self.worker_lock:
                self.thread = None
            raise

    def work(self):
        # Handle queued membership/command changes before refreshing any cards.
        for _ in range(100):
            try:
                kind, body, receipt, change = self.events.get_nowait()
            except Empty:
                break
            trace = body.get("trace_id") or tracing.new_trace_id()
            try:
                outcome, reason = self.event(kind, body, trace, change=change)
                if receipt:
                    self.bridge.delete(receipt)
            except Exception as e:  # noqa: BLE001
                outcome, reason = "error", type(e).__name__
            if change:
                change.finish(outcome, reason)
            if kind != "observe" or reason != "unchanged":
                tracing.write_action("bridge", f"group_card.{kind}", outcome, reason, trace)
        if not self.events.empty():
            return
        now = time.monotonic()
        for key, st in list(self.cards.items()):
            if not self.events.empty():
                return
            if st.get("moved"):
                if not st.get("inherited") and self.authorized(self.cards.get(st["moved"], {})):
                    try:
                        self.inherit_chat(key, st)
                    except Exception as e:  # noqa: BLE001
                        tracing.write_action("bridge", "group_card.migration", "error", type(e).__name__,
                                             tracing.new_trace_id())
                continue
            if self.due.get(key, 0) > now:
                continue
            if ((st.get("on", True) and self.authorized(st) and not st.get("sending"))
                    or (st.get("mid") and not st.get("settled"))):
                self.refresh_safely(key, st)

    def owner(self, body):
        user = str(body.get("user_id"))
        return user == str(self.bridge.owner) and user in self.bridge.allowed

    def authorized(self, st):
        return (self.bridge.owner is not None and st.get("owner") == str(self.bridge.owner)
                and st["owner"] in self.bridge.allowed)

    def event(self, kind, body, trace, *, change=None):
        if kind == "todo_fire":
            return self.todo_fire(body, trace)
        if kind == "todo_clear":
            return self.todo_clear(body, trace)
        if kind == "migration":
            old, new = body.get("old"), body.get("new")
            if group_id(old) and group_id(new) and old != new:
                return "ok", "moved" if self.migrate(str(old), str(new), order(body)) else "unchanged"
            return "refused", "bad_migration"
        cid = body.get("chat_id")
        if not group_id(cid):
            return "refused", "not_group"
        key = str(cid)
        if kind == "usage":
            if str(body.get("user_id")) not in self.bridge.allowed:
                return "refused", "not_allowed"
            owner_notice.send_text(self.bridge.tg, owner_notice.Origin(cid), self.usage_report(key))
            return "ok", None

        st = self.cards.get(key, {})
        migrated = bool(st.get("moved"))
        if migrated:
            # Old message IDs cannot be used in the new chat. A queued owner
            # interaction or membership update can still precede the migration.
            if kind not in ("membership", "command", "observe") or (
                    st.get("moved_at") and order(body) > st["moved_at"]):
                return "refused", "moved"
            key = st["moved"]
            st = self.cards.get(key, {})
        owner = self.owner(body)
        if kind == "membership":
            return self.membership(key, st, body, owner, migrated=migrated)
        if not owner:
            return "refused", "not_owner"
        if order(body) <= st.get("removed", BEFORE_EVENTS):
            if migrated and kind == "command":
                return self.command(key, st, body, trace, migrated=True)
            return "refused", "before_removal"
        if kind == "tap":
            return self.tap(key, st, body, trace, change=change)
        was_authorized = self.authorized(st)
        if not was_authorized:
            st.update(owner=str(self.bridge.owner), settled=False, owner_at=order(body))
            self.cards[key] = st
            self.save()
            self.checked.pop(key, None)
        elif order(body) > st.get("owner_at", BEFORE_EVENTS):
            st["owner_at"] = order(body)
            self.save()
        if kind == "observe":
            return "ok", "unchanged" if was_authorized else "authorized"
        if kind == "command":
            return self.command(key, st, body, trace, migrated=migrated)
        return "ok", "authorized"

    def membership(self, key, st, body, owner, migrated=False):
        incoming = order(body)
        present = body.get("present") is True
        if not st and not owner and not (migrated and not present):
            return "refused", "unknown_group"
        newer = incoming > st.get("membership", BEFORE_EVENTS)
        authorize = (owner and present and incoming > st.get("removed", BEFORE_EVENTS)
                     and incoming > st.get("owner_at", BEFORE_EVENTS))
        removed = not present and incoming > st.get("removed", BEFORE_EVENTS)
        if not (newer or authorize or removed):
            return "ok", "unchanged"
        if newer:
            st["membership"] = incoming
        if removed:
            st["removed"] = incoming
            if incoming >= st.get("owner_at", BEFORE_EVENTS):
                st.pop("owner", None)
        if authorize:
            st.update(owner=str(self.bridge.owner), owner_at=incoming)
        st["settled"] = removed and newer and not migrated and not self.authorized(st)
        self.cards[key] = st
        self.save()
        self.checked.pop(key, None)
        self.due.pop(key, None)
        return "ok", "changed"

    def migrate(self, old, new, moved_at=None):
        previous = self.cards.get(old, {})
        if previous.get("moved"):
            # An API redirect can reveal the mapping before the webhook
            # delivers its ordered migration event.
            if previous["moved"] == new and moved_at and not previous.get("moved_at"):
                previous["moved_at"] = moved_at
                self.save()
            return False
        st = self.cards.setdefault(new, {})
        removed = previous.get("removed", BEFORE_EVENTS)
        if removed > st.get("removed", BEFORE_EVENTS):
            st["removed"] = removed
            if removed >= st.get("owner_at", BEFORE_EVENTS):
                st.pop("owner", None)
                st["settled"] = False
        owner_at = previous.get("owner_at", BEFORE_EVENTS)
        if self.authorized(previous) and owner_at > max(st.get("owner_at", BEFORE_EVENTS),
                                                       st.get("removed", BEFORE_EVENTS)):
            st.update(owner=previous["owner"], owner_at=owner_at, settled=False)
        command_at = previous.get("command_at", BEFORE_EVENTS)
        if command_at > st.get("command_at", BEFORE_EVENTS):
            st.update(on=previous["on"], command_at=command_at, settled=False)
        self.cards[old] = {"moved": new, "moved_at": moved_at}
        self.save()
        if self.todos.migrate(old, new):
            self.todos.save()
        self.checked.pop(new, None)
        self.due.pop(new, None)
        return True

    def inherit_chat(self, old, migration):
        new = migration["moved"]
        bridge = self.bridge
        with bridge.lock, bridge.cond:
            if bridge.waiting(old) or bridge.waiting(new):
                return
            previous = bridge.state.get(old)
            if previous:
                conversations.ensure(previous, bridge.tb.default_agent())
                # Telegram message IDs belong to a chat. Keep conversations without their reply indexes.
                carried = json.loads(json.dumps({**conversations.current(previous),
                                                "convs": previous.get("convs", {})}))
                current = bridge.state.get(new)
                if not current or not current.get("conv_id"):
                    current = bridge.state[new] = carried
                imported = current.setdefault("migrated_convs", {})
                for conv in [conversations.current(carried), *carried["convs"].values()]:
                    if not conversations.nonempty(conv):
                        continue
                    cid = conv["conv_id"]
                    if not conversations.get(current, cid):
                        current.setdefault("convs", {})[cid] = conv
                    touched = conv.get("last_active") or conv.get("created") or time.time()
                    imported[cid] = touched + conversations.MSG_DAYS * 86400
                bridge.tb.save_state(bridge.state)
        migration["inherited"] = True
        self.save()

    def permission(self, key):
        checked = self.checked.get(key)
        if checked is not None and time.monotonic() - checked < VERIFY_EVERY:
            return self.permissions[key]
        if self.bot is None:
            self.bot = ((owner_notice.bot_info(self.bridge.tg) or {}).get("result") or {}).get("id")
            if not self.bot:
                return None
        answer = owner_notice.member_info(self.bridge.tg, owner_notice.Origin(key), self.bot)
        moved = (answer or {}).get("parameters", {}).get("migrate_to_chat_id")
        if group_id(moved) and str(moved) != key:
            self.migrate(key, str(moved))
            return None
        if pinned_card.ok(answer):
            member = answer.get("result") or {}
            status = member.get("status")
            absent = status in ("left", "kicked") or (status == "restricted" and member.get("is_member") is False)
            allowed = status == "administrator" and member.get("can_pin_messages") is True
        elif owner_notice.chat_gone(answer):
            absent, allowed = True, False
        else:
            return None
        if absent:
            st = self.cards[key]
            st.pop("owner", None)
            st.update(settled=True, removed=max(st.get("removed", [0, 0]), [int(time.time()), 0]))
            self.save()
        self.checked[key] = time.monotonic()
        self.permissions[key] = allowed
        return allowed

    def render(self, st, chat, key=None):
        now = time.time()
        view = st.get("view", "main")
        default = self.bridge.tb.default_agent()
        agent = chat_selection.chat_agent(chat, default)
        account = chat_selection.chat_account(chat, default)
        zone = self.bridge.tb.TIMEZONE
        context = menu_context(chat)
        items = self.todos.open_in(key) if key is not None else []
        if view == "todo" and st.get("todo") not in [oid for oid, _ in items]:
            view = "todos"  # cleared elsewhere: back to the list
        pages = max(1, -(-len(items) // todos.PAGE))
        page = min(max(int(st.get("page") or 0), 0), pages - 1)
        shown = items[page * todos.PAGE:(page + 1) * todos.PAGE]
        st.update(view=view, page=page)
        todo_context = ([view, page, [oid for oid, _ in shown]] if view == "todos" else
                        [view, st.get("todo")] if view == "todo" else [])
        model = chat_selection.chat_model(chat, agent) or chat_selection.default_model(agent)
        profile_id = chat_selection.profile_id(chat, default)
        profile = chat_selection.name(profile_id)
        signature = [context[0], context[1] if view == "conversations" else [], profile_id, profile, todo_context, model]
        if signature != st.get("context") or not st.get("revision"):
            st.update(context=signature, revision=secrets.token_hex(6))

        def button(label, action):
            return label, f"gcard:{st['revision']}:{action}"

        if view == "todos":
            lines = [f"{i}. {todos.due_local(item, zone, '%m/%d %H:%M')} · {todos.short(item['text'])}"
                     for i, (_, item) in enumerate(shown, 1 + page * todos.PAGE)]
            text = notice("⏰ To-dos", ("Open", len(items) or None),
                          ("Page", f"{page + 1}/{pages}" if pages > 1 else None),
                          *(lines or ["No open to-dos."]))
            rows = [[button(str(i), f"open:{oid}") for i, (oid, _) in enumerate(shown, 1 + page * todos.PAGE)]]
            nav = ([button("Previous", f"page:{page - 1}")] if page else []) + (
                [button("Next", f"page:{page + 1}")] if page + 1 < pages else [])
            return text, [r for r in (*rows, nav, [button("Back", "back")]) if r]
        if view == "todo":
            oid = st["todo"]
            return (todos.card_text(dict(items)[oid], zone),
                    [[button("Clear", f"clear:{oid}"), button("Resend", f"resend:{oid}")], [button("Back", "back")]])
        if view == "conversations":
            text, choices = conversations.chats_report(chat, zone, default, menu=True)
            buttons = [[button(label, f"go:{data.rsplit(':', 1)[-1]}") for label, data in choices]] if choices else []
            return text, buttons + [[button("Back", "back")]]
        tz = host_config.zone(zone)
        snapshot = self.quota.get(agent, account, now, tz)
        who = ("Profile", profile)
        if view == "usage":
            chain = job_routes.ui_chain()
            if chain is None and not model:
                return notice("📊 Usage", who, *usage_limits.account_lines(snapshot, now, tz, detailed=True)), [
                    [button("Back", "back")]]
            entries = (job_routes.ui_destinations(self.bridge.tb.chat_agents()) if chain is not None else
                       job_routes.ui_destinations([agent]))
            text = usage_limits.destination_report(entries, chain, {(agent, account): snapshot},
                                                   agent, account, model, (), now, tz, scoped=True)
            return text, [[button("Back", "back")]]
        lines = usage_limits.account_lines(snapshot, now, tz, alias=model)
        title = conversations.quoted(conversations.title(conversations.current(chat)))
        return (notice("💬 Current conversation", ("Conversation", title), who, *lines,
                       ("To-dos", f"{len(items)} open" if items else None)),
                [[button("Conversations", "conversations"), button("Usage", "usage"), button("To-dos", "todos")]])

    def chat_snapshot(self, key):
        with self.bridge.lock:
            chat = self.bridge.chat_copy(key)
            chat["convs"] = {cid: dict(conv) for cid, conv in (chat.get("convs") or {}).items()}
        return chat

    def usage_report(self, key):
        chat = self.chat_snapshot(key)
        return self.render({"view": "usage"}, chat)[0]

    def edit(self, key, mid, text, buttons=None):
        return owner_notice.edit_card(self.bridge.tg, owner_notice.Origin(key), mid, text, buttons=buttons)

    def refresh_safely(self, key, st, trace=None, force=False):
        trace = trace or tracing.new_trace_id()
        try:
            outcome, reason = self.refresh(key, st, force)
        except Exception as e:  # noqa: BLE001
            outcome, reason = "error", type(e).__name__
        self.due[key] = time.monotonic() + (RETRY if outcome == "error" else DEBOUNCE)
        if reason not in ("unchanged", "waiting_for_permission"):
            tracing.write_action("bridge", "group_card.refresh", outcome, reason, trace)
        return outcome, reason

    def refresh(self, key, st, force=False):
        enabled = self.authorized(st) and st.get("on", True)
        if not enabled:
            return self.pause(key, st, OFF if not st.get("on", True) else PAUSED)
        # Never create a replacement using a cached grant. A cached denial can wait for a new check.
        if not st.get("mid") and self.permissions.get(key):
            self.checked.pop(key, None)
        permitted = self.permission(key)
        if permitted is None:
            return "error", "permission_unavailable"
        if not permitted:
            return self.pause(key, st, PAUSED)
        mid = st.get("mid")
        if not mid:
            if st.get("sending"):
                return "refused", "send_unconfirmed"
            st["sending"] = True
            self.save()
            answer = owner_notice.send_card(self.bridge.tg, owner_notice.Origin(key), PLACEHOLDER)
            mid = pinned_card.message_id(answer)
            if mid or (answer and 400 <= (answer.get("error_code") or 0) < 500):
                st.update(mid=mid, pinned=False, sending=False, digest=None, paused_as=None)
                self.save()
            if not mid:
                moved = (answer or {}).get("parameters", {}).get("migrate_to_chat_id")
                if group_id(moved):
                    self.migrate(key, str(moved))
                return "error", "send_failed"
        if not st.get("pinned") or st.get("repin"):
            if st.pop("unpin_confirmed", False):
                self.save()
            answer = owner_notice.pin(self.bridge.tg, owner_notice.Origin(key), mid)
            if not pinned_card.ok(answer):
                return self.api_failure(key, st, answer, "pin_failed")
            st.update(pinned=True, settled=False, repin=False)
            self.save()

        # A missed membership change is picked up even on a quiet chat. Recheck message existence then too.
        verify = self.edited_check.get(key) != self.checked[key]
        was_pinned = st.get("digest") is not None
        draft = dict(st)
        text, buttons = self.render(draft, self.chat_snapshot(key), key)
        digest = hashlib.sha256(json.dumps([text, buttons]).encode()).hexdigest()
        if not force and not verify and digest == st.get("digest"):
            return "ok", "unchanged"
        answer = self.edit(key, mid, text, buttons)
        if not pinned_card.edit_ok(answer):
            return self.api_failure(key, st, answer, "edit_failed")
        changed = digest != st.get("digest")
        if changed:
            st.update(draft, digest=digest, paused_as=None)
            self.save()
        if verify and was_pinned and not force:
            answer = owner_notice.chat_info(self.bridge.tg, owner_notice.Origin(key))
            if not pinned_card.ok(answer):
                return self.api_failure(key, st, answer, "pin_check_failed")
            # An empty list can be inferred, but a different latest pin tells
            # us nothing about whether this message is still pinned.
            if not (answer.get("result") or {}).get("pinned_message"):
                answer = owner_notice.pin(self.bridge.tg, owner_notice.Origin(key), mid)
                if not pinned_card.ok(answer):
                    return self.api_failure(key, st, answer, "repin_failed")
                changed = True
        self.edited_check[key] = self.checked[key]
        return "ok", "updated" if changed else "unchanged"

    def api_failure(self, key, st, answer, reason):
        moved = (answer or {}).get("parameters", {}).get("migrate_to_chat_id")
        if group_id(moved):
            self.migrate(key, str(moved))
        elif pinned_card.gone(answer):
            st.update(mid=None, pinned=False, digest=None)
            self.save()
        elif answer and answer.get("error_code") in (400, 403):
            self.checked.pop(key, None)
        return "error", reason

    def pause(self, key, st, text):
        if st.get("settled") or not st.get("mid"):
            return "ok", "waiting_for_permission"
        mid = st["mid"]
        # A lost pin response can leave the tracked message pinned in Telegram.
        unpinned = st.get("unpin_confirmed", False)
        if not unpinned:
            answer = owner_notice.unpin(self.bridge.tg, owner_notice.Origin(key), mid)
            desc = pinned_card.description(answer)
            unpinned = (pinned_card.ok(answer) or pinned_card.gone(answer)
                        or "message to unpin not found" in desc or "message is not pinned" in desc)
            if unpinned:
                st.update(pinned=False, unpin_confirmed=True)
                self.save()
        if st.get("paused_as") != text:
            answer = self.edit(key, mid, text)
            if not pinned_card.edit_ok(answer):
                return self.api_failure(key, st, answer, "pause_failed")
        st.update(settled=unpinned, paused_as=text, view="main", page=0, revision=None, digest=None)
        self.save()
        return ("ok", "paused") if unpinned else ("error", "unpin_failed")

    def command(self, key, st, body, trace, migrated=False):
        args = body["text"].lower().split()[1:]
        if args not in ([], ["on"], ["off"]):
            if not migrated:
                text = notice("❓ Unknown /overview option", "Use /overview, /overview on or /overview off.")
                owner_notice.send_text(self.bridge.tg, owner_notice.Origin(int(key)), text)
            return "refused", "bad_option"
        if args:
            incoming = order(body)
            if incoming <= st.get("command_at", BEFORE_EVENTS):
                return "refused", "older_command"
            st.update(on=args == ["on"], settled=False, command_at=incoming)
            if args == ["off"]:
                st.update(sending=False, repin=False)
            elif not migrated:
                # getChat only exposes the newest pin by sending date. Reassert
                # this message's pin even if another message is still pinned.
                st["repin"] = True
            self.save()
            self.checked.pop(key, None)
            self.due.pop(key, None)
        if migrated:
            return "ok", "applied_after_migration" if args else "moved"
        outcome, reason = self.refresh_safely(key, st, trace)
        hint = "/overview on or /overview off switches it."
        if st.get("sending"):
            status = "delivery unconfirmed"
            hint = "If the card appeared, delete it. Then send /overview off and /overview on."
        elif not st.get("on", True):
            status = "off"
            if outcome == "error":
                hint = "The bridge will retry cleanup."
        elif outcome == "error":
            status = "waiting to retry"
        elif st.get("pinned") and st.get("digest"):
            status = "on"
        else:
            status = "waiting for permission"
            hint = "Grant the bot permission to pin messages in this group."
        text = notice("📌 Conversation card", ("Status", status), hint)
        owner_notice.send_text(self.bridge.tg, owner_notice.Origin(int(key)), text)
        return outcome, reason if outcome != "ok" else status.replace(" ", "_")

    def tap(self, key, st, body, trace, *, change=None):
        if (not self.authorized(st) or not st.get("on", True) or not st.get("pinned") or not st.get("revision")
                or body.get("message_id") != st.get("mid") or body.get("revision") != st.get("revision")):
            return "refused", "stale_card"
        view, action = st.get("view", "main"), body.get("action")
        target = body.get("target")
        context = st.get("context") or []
        todo_context = context[4] if len(context) > 4 and isinstance(context[4], list) else []
        listed = todo_context[2] if view == "todos" and len(todo_context) > 2 else []
        if not ((view == "main" and action in ("conversations", "usage", "todos")) or
                (view != "main" and action == "back") or
                (view == "conversations" and action == "go" and target in context[1]) or
                (view == "todos" and action == "open" and target in listed) or
                (view == "todos" and action == "page" and str(target or "").isdigit()) or
                (view == "todo" and action in ("clear", "resend") and target and target == st.get("todo"))):
            return "refused", "stale_menu"
        self.checked.pop(key, None)
        if self.permission(key) is not True:
            self.refresh_safely(key, st, trace)
            return "refused", "pin_not_allowed"
        if action == "go":
            if not self.bridge.switch_to(int(key), target, menu=context[:2], change=change):
                return "refused", "switch_refused"
            if change:
                change.finish("ok")
        if action in ("clear", "resend"):
            item = self.todos.get(target)
            if not item or item.get("chat") != key or item.get("state") != "open":
                return "refused", "stale_todo"
            if action == "clear":
                outcome, reason = self.clear_todo(target, trace)
                tracing.write_action("bridge", "group_card.todo_clear", outcome, reason, trace, via="pin",
                                     task_id=item["task"], occurrence=target)
            else:
                self.send_todo_card(target, trace)
        if action == "page":
            st["page"] = int(target)
        elif action == "open":
            st.update(view="todo", todo=target)
        elif action == "todos" or (action == "back" and view == "todo") or action == "clear":
            st.update(view="todos", page=0 if action == "todos" else st.get("page", 0))
        elif action != "resend":
            st.update(view=action if action in ("conversations", "usage") else "main")
        st["revision"] = None
        self.save()
        return self.refresh_safely(key, st, trace, force=True)

    # To-dos ------------------------------------------------------------------

    def mark_task(self, task_id):
        """A to-do firing counts like a finished scheduled task for the host's idle clock (lib/idle_stop.py)."""
        bridge, now = self.bridge, int(time.time())
        with bridge.cond:
            bridge.mark(idle_stop.on_task_queued(bridge.marker, task_id, 0, now))
            bridge.mark(idle_stop.on_turn_done(bridge.marker, "task", task_id,
                                               not bridge.pending and not getattr(bridge, "running", None), now))

    def todo_fire(self, body, trace):
        """A confirmed to-do fired (wake-bot tasks.todo_body): one occurrence per (task, due), its card sent once.
        A card that got nowhere raises TodoNotSent, so the queue delivers the firing again; a firing seen before
        (retry, re-delivery, restart) is acknowledged without a second card or occurrence, cleared or not."""
        chat, item = todos.parse(body)
        if chat is None:
            return "refused", item
        oid = todos.occurrence_id(item["task"], item["due"])
        known = self.todos.get(oid)
        if known and not (known.get("state") == "open" and known.get("delivery") == "failed"):
            if known.get("delivery") == "pending":  # stopped between send and save: the card may be out
                known["delivery"] = "unknown"
                self.todos.save()
            return "ok", "duplicate"
        if not known:
            moved = self.cards.get(chat, {}).get("moved")
            if moved:
                item.pop("chat_title", None)
            item.update(chat=moved or chat, state="open", mids=[], fired_at=int(time.time()))
            self.todos.items[oid] = known = item
        known["delivery"] = "pending"
        self.todos.save()
        self.mark_task(known["task"])
        sent = self.send_todo_card(oid, trace, fire=True)
        self.due.pop(known["chat"], None)
        if not sent:
            raise TodoNotSent()
        return "ok", "fell_back" if known["delivery"] == "fell_back" else "delivered"

    def send_todo_card(self, oid, trace, fire=False):
        """The occurrence's own card (delivery or the menu's Resend) with its Clear button. -> sent or not."""
        item = self.todos.items[oid]
        sent = chat_delivery.send(self.bridge.tg, int(item["chat"]), todos.card_text(item, self.bridge.tb.TIMEZONE),
                                  self.bridge.owner, ("todo", item["task"]), report_what=("task", item["task"]),
                                  group_title=item.get("chat_title"), trace_id=trace, buttons=todos.clear_button(oid))
        if sent.ids:
            if sent.chat_id != item["chat"]:
                self.due.pop(item["chat"], None)
                item.update(chat=sent.chat_id, mids=[])
                item.pop("chat_title", None)
            for mid in sent.ids[-1:]:  # the buttons are on the last part
                self.todos.add_card(oid, mid)
        if fire:
            item["delivery"] = ("failed" if not sent.ids else "fell_back" if sent.fell_back else "sent")
        self.todos.save()
        tracing.write_action("bridge", "group_card.todo_card", "ok" if sent.ids else "error",
                             ("fell_back" if sent.fell_back else "moved" if sent.moved_to else None) if sent.ids
                             else "send_failed", trace, task_id=item["task"], occurrence=oid,
                             fire=fire, recurring=bool(item.get("recurring")))
        return bool(sent.ids)

    def todo_clear(self, body, trace):
        """Clear on a to-do's own card: the owner's tap, on a card this occurrence lists, in its own chat."""
        if not self.owner(body):
            return "refused", "not_owner"
        oid = body.get("occurrence")
        item = self.todos.get(oid) if isinstance(oid, str) and todos.OCCURRENCE.fullmatch(oid) else None
        if not item:
            return "refused", "unknown_todo"
        if str(body.get("chat_id")) != item.get("chat"):
            return "refused", "other_chat"
        if body.get("message_id") not in (item.get("mids") or []):
            return "refused", "stale_card"
        return self.clear_todo(oid, trace)

    def clear_todo(self, oid, trace):
        """Saved as cleared first (a repeat, retry or restart never brings it back), then every card it lists is
        marked and loses its button (a gone message is fine), then the group's pin refreshes."""
        item = self.todos.items[oid]
        if item.get("state") == "cleared":
            return "ok", "already_cleared"
        item.update(state="cleared", cleared_at=int(time.time()))
        self.todos.save()
        text = todos.cleared_text(item, self.bridge.tb.TIMEZONE)
        for mid in item.get("mids") or []:
            self.edit(item["chat"], mid, text)
        st = self.cards.get(item["chat"])
        if st and st.get("view") == "todo" and st.get("todo") == oid:
            st.update(view="todos", revision=None)
            self.save()
        self.due.pop(item["chat"], None)
        return "ok", "cleared"


def tick(bridge):
    cards = getattr(bridge, "group_cards", None)
    if cards:
        cards.tick()
