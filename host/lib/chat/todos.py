"""The owner's fired to-dos (`agent-tasks create --todo`): one record per occurrence until the owner clears it.

The wake-bot Lambda queues {"group_card_event": "todo_fire", "todo": {id, text, summary, due, recurring}} when a
confirmed to-do fires (src/tasks.py todo_body); no agent runs. The group card worker (lib/chat/group_cards.py, the
only writer of this file) records the occurrence, sends its card (title, due time, the text, a Clear button) to the
task's chat and lists it on that group's pinned card (To-dos menu) until it is cleared.

- An occurrence is keyed by (task id, scheduled time): a webhook or Scheduler retry, an SQS re-delivery or a restart
  never makes a second one, and a cleared one stays cleared (its record is kept KEEP_CLEARED_DAYS as a tombstone).
- A recurring to-do's next firing is a new occurrence: clearing one never touches another.
- Open occurrences never expire; the Lambda's deleted one-time schedule doesn't matter here.
- Clear comes from the card itself (handler.py "todo:clear:<occurrence>", only for a card this file lists for that
  occurrence in that chat) or from the pinned card's To-dos menu (that group's own items only).
Metadata only in traces (ids, counts, reason codes); the text stays in this file and the cards.
"""

import hashlib
import json
import pathlib
import re
import time
from datetime import datetime, timezone

import host_config
from chat.telegram_format import notice

STATE = pathlib.Path.home() / ".local/state/remote-agent/todos.json"
KEEP_CLEARED_DAYS = 14
PAGE = 5  # items per page of the To-dos menu
MAX_TEXT = 1000  # the Lambda's TODO_MAX_TEXT
MAX_CARDS = 10  # card message ids kept per occurrence (delivery + resends)
TASK_ID = re.compile(r"t[0-9a-f]{4}")
OCCURRENCE = re.compile(r"[0-9a-f]{12}")
DUE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
CLEARED = "✅ Cleared"


def occurrence_id(task_id, due):
    return hashlib.sha256(f"{task_id}|{due}".encode()).hexdigest()[:12]


def parse(body):
    """A todo_fire body -> (chat id str, fields) or (None, reason code)."""
    todo, chat = body.get("todo"), body.get("chat_id")
    if not isinstance(todo, dict):
        return None, "bad_todo"
    try:
        chat = int(chat)
    except (TypeError, ValueError):
        return None, "bad_chat"
    tid, due, text = todo.get("id"), todo.get("due"), todo.get("text")
    if not (isinstance(tid, str) and TASK_ID.fullmatch(tid) and isinstance(due, str) and DUE.fullmatch(due)
            and isinstance(text, str) and text.strip()):
        return None, "bad_todo"
    summary = todo.get("summary") if isinstance(todo.get("summary"), str) else ""
    return str(chat), {"task": tid, "due": due, "text": text.strip()[:MAX_TEXT], "summary": summary[:200],
                       **({"chat_title": todo["chat_title"]} if isinstance(todo.get("chat_title"), str) else {}),
                       "recurring": todo.get("recurring") is True}


def due_local(item, zone, fmt="%a %b %-d %H:%M %Z"):
    when = datetime.strptime(item["due"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return when.astimezone(host_config.zone(zone)).strftime(fmt)


def card_text(item, zone):
    """The to-do's own card (delivery and resend): docs/STYLE.md notice, the text in full."""
    return notice("⏰ To-do", ("Task", item["task"]), ("Due", due_local(item, zone)), item["text"])


def cleared_text(item, zone):
    return f"{card_text(item, zone)}\n\n{CLEARED}"


def clear_button(oid):
    return [("Clear", f"todo:clear:{oid}")]


def short(text, n=60):
    line = " ".join(text.split())
    return line if len(line) <= n else line[:n].rsplit(" ", 1)[0] + "…"


class Store:
    def __init__(self, path=None):
        self.path = pathlib.Path(path or STATE)
        try:
            data = json.loads(self.path.read_text())
            self.items = data.get("items") if isinstance(data, dict) and isinstance(data.get("items"), dict) else {}
        except (OSError, ValueError):
            self.items = {}

    def save(self):
        cutoff = time.time() - KEEP_CLEARED_DAYS * 86400
        self.items = {k: v for k, v in self.items.items()
                      if not (v.get("state") == "cleared" and (v.get("cleared_at") or 0) < cutoff)}
        host_config.write_json(self.path, {"items": self.items})

    def get(self, oid):
        return self.items.get(oid) if isinstance(oid, str) else None

    def open_in(self, chat):
        """Open occurrences delivering to chat, oldest due first."""
        return sorted(((k, v) for k, v in self.items.items() if v.get("chat") == str(chat) and v.get("state") == "open"),
                      key=lambda kv: (kv[1].get("due") or "", kv[0]))

    def add_card(self, oid, mid):
        item = self.items[oid]
        item["mids"] = [*(item.get("mids") or []), int(mid)][-MAX_CARDS:]

    def migrate(self, old, new):
        """A group became a supergroup: its occurrences follow; old message ids mean nothing in the new chat."""
        moved = 0
        for item in self.items.values():
            if item.get("chat") == str(old):
                item.update(chat=str(new), mids=[])
                item.pop("chat_title", None)
                moved += 1
        return moved
