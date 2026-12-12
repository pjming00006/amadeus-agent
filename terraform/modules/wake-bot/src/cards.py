"""Owner cards, command answers and notices: the wake bot's platform-neutral send port.

Model (no chat-platform field names):
  Card    destination (an opaque id the adapter gave: the owner's private chat or a checked group), text, style
          (PLAIN: no formatting at all; TITLED: first line shown as a title; HTML: the text is HTML) and rows of
          Actions.
  Action  one button: label (shown as is), kind (the card family: "email", "task", "deploy", ...), action (a short
          verb or letter), request_id and token (request hash, nonce or signature). Empty parts are left out.
  Tap     what the adapter reports for a button tap: kind, action, request_id, token, actor (the user id that
          tapped), destination and message (where the card was), text (the card's text exactly as shown),
          shown_at (the platform's send time, if any), labels (the labels shown on every button carrying the
          tapped action) and markup (PLAIN, TITLED or FORMATTED: any formatting other than the title and the
          platform's automatic links), place (PRIVATE: a one-to-one chat with the bot, GROUP, OTHER, or "" when the
          adapter can't tell where the card is) and formatting (the platform's own formatting of the text, opaque:
          passed back to the host unread). data joins the tapped action's parts as on its button. Producers keep
          their own checks (owner, preview binding, label, expiry, signature) on these fields.

Port (this module's functions; one adapter today, telegram_cards.py): send / try_send / reply a card, answer a
command with plain text (answer; answer_long when it may not fit one message), edit or clear a card already sent,
route an approval to a checked group or the private chat (and tell a group its request moved), parse a tap, check it
came through the authenticated channel, and answer it (toast, finish the card with a result line, clear its
buttons). The bridge's own buttons (bridge_taps.py) answer with append_result (their cards keep the platform's own
link handling) and hand the tap to the host's chat queue (bridge_body; bridge_chat for a body built by hand).
Delivery is synchronous: nothing here queues or retries.
docs/architecture/chat-channels.md "Wake-bot owner cards" says what another chat adapter must provide.
"""

from dataclasses import dataclass, field

PLAIN, TITLED, HTML = "plain", "titled", "html"
FORMATTED = "formatted"
PRIVATE, GROUP, OTHER = "private", "group", "other"


@dataclass(frozen=True)
class Action:
    label: str
    kind: str
    action: str
    request_id: str = ""
    token: str = ""


@dataclass(frozen=True)
class Card:
    destination: object
    text: str
    actions: tuple = ()
    style: str = PLAIN


@dataclass(frozen=True)
class Sent:
    """A send's outcome: ok, the sent card's message id, the platform's error text, and refused: the platform
    answered and definitely refused it (as opposed to no answer, when the card may still have arrived)."""
    ok: bool
    message: object = None
    error: str | None = None
    refused: bool = False


@dataclass(frozen=True)
class Tap:
    kind: str
    action: str
    request_id: str
    token: str
    actor: str
    destination: str
    message: object
    text: str | None
    shown_at: int | None
    labels: tuple
    markup: str
    place: str = ""
    formatting: object = field(default=None, repr=False, compare=False)
    raw: object = field(default=None, repr=False, compare=False)  # the adapter's own context, never read here

    @property
    def data(self):
        """The tapped action as one string, "<kind>:<action>[:<request_id>[:<token>]]" (empty parts left out)."""
        return ":".join(part for part in (self.kind, self.action, self.request_id, self.token) if part)

    def label_is(self, *accepted):
        """The tapped button (and any other button carrying the same action) shows one of the accepted labels."""
        return bool(self.labels) and all(label in accepted for label in self.labels)

    @property
    def private(self):
        """Tapped in the actor's own private chat with the bot."""
        return bool(self.destination) and self.destination == self.actor


def actions(kind, rows, request_id="", token=""):
    """Rows of (action, label) pairs -> rows of Actions for one request."""
    return tuple(tuple(Action(label, kind, action, request_id, token) for action, label in row) for row in rows)


def _adapter():
    import telegram_cards  # the only adapter; imported lazily (it imports handler, which imports this module's users)
    return telegram_cards


def send(card):
    """Deliver a card -> Sent. A transport failure raises."""
    return _adapter().send(card)


def try_send(card):
    """Deliver a card -> Sent; never raises (no answer: ok and refused both False)."""
    return _adapter().try_send(card)


def reply(card):
    """Answer the incoming command with a card, as the response to that request."""
    return _adapter().reply(card)


def answer(destination, text):
    """reply with a plain text, its first line shown as the title."""
    return reply(Card(destination, text, style=TITLED))


def answer_long(destination, text):
    """answer, for a text that may be too long for one message (a list): the adapter splits it and keeps the order."""
    return _adapter().answer_long(destination, text)


def clear_sent(destination, message):
    """Remove the buttons of a card sent earlier (best effort is the caller's)."""
    return _adapter().clear_sent(destination, message)


def edit_sent(destination, message, text):
    """Replace the text of a card sent earlier; its buttons go."""
    return _adapter().edit_sent(destination, message, text)


def route(asked, owner):
    """(destination, group to tell, reason) for an approval asked from `asked`: that group only when it holds
    just the owner and the bot, else the owner's private chat with the check's reason code."""
    return _adapter().route(asked, owner)


def tell_moved(group):
    """The content-free notice in a group whose request went to the private chat (best effort)."""
    return _adapter().tell_moved(group)


def parse(raw, headers=None):
    """The adapter's tap event -> Tap."""
    return _adapter().parse(raw, headers)


def authentic(tap):
    """The tap came through the authenticated channel with the current credential (re-read, not cached)."""
    return _adapter().authentic(tap)


def toast(tap, text):
    """A short acknowledgement of the tap; the card stays as it is."""
    return _adapter().toast(tap, text)


def ack(tap, text):
    """toast, then the response that leaves the card and its buttons in place."""
    return _adapter().ack(tap, text)


def finish(tap, line):
    """The response that appends a result line to the tapped card and removes its buttons."""
    return _adapter().finish(tap, line)


def clear(tap):
    """The response that removes the tapped card's buttons and keeps its text."""
    return _adapter().clear(tap)


def append_result(tap, line):
    """finish for the bridge's own cards: the response that appends "\n\n<line>" to the tapped card as shown and
    removes its buttons, leaving links as the platform shows them and the length unchecked."""
    return _adapter().append_result(tap, line)


def bridge_body(tap, *, about_card=True, copy_buttons=False, **extra):
    """A chat-queue body for the host's bridge from the tap's chat and actor; about_card adds the card's own
    message reference (for a reply to it). copy_buttons keeps its controls when it is edited for a retry."""
    return _adapter().bridge_body(tap, about_card=about_card, copy_buttons=copy_buttons, **extra)


def bridge_chat(tap):
    """The tap's chat as the host's bridge names it, for a chat-queue body built by hand."""
    return _adapter().bridge_chat(tap)
