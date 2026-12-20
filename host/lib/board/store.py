"""The open-loops board's store: one global list of short items (not one per chat), shared by every owner turn.

An item: {"id" (6 hex), "text" (one line, at most TEXT_MAX characters), "author" (owner | agent | system),
"space" (optional neutral label of a space or chat, never used to pick who sees it), "created", "updated" (epoch
seconds)}. "expires" isn't stored: it is "updated" plus the author's TTL under the owner's current settings
(board_owner_ttl_days for owner items, board_agent_ttl_days for agent and system items; "never": no expiry), so a
settings change applies at once. A host item linked by "subscription" stays until the host closes it.
Expired items are hidden on read and dropped at the next write.

The file (STORE, the agent user's state dir) is rewritten atomically under an flock (LOCK), so two turns that write
at once don't lose each other's change. At most MAX_LIVE live items: past that an add is refused until something is
closed or expires.

Who may write (policy()): the kind of turn comes from root's turn record (tracing/turn_record.current(), never
RA_TASK_KIND or another variable the agent can set):
  - an owner chat turn (no record, under one of the chat bridge's turns) and "mail" (the owner's own email): everything;
  - no record outside a chat bridge turn ("outside": a dev or review job, which reads third-party repo and PR
    content, a Remote Control session, any other process): nothing;
  - scheduled runs ("task", "followup"): close only;
  - read-only kinds ("jobfail", "checkin") and correspondent mail ("peer_mail", started by a third party's email):
    nothing;
  - "unknown" (root's records couldn't be read): nothing (fail closed).
Reading is never refused.

Settings (settings()): read once from the owner's runtime settings (ra_common/user_settings.py), inside a bridge turn
through host_config.turn_value (one read per turn). When they can't be read the defaults are used and nothing
expires (known=False), so an outage never deletes an item.
"""

import contextlib
import dataclasses
import fcntl
import json
import pathlib
import re
import secrets
import sys
import time

import host_config  # host/lib

_ROOTLIB = str(pathlib.Path(__file__).resolve().parent.parent.parent / "rootlib")
if _ROOTLIB not in sys.path:
    sys.path.append(_ROOTLIB)
from ra_common import user_settings  # noqa: E402
from ra_common.text import hidden_char  # noqa: E402

STORE = pathlib.Path.home() / ".local/state/remote-agent/open-loops.json"
TEXT_MAX = 200
MAX_LIVE = 60
DAY = 86400
AUTHORS = ("owner", "agent", "system")
ID = re.compile(r"[0-9a-f]{6}")
SPACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,63}")
PER_TURN, OWNER_TTL, AGENT_TTL = "board_items_per_turn", "board_owner_ttl_days", "board_agent_ttl_days"
WRITES = ("add", "update", "close")
ANY_WRITE = (None, "mail")  # turn kinds that may add, update and close (None: an owner chat turn)
CLOSE_ONLY = ("task", "followup")  # scheduled runs
NO_WRITE = ("jobfail", "checkin", "prsub", "peer_mail", "unknown", "outside")
WHY = {
    "task": "a scheduled run may only close items",
    "followup": "a scheduled run may only close items",
    "jobfail": "this turn investigates a failed dev job and is read-only",
    "checkin": "this check-in turn is read-only",
    "prsub": "this turn reports an event on a subscribed PR and is read-only",
    "peer_mail": "a turn started by someone else's email can't change the board",
    "unknown": "this turn's kind couldn't be checked",
    "outside": ("this isn't an owner chat turn (a dev or review job or another session); only owner chat turns, the "
                "owner's own email and scheduled runs (close only) change the board. Suggest it to the owner instead"),
}


class Refused(Exception):
    """Nothing was written. reason: a fixed code for the trace; the text is for the agent."""

    def __init__(self, reason, text):
        super().__init__(text)
        self.reason = reason


class Unreadable(Exception):
    """The board file exists but isn't a board."""


@dataclasses.dataclass(frozen=True)
class Settings:
    per_turn: int = user_settings.REGISTRY[PER_TURN].default
    owner_ttl: object = user_settings.REGISTRY[OWNER_TTL].default  # days (int) or user_settings.NEVER
    agent_ttl: object = user_settings.REGISTRY[AGENT_TTL].default
    known: bool = False  # read from the owner's settings (False: defaults, and nothing expires)


def settings(loader=None):
    """The board's three settings from one read of the owner's runtime settings (once per bridge turn)."""
    def read():
        if loader:
            store = loader()
            state, _ = store.read()
        else:
            store, state = host_config.owner_settings_snapshot()
        return Settings(store.effective(PER_TURN, state)[0], store.effective(OWNER_TTL, state)[0],
                        store.effective(AGENT_TTL, state)[0], True)

    try:
        return host_config.turn_value("board_settings", read) if loader is None else read()
    except Exception as e:  # noqa: BLE001  (storage or configuration: fall back, expire nothing)
        host_config.log(f"board: settings unavailable, using defaults: {e.__class__.__name__}")
        return Settings()


def policy(verb, kind):
    """None when a turn of `kind` (turn_record.current(): None, a recorded kind or "unknown") may run `verb`, else
    Refused."""
    if verb not in WRITES or kind in ANY_WRITE:
        return None
    if kind in CLOSE_ONLY and verb == "close":
        return None
    reason = "not_owner_turn" if kind == "outside" else "read_only" if kind in NO_WRITE else "turn_kind"
    return Refused(reason, f"Not changed: {WHY.get(kind, 'this turn may not change the board')}.")


def clean_text(text):
    """One line: whitespace runs as one space, hidden characters dropped. Refused when empty or too long."""
    flat = "".join(c for c in " ".join(str(text or "").split()) if not hidden_char(c))
    if not flat:
        raise Refused("empty_text", "Not changed: the text is empty.")
    if len(flat) > TEXT_MAX:
        raise Refused("text_too_long", f"Not changed: the text has {len(flat)} characters; keep it to {TEXT_MAX}.")
    return flat


def clean_space(space):
    if space is None:
        return None
    space = str(space).strip()
    if not SPACE.fullmatch(space):
        raise Refused("bad_space", "Not changed: a space is a short label (letters, digits, _ . : @ / -), at most "
                                   "64 characters.")
    return space


def ttl_days(author, cfg):
    return cfg.owner_ttl if author == "owner" else cfg.agent_ttl


def expires(item, cfg):
    """Epoch seconds the item expires at, or None (never, or the settings are unknown)."""
    if item.get("subscription"):
        return None  # the host closes this item when its Subscription ends
    days = ttl_days(item.get("author"), cfg)
    if not cfg.known or days == user_settings.NEVER or type(days) is not int:
        return None
    return int(item.get("updated") or 0) + days * DAY


def live(items, cfg, now):
    return [i for i in items if (expires(i, cfg) or now + 1) > now]


def ordered(items):
    """Owner items first, then the rest; each most recently updated first."""
    return sorted(items, key=lambda i: (i.get("author") != "owner", -int(i.get("updated") or 0), i.get("id") or ""))


def valid(item):
    return (isinstance(item, dict) and isinstance(item.get("id"), str) and ID.fullmatch(item["id"]) is not None
            and isinstance(item.get("text"), str) and item.get("author") in AUTHORS
            and type(item.get("created")) is int and type(item.get("updated")) is int
            and (item.get("space") is None or isinstance(item.get("space"), str)))


def public(item, cfg):
    """An item as `loops list` shows it (times UTC ISO 8601)."""
    def iso(t):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) if t is not None else None
    return {"id": item["id"], "text": item["text"], "author": item["author"], "space": item.get("space"),
            "created": iso(item["created"]), "updated": iso(item["updated"]), "expires": iso(expires(item, cfg))}


class Board:
    def __init__(self, path=None):
        self.path = pathlib.Path(path or STORE)

    def read(self):
        """Every stored item (expired ones too). A missing file: none. Unreadable when it isn't a board."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as e:
            raise Unreadable(e.__class__.__name__) from None
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise Unreadable("not_a_board")
        return [i for i in data["items"] if valid(i)]

    def items(self, cfg, now=None):
        """The live items in the order a turn shows them."""
        return ordered(live(self.read(), cfg, int(now or time.time())))

    @contextlib.contextmanager
    def _changing(self, cfg, now):
        """Yield the live items under the lock; the list as left is written back atomically."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_name(self.path.name + ".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            items = live(self.read(), cfg, now)
            yield items
            host_config.write_json(self.path, {"v": 1, "items": items}, mode=0o600, unique_temp=True)

    def _find(self, items, item_id, subscription):
        for i in items:
            if i["id"] == item_id:
                if i.get("subscription") != subscription:
                    raise Refused("managed_item", "Only the host can change its Subscription item.")
                return i
        raise Refused("not_found", f"Not changed: no open item {item_id!r} (closed, expired or never there).")

    def add(self, text, author, cfg, space=None, now=None, *, subscription=None):
        now = int(now or time.time())
        if author not in AUTHORS:
            raise Refused("bad_author", f"Not changed: author is one of {', '.join(AUTHORS)}.")
        text, space = clean_text(text), clean_space(space)
        with self._changing(cfg, now) as items:
            if len(items) >= MAX_LIVE:
                raise Refused("board_full", f"Not added: the board has {len(items)} open items (at most "
                                            f"{MAX_LIVE}). Close finished ones first.")
            ids = {i["id"] for i in items}
            item_id = secrets.token_hex(3)
            while item_id in ids:
                item_id = secrets.token_hex(3)
            item = {"id": item_id, "text": text, "author": author, "space": space, "created": now, "updated": now}
            if subscription:
                item["subscription"] = subscription
            items.append(item)
        return item

    def update(self, item_id, cfg, text=None, author=None, space=None, clear_space=False, now=None,
               *, subscription=None):
        """New text (author: whose words they are, default agent), a new or no space, or nothing: a touch that
        restarts its expiry. The author changes only with the text."""
        now = int(now or time.time())
        if text is not None:
            text, author = clean_text(text), author or "agent"
            if author not in AUTHORS:
                raise Refused("bad_author", f"Not changed: author is one of {', '.join(AUTHORS)}.")
        space = clean_space(space)
        with self._changing(cfg, now) as items:
            item = self._find(items, item_id, subscription)
            if text is not None:
                item["text"], item["author"] = text, author
            if clear_space:
                item["space"] = None
            elif space is not None:
                item["space"] = space
            item["updated"] = now
        return item

    def close(self, item_id, cfg, now=None, *, subscription=None):
        now = int(now or time.time())
        with self._changing(cfg, now) as items:
            item = self._find(items, item_id, subscription)
            items.remove(item)
        return item
