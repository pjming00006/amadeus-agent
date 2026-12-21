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
    """Only App Server supplies live items. Exec completions belong to the ordered parser."""

    def __init__(self, limit):
        self.limit = limit
        self.numbers = {}
        self.key = None
        self.finished = False

    def update(self, event, selected, completed):
        kind, key = event.get("type"), event.get("id")
        if selected or kind in ("turn.completed", "turn.failed"):
            self.finished = True  # no previews from the ordered transcript, including exec fallback
        if self.finished:
            return None
        if kind == "item.restricted" and key in self.numbers:
            if key == self.key:
                self.key = None
                self.text = self.sent = ""
            return self.numbers[key], None
        if kind in ("item.started", "item.completed"):
            self.key = None  # tool boundary
        if kind == "item.preview":
            if key not in self.numbers:
                if len(self.numbers) >= self.limit:
                    return None
                self.numbers[key] = len(self.numbers) + 1
            elif not event["done"]:
                self.key = None
                return None
            text = event["text"]
            if event["done"]:
                if key == self.key:
                    self.key = None
                    if self.sent and text.startswith(self.sent):
                        return self.numbers[key], self.sent
                if len(text) <= 4096 and text.strip() and public_text.allowed(text):
                    return self.numbers[key], text
            else:
                self.key, self.text, self.sent = key, text, ""
        elif kind == "item.delta" and self.key and key == self.key:
            delta = event.get("delta")
            if not isinstance(delta, str) or len(self.text) + len(delta) > 4096:
                self.key = None
                return None
            self.text += delta
            if public_text.blocked(self.text):
                self.key = None
            elif delta and self.text.strip() and public_text.ready(self.text, partial=True):
                self.sent = self.text
                return self.numbers[key], self.text
        return None
