"""One public view of provider events, for the lossy preview tap and the ordered reply parser."""

import json
import os
from pathlib import Path
import runpy
import sys

HOST = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(HOST / "lib"), str(HOST / "rootlib")]
from chat import public_text  # noqa: E402

MAX_LINE = 1024 * 1024
MAX_MESSAGES = 256
MAX_TEXT = 16384


class Messages:
    """Bounded per attempt. Every datagram is self-contained, even if the last write failed."""

    def __init__(self, path):
        adapter = runpy.run_path(path)
        self.extract = adapter["progress"]
        self.partials = adapter["Partials"](MAX_MESSAGES) if "Partials" in adapter else None
        self.boundary = adapter.get("boundary")
        self.messages = {}
        self.final = None
        self.last_id = None
        self.last_blocks = []
        self.gap = False

    def missing(self):
        # Without an ID, a different event (including a child) can precede the lost
        # message's suffix. Wait for a provider boundary, never guess from ordering.
        self.messages = {key: None if isinstance(key, str) else value for key, value in self.messages.items()}
        self.last_blocks.clear()
        self.gap = True

    def accept(self, raw, *, preview=True):
        try:
            event = json.loads(raw)
            if self.gap and self.boundary and self.boundary(event):
                self.gap = False
            selected = self.extract(event)
            if preview and self.partials:
                snapshot = self.partials.update(event, selected, self.messages)
                if self.partials.finished:
                    return None
                if snapshot:
                    number, text = snapshot
                    if text is None:
                        return f"clear {number}"  # a gap blocks text, never a withdrawal
                    if not self.gap:
                        return f"partial {number} {text}"
            if selected is None:
                return None
            key, text, final = selected  # identity, optional progress, final candidate
            if key is None:
                if final is not None and not preview:
                    self.final = final  # provider-selected completed answer
                key = len(self.messages)  # completed item
            elif not isinstance(key, str) or not 0 < len(key) <= 256:
                self.missing()
                return None
            elif self.gap:
                text = None
            elif not preview and final is not None:
                # The ordered parser needs one answer independently of the optional
                # progress budget. It verifies the block count against the raw stream
                # before using this copy, so a disjoint suffix alone cannot qualify.
                if key != self.last_id:
                    self.last_id = key
                    self.last_blocks.clear()
                self.last_blocks.append(final)
            if key not in self.messages and len(self.messages) >= MAX_MESSAGES:
                return None  # never evict a blocked ID and later accept its suffix
            previous = self.messages.get(key, "")
            if text is None or previous is None or len(previous) + len(text) > MAX_TEXT:
                self.messages[key] = None
                return None
            if not text:
                return None
            value = previous + text
            # Retire progress and Earlier messages together. Only a definite
            # exclusion also disqualifies the separate final candidate.
            if public_text.blocked(value):
                if key == self.last_id and public_text.private_block(value):
                    self.last_blocks.clear()
                self.messages[key] = None
                return None
            self.messages[key] = value
            if preview and len(value) <= 4096 and value.strip():
                if public_text.ready(value, partial=isinstance(key, str)):
                    return "progress " + value
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
            self.missing()
        return None

    def result(self):
        result = {"texts": [text for text in self.messages.values() if text and text.strip() and public_text.ready(text)],
                  "final": self.final}
        if self.last_blocks and self.messages.get(self.last_id) not in result["texts"]:
            answer = "".join(self.last_blocks)
            if public_text.recoverable(answer):
                result.update(last_id=self.last_id, blocks=len(self.last_blocks), recovery=answer)
        return result


def relay(path):
    try:
        messages = Messages(path)
        fd = int(os.environ["RA_PROGRESS_FD"])
        os.set_blocking(fd, False)
    except Exception:  # noqa: BLE001 (optional adapter)
        messages = None
    partial = False
    while line := sys.stdin.buffer.readline(MAX_LINE):
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
        fragment, partial = partial, not line.endswith(b"\n")
        if messages is None:
            continue
        if fragment or partial:
            if not fragment:
                messages.missing()
            continue
        try:
            if frame := messages.accept(line):
                os.write(fd, frame.encode())
        except (OSError, UnicodeError):
            pass  # lossy, even for the first block of a message


if __name__ == "__main__":
    relay(sys.argv[1])
