"""fakechat: a made-up chat platform for tests (never shipped), and the reference for a new platform's adapters
(docs/architecture/chat-channels.md "Adding a platform").

Everything a platform does lands in one World: its users, its chats and every message shown in them, in order.

Wake-bot Lambda side (World.install() puts the adapters in the ports' tables):
- inbound(update): the platform's event (a dict) -> inbound.Message, like telegram_inbound.parse.
- Webhook.handle(update): the entry next to telegram_bot.py: a tap -> handler.handle_tap, else inbound_rules.handle.
- Chats: chats.ADAPTERS["fakechat"] (parse, private, title, owner_chats, owner_in, state).
- Cards: cards.ADAPTERS["fakechat"]: shows every cards.Card in the chat with fake message ids and answers with
  cards.Sent; tap answers (toast, ack, finish, clear) are shown too; bridge_body is a tap's chat-queue body.
- World.tap(message, label, actor): a tap on a shown card's action, or on a host answer's button (a neutral
  owner_notice.CommandButton: New Conversation / Switch model ▸) -> the cards.Tap the platform's event would parse to.

Host side:
- Channel: a turn_channel.TurnChannel (owner_notice.NoticeChannel included) showing texts, answers, cards and their
  edits, with references scoped to the platform. Its platform is a class attribute, so a test can make a second
  platform from it (the e2e test's "otherchat").

Ids are opaque text: chats "dm-<user>" (one-to-one) and "room-..." (groups), messages "m1", "m2", ... User ids are
text too (the e2e test's default owner has digits only; TextOwnerTest uses "U-ann"). World.moves: a chat that has a
new id (old -> new): the host's send there is refused with the new id, and the Lambda's chat state says so. Anything a step needs and the fake
doesn't do is noted in World.unsupported (a test asserts it stays empty), never sent anywhere else.
"""

from dataclasses import dataclass, field
import itertools
import threading
import time

PLATFORM = "fakechat"
LABEL = "Fakechat"


@dataclass
class Shown:
    """One message in a chat. by: "lambda" (a wake-bot card or answer) or "host" (a bridge notice or answer)."""

    id: str
    chat: str
    by: str
    kind: str  # "card", "answer", "text", "toast"
    text: str
    actions: tuple = ()  # rows of cards.Action (by="lambda") or of host buttons (owner_notice.CommandButton)
    at: int = 0
    style: str = ""
    results: list = field(default_factory=list)  # lines a tap appended
    buttons_removed: bool = False


class World:
    def __init__(self, owner, others=(), clock=None):
        self.owner, self.others = owner, tuple(others)
        self.chats = {f"dm-{owner}": {"members": {owner}, "title": None}}
        self.messages, self.toasts, self.unsupported = [], [], []
        self.moves = {}  # chat -> its new id (a group the platform moved)
        self.ids = itertools.count(1)
        self.clock = clock or time.time
        self.lock = threading.Lock()

    # The platform's own state ------------------------------------------------------------------------------------

    def dm(self, user=None):
        return f"dm-{user or self.owner}"

    def add_room(self, room, title, members):
        self.chats[room] = {"members": set(members), "title": title}

    def show(self, chat, by, kind, text, actions=(), style=""):
        if chat not in self.chats:
            raise LookupError(f"fakechat has no chat {chat!r}")
        with self.lock:
            shown = Shown(f"m{next(self.ids)}", chat, by, kind, text, tuple(actions), int(self.clock()), style)
            self.messages.append(shown)
        return shown

    def message(self, message_id):
        return next(m for m in self.messages if m.id == message_id)

    def find(self, chat, message_id):
        """The message shown in chat with that id, or None."""
        return next((m for m in self.messages if m.chat == chat and m.id == message_id), None)

    def in_chat(self, chat, by=None):
        return [m for m in self.messages if m.chat == chat and (by is None or m.by == by)]

    def not_done(self, what):
        self.unsupported.append(what)
        raise NotImplementedError(f"fakechat doesn't do {what}")

    # Lambda side -------------------------------------------------------------------------------------------------

    def install(self, stack):
        """Put the Lambda adapters in the ports' tables for the life of stack (contextlib.ExitStack)."""
        import sys
        from unittest import mock

        import cards
        import chats

        stack.enter_context(mock.patch.dict(sys.modules, {"fakechat_chats": Chats(self),
                                                          "fakechat_cards": Cards(self)}))
        stack.enter_context(mock.patch.dict(chats.ADAPTERS, {PLATFORM: "fakechat_chats"}))
        stack.enter_context(mock.patch.dict(cards.ADAPTERS, {PLATFORM: "fakechat_cards"}))

    def inbound(self, update):
        """The platform's event -> inbound.Message (only text messages: files, reactions and edits aren't modelled)."""
        import chats
        import inbound

        chat = update["chat"]
        return inbound.Message(actor=update["user"], destination=chats.Destination(PLATFORM, chat),
                               text=update.get("text") or "", message_id=update.get("id"), date=update.get("date"),
                               order=update.get("seq"), group=not chat.startswith("dm-"))

    def tap(self, message_id, label, actor):
        """The actor taps the action labelled `label` on a shown message -> cards.Tap, as the adapter would parse it.
        A Lambda card's action is a cards.Action; a host button is a neutral (command, label) pair
        (owner_notice.CommandButton), whose tap data is what the Lambda takes for that command
        (bridge_taps.reply_data: the fake knows no Telegram callback data)."""
        import bridge_taps
        import cards

        shown = self.message(message_id)
        button = next(a for row in shown.actions for a in row if a.label == label)
        action = button if isinstance(button, cards.Action) else self.host_action(button, bridge_taps)
        data = ":".join(p for p in (action.kind, action.action, action.request_id, action.token) if p)
        labels = tuple(a.label for row in shown.actions for a in row if a == button)
        return cards.Tap(kind=action.kind, action=action.action, request_id=action.request_id, token=action.token,
                         actor=actor, destination=shown.chat, message=shown.id, text=shown.text, shown_at=shown.at,
                         labels=labels, markup=cards.TITLED if shown.style == cards.TITLED else cards.PLAIN, data=data,
                         place=cards.PRIVATE if shown.chat.startswith("dm-") else cards.GROUP, platform=PLATFORM)


    def host_action(self, button, bridge_taps):
        """A host button (owner_notice.CommandButton) as the cards.Action its tap carries to the Lambda."""
        import cards

        if button.command not in ("new", "switch_menu", "switch_back", "switch_model"):
            self.not_done(f"a tap on the host's {button.command!r} button")
        kind, action, *token = bridge_taps.reply_data(button.command, button.token).split(":", 2)
        return cards.Action(button.label, kind, action, "", *token)


class Webhook:
    """The Lambda entry for fakechat, next to telegram_bot.py: the platform has already authenticated the event."""

    def __init__(self, world):
        self.world = world

    def handle(self, update, headers=None):
        import handler
        import inbound_rules

        if "tap" in update:
            return handler.handle_tap(update["tap"])
        return inbound_rules.handle(self.world.inbound(update), headers or {})


class Chats:
    """chats.py's adapter: a chat id is the text of an existing chat; one-to-one chats start with "dm-"."""

    def __init__(self, world):
        self.world = world

    def parse(self, value):
        import chats

        text = str(value if value is not None else "")
        return chats.Destination(PLATFORM, text) if text in self.world.chats else None

    def private(self, destination):
        return str(destination).startswith("dm-")

    def title(self, destination):
        return (self.world.chats.get(str(destination)) or {}).get("title")

    def owner_chats(self):
        return [self.parse(self.world.dm())]

    def owner_in(self, destination):
        return self.world.owner in (self.world.chats.get(str(destination)) or {}).get("members", ())

    def state(self, destination, *, follow=True):
        import chats

        chat = self.world.chats.get(str(destination))
        new = self.world.moves.get(str(destination))
        if new:
            return chats.State(title=(chat or {}).get("title"), reachable=False,
                               moved_to=chats.Destination(PLATFORM, new), error="chat moved")
        return chats.State(title=(chat or {}).get("title"), reachable=chat is not None,
                           error=None if chat else "chat not found")


class Cards:
    """cards.py's adapter: cards and command answers are shown in the chat; a tap's answer is shown or recorded."""

    def __init__(self, world):
        self.world = world

    def send(self, card):
        import cards

        try:
            shown = self.world.show(str(card.destination), "lambda", "card", card.text, card.actions, card.style)
        except LookupError as e:
            return cards.Sent(False, error=str(e), refused=True)
        return cards.Sent(True, shown.id)

    try_send = send

    def reply(self, card):
        import handler

        self.send(card)
        return handler.http(200, "ok")

    def answer_long(self, destination, text):
        import cards

        return self.reply(cards.Card(destination, text, style=cards.TITLED))

    def toast(self, tap, text):
        import cards

        self.world.toasts.append((tap.message, tap.actor, text))
        return cards.Sent(True)

    def ack(self, tap, text):
        import handler

        self.toast(tap, text)
        return handler.http(200, "ok")

    def finish(self, tap, line):
        import handler

        shown = self.world.message(tap.message)
        shown.results.append(line)
        shown.buttons_removed = True
        return handler.http(200, "ok")

    def clear(self, tap):
        import handler

        self.world.message(tap.message).buttons_removed = True
        return handler.http(200, "ok")

    def authentic(self, tap):
        return True  # the webhook entry authenticated the event

    def bridge_chat(self, tap):
        """The tapped message's chat as the bridge names it: a fakechat chat id is its destination."""
        return tap.destination

    def bridge_body(self, tap, *, about_card=True, copy_buttons=False, **extra):
        """A chat-queue body about the tapped message (telegram_bot.chat_body's), naming the platform as a fakechat
        chat message's body does, so the bridge answers on fakechat."""
        import handler

        if copy_buttons:
            self.world.not_done("cards.bridge_body(copy_buttons=True)")
        if not about_card:
            return {"chat_id": tap.destination, "user_id": tap.actor, "text": "", **extra, "platform": PLATFORM}
        return handler.bridge_message(tap.destination, tap.actor, "", tap.message, tap.shown_at, **extra,
                                      platform=PLATFORM)

    def __getattr__(self, name):  # route, tell_moved, edit_sent, clear_sent, append_result, ...
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *args, **kwargs: self.world.not_done(f"cards.{name}")


class Channel:
    """The host's turn_channel.TurnChannel for fakechat: what the bridge sends is shown in the World. Texts, answers and
    notices are shown by "host"; cards (send_card, edit_card, finish_card) too, as kind "card", and every send returns
    references scoped to this platform (text_turn.MessageRef, owner_notice.CardResult)."""

    platform, label, download_limit = PLATFORM, LABEL, 1024 * 1024
    groups = None  # Telegram's group and pin helper (TelegramGroups): fakechat has none

    def __init__(self, world):
        self.world = world

    def chat(self, destination):
        from chat import owner_notice
        from chat.text_turn import Destination

        chat = destination.chat if isinstance(destination, owner_notice.Origin) else destination
        if isinstance(chat, Destination):
            assert chat.platform == self.platform, chat
            chat = chat.chat_id
        if not isinstance(chat, str):
            raise TypeError(f"not a {self.platform} destination: {destination!r}")
        return chat

    def destination(self, chat):
        from chat.text_turn import Destination

        return Destination("fake-install", self.platform, chat)

    def send_text(self, destination, text, *, trace_id=None, reply_to=None, buttons=None, markdown=False,
                  silent=False, title=None):
        from chat import owner_notice

        chat = self.chat(destination)
        if chat in self.world.moves:  # refused, naming the new id (as Telegram's migrate_to_chat_id)
            return owner_notice.Delivery(None, self.destination(chat), failure=owner_notice.SendFailure(
                "chat moved", "migrated", self.world.moves[chat]))
        shown = self.world.show(chat, "host", "text", text, tuple(buttons or ()))
        return owner_notice.Delivery([shown.id], self.destination(chat))

    def send_answer(self, destination, text, *, reply_to=None, buttons=None, process=None):
        from chat import turn_channel

        text = process.joined if process else text  # no collapsible block: the joined text
        shown = self.world.show(self.chat(destination), "host", "answer", text)
        shown.actions = (tuple(buttons),) if buttons else ()  # one row on its one part
        return turn_channel.Answer([shown.id], [{"id": shown.id, "text": text, "html": False}])

    def edit_text(self, destination, message_id, text, *, html=False, buttons=None):
        shown = self.world.message(message_id)
        shown.text, shown.actions = text, tuple(buttons or ())
        return True

    def edit_buttons(self, destination, message_id, buttons=None):
        """None removes the buttons; host CommandButtons (one row, or rows of them) replace them."""
        shown = self.world.message(message_id)
        if not buttons:
            shown.buttons_removed = True
            return True
        rows = buttons if isinstance(buttons[0], (list, tuple)) else [buttons]
        shown.actions, shown.buttons_removed = tuple(tuple(row) for row in rows), False
        return True

    # Cards: one unsplit message each, edited in place.

    def render_card(self, text):
        return text  # fakechat shows Markdown as it is

    def card_result(self, chat, shown=None, error=None):
        from chat import owner_notice
        from chat.text_turn import MessageRef

        ref = MessageRef(self.destination(chat), shown.id) if shown else None
        return owner_notice.CardResult(ok=shown is not None, message=ref, moved_to=None, missing=error is not None,
                                       definitively_refused=error is not None, recheck_permission=False,
                                       description=error)

    def send_card(self, destination, text, *, markdown=False):
        chat = self.chat(destination)
        try:
            return self.card_result(chat, self.world.show(chat, "host", "card", text))
        except LookupError as e:
            return self.card_result(chat, error=str(e))

    def edit_card(self, destination, message_id, text, *, markdown=False, buttons=None):
        chat = self.chat(destination)
        shown = self.world.find(chat, str(message_id))
        if shown is None:
            return self.card_result(chat, error="message not found")
        shown.text, shown.actions = text, tuple(buttons or ())
        return self.card_result(chat, shown)

    def edit_notice(self, message, text):
        shown = self.world.find(self.chat(message.destination), message.message_id)
        if shown is not None:
            shown.text = text
        return shown is not None

    def finish_card(self, message, text, footer, *, presentation=None):
        shown = self.world.find(self.chat(message.destination), message.message_id)
        if shown is not None:
            shown.text, shown.buttons_removed = f"{text}\n\n{footer}", True
        return shown is not None

    def typing_while(self, destination, stop):
        stop.wait()

    def message_ref(self, destination, message_id):
        from chat.text_turn import MessageRef

        return MessageRef(self.destination(self.chat(destination)), str(message_id))

    def download(self, file_id, out):
        raise ValueError("fakechat has no files")

    def __getattr__(self, name):  # send_file, send_dev, dev_route, ...
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *args, **kwargs: self.world.not_done(f"channel.{name}")
