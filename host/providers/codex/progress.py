"""Public Codex messages from exec and the interactive App Server adapter."""

from chat import public_text


def public(item, kind="agent_message"):
    return (item.get("type") == kind
            and item.get("phase") in (None, "commentary", "partial_answer", "final_answer")
            and not item.get("agent_id") and not item.get("parent_tool_use_id") and not item.get("error")
            and isinstance(item.get("text"), str))


def progress(event):
    if (event.get("type") != "item.completed" or event.get("parent_tool_use_id")
            or event.get("agent_id") or event.get("error")):
        return None
    item = event["item"]
    if public(item):
        return None, item["text"], item["text"] if item.get("phase") != "commentary" else None
    return None


class Partials:
    """Only the open assistant item can grow. Completions still go through progress()."""

    def __init__(self, limit):
        self.limit = limit
        self.seen = set()
        self.key = None
        self.finished = False

    def update(self, event, selected, completed):
        kind = event.get("type")
        if kind in ("turn.completed", "turn.failed"):
            self.finished = True
        if self.finished:
            return None
        if kind in ("item.started", "item.completed"):
            previous, self.key = self.key, None
            item = event["item"]
            key = item.get("id")
            if previous and previous == key and selected and self.sent and selected[1].startswith(self.sent):
                # Re-send only the last screened snapshot. A longer completion is
                # authoritative for delivery, but mustn't reset first-answer timing.
                return len(self.seen), self.sent
            if (kind == "item.started" and public(item) and isinstance(key, str) and 0 < len(key) <= 256
                    and key not in self.seen and len(self.seen) < self.limit):
                self.seen.add(key)
                self.key, self.text, self.sent = key, item["text"], ""
        elif kind == "item.delta" and self.key and event.get("id") == self.key:
            delta = event.get("delta")
            if not isinstance(delta, str) or len(self.text) + len(delta) > 4096:
                self.key = None
                return None
            self.text += delta
            if public_text.blocked(self.text):
                self.key = None
            elif delta and self.text.strip() and public_text.ready(self.text, partial=True):
                self.sent = self.text
                return len(self.seen), self.text
        return None
