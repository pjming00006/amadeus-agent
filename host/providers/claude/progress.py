"""Select public Claude content. Multiple assistant events may share a message ID."""

from chat import public_text


def boundary(event):
    """A top-level tool result starts a new model call with a fresh assistant message."""
    if event.get("type") != "user" or event.get("parent_tool_use_id", False) is not None or event.get("agent_id"):
        return False
    message = event.get("message") or {}
    return message.get("role") == "user" and any(
        isinstance(block, dict) and block.get("type") == "tool_result" for block in message.get("content", ()))


def excluded(event):
    return (event.get("parent_tool_use_id", False) is not None or event.get("agent_id")
            or event.get("error") or event.get("aborted") or event.get("isSynthetic")
            or event.get("is_error") or event.get("isMeta") or event.get("isApiErrorMessage")
            or event.get("is_api_error_message") or event.get("api_error"))


def assistant(message):
    return message.get("role") == "assistant" and message.get("model") != "<synthetic>"


def progress(event):
    if event.get("type") != "assistant":
        return None
    message = event["message"]
    key = message.get("id")
    if not key:
        raise ValueError("missing message identity")
    if excluded(event) or not assistant(message):
        return key, None, None
    blocks = message.get("content")
    if not isinstance(blocks, list) or not all(isinstance(b, dict) and isinstance(b.get("type"), str) for b in blocks):
        return key, None, None
    texts = [block.get("text") for block in blocks if block["type"] == "text"]
    if not all(isinstance(text, str) for text in texts):
        return key, None, None
    text = "".join(texts)
    # Even a single block can follow another event with the same ID. Screen it
    # before joining erases a line start or word boundary. A private block also
    # leaves the ordered answer short of the event count required for recovery.
    if any(public_text.blocked(block) for block in texts):
        if any(public_text.private_block(block) for block in texts):
            return key, None, None
        return key, None, text
    return key, text, text


class Partials:
    """One main-session stream at a time. Never use partials to construct the durable reply."""

    def __init__(self, limit):
        self.limit = limit
        self.seen = set()
        self.session = self.key = None
        self.finished = False

    def update(self, event, selected, completed):
        kind = event.get("type")
        if kind == "result":
            self.finished = True
        if self.finished or event.get("parent_tool_use_id") or event.get("agent_id"):
            return None
        if kind == "system" and event.get("subtype") == "init":
            self.session = event.get("session_id")
        if kind == "user" or (kind == "system" and event.get("subtype") in ("init", "compact_boundary", "api_retry")):
            self.key = None
        if selected and self.key:
            # Claude emits a complete assistant block before content_block_stop.
            # If it corrects our prefix, defer to the completed snapshot from here on.
            key, text, _ = selected
            previous = completed.get(key, "")
            if (key != self.key or text is None or previous is None or previous + text != self.text
                    or event.get("session_id") != self.session):
                self.key = None
            self.text_block = False
        if kind != "stream_event":
            return None
        raw = event["event"]
        tag = raw["type"]
        if tag == "ping":
            return None
        session = event.get("session_id")
        if (excluded(event) or not isinstance(session, str) or not session
                or (self.session and session != self.session)):
            self.key = None
        elif tag == "message_start":
            self.start(event, raw["message"], completed)
        elif self.key:
            return self.content(event, raw)
        return None

    def start(self, event, message, completed):
        self.key = None
        key = message.get("id")
        if (not isinstance(key, str) or not 0 < len(key) <= 256 or key in self.seen or key in completed
                or len(self.seen) >= self.limit):
            return
        self.seen.add(key)
        if not assistant(message) or message.get("content") != [] or event.get("api_message_id", key) != key:
            return
        self.session, self.key = event["session_id"], key
        self.index, self.open, self.text_block = -1, False, False
        self.text = ""

    def content(self, event, raw):
        tag, index = raw["type"], raw.get("index")
        if (event.get("api_message_id", self.key) != self.key or raw.get("message_id", self.key) != self.key
                or type(index) is not int):
            self.key = None  # includes message_delta and message_stop
        elif tag == "content_block_start" and not self.open and index == self.index + 1:
            block = raw["content_block"]
            self.index, self.open = index, True
            self.text_block = block["type"] == "text"
            self.block = ""
            if self.text_block and block.get("text") != "":
                self.key = None
        elif not self.open or index != self.index:
            self.key = None
        elif tag == "content_block_stop":
            self.open = False
        elif tag == "content_block_delta":
            delta = raw["delta"]
            if self.text_block:
                if delta["type"] == "text_delta":
                    return self.append(delta["text"])
                if delta["type"] != "citations_delta":
                    self.key = None
        else:
            self.key = None
        return None

    def append(self, piece):
        if not isinstance(piece, str) or len(self.text) + len(piece) > 4096:
            self.key = None
            return None
        self.text += piece
        self.block += piece
        # Screen both the current block and the message, including joins across blocks.
        values = {self.text, self.block}
        if any(public_text.blocked(value) for value in values):
            self.key = None
        elif piece and self.text.strip() and all(public_text.ready(value, partial=True) for value in values):
            return len(self.seen), self.text
        return None
