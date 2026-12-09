"""Per-chat dispatch deadlines for settings changes."""

from collections import deque
from contextvars import ContextVar
from copy import deepcopy
from threading import Lock, Thread, Timer
from time import monotonic

import host_config

WAIT_SECONDS = 10
current_change = ContextVar("current_change", default=None)


def unchanged(profile):
    return f"❌ Not changed, still using {profile}"


class SettingsBarrier:
    def __init__(self, condition, report, *, wake=None):
        self.condition = condition
        self.report = report
        self.wake = wake
        self.lanes = {}

    def blocked(self, key, sent, own_change=None, *, queued_at=None):
        """Earlier messages and the change's own queued control can run."""
        with self.condition:
            for change in self.lanes.get(key, ()):
                if change is own_change:
                    break
                if change.sent < sent or (change.sent == sent and
                                          (queued_at is None or change.arrived <= queued_at)):
                    return True
        return False

    def submit(self, key, sent, body, action, start, *, skip):
        """Register before starting work. start(change) must return without waiting for the result."""
        change = Change(self, key, sent, body, action, start, skip)
        with self.condition:
            lane = self.lanes.setdefault(key, deque())
            lane.append(change)
            change.timer.start()
            first = len(lane) == 1
        if first:
            change.start()
        return change


class ChatStateWriter:
    """Keep a settings write from blocking live state or losing concurrent chat updates."""

    def __init__(self):
        self._writer = Lock()
        self._publishing = False  # guarded by the bridge state lock

    def save(self, path, state):
        """Ordinary saves hold the state lock. A settings writer will flush any intervening updates."""
        if not self._publishing:
            host_config.write_json(path, state, indent=1)

    def update(self, path, state, previous, chat, lock, change, *, eligible, applied=None):
        """Save a proposed chat and apply it in memory only if it is still eligible."""
        key = change.key
        while True:
            with lock:
                with change.barrier.condition:
                    if (state.get(key) or {}) != previous or not eligible():
                        return False
                baseline = deepcopy(state)
            document = {**baseline, key: chat}
            written = None
            try:
                with host_config.stage_json(path, document, indent=1) as publish:
                    self._writer.acquire()
                    with lock, change.barrier.condition:
                        if state != baseline or not eligible():
                            self._writer.release()
                            continue
                        self._publishing = True
                    written = baseline
                    publish()
                    written = document
                with lock, change.barrier.condition:
                    if (state.get(key) or {}) != previous or not eligible():
                        return False
                    state[key] = chat
                    change.mark_applied()
                    if applied:
                        applied()
                    return True
            finally:
                if written is not None:
                    with lock:
                        if written == state:
                            self._release()
                        else:
                            # Replace may have returned after the deadline or after other chats
                            # saved. Repair from live state before allowing another disk writer.
                            Thread(target=self._flush, args=(path, state, lock),
                                   name="chat-state-flush", daemon=True).start()

    def _release(self):
        self._publishing = False
        self._writer.release()

    def _flush(self, path, state, lock):
        while True:
            with lock:
                latest = deepcopy(state)
            try:
                host_config.write_json(path, latest, indent=1, unique_temp=True)
            except OSError as error:
                with lock:
                    self._release()
                host_config.log(f"couldn't flush chat state: {type(error).__name__}")
                return
            with lock:
                if latest == state:
                    self._release()
                    return


class Change:
    def __init__(self, barrier, key, sent, body, action, start, skip):
        self.barrier, self.key, self.sent = barrier, key, sent
        self.body, self.action, self.submit, self.skip = body, action, start, skip
        self.arrived = monotonic()
        self.deadline = self.arrived + WAIT_SECONDS
        self.timer = Timer(WAIT_SECONDS, self.finish, args=("error", "timeout"))
        self.timer.daemon = True
        self.began = self.done = self.applied = self.failed = self.timed_out = False

    @property
    def expired(self):
        return monotonic() >= self.deadline

    def start(self):
        with self.barrier.condition:
            if self.done:
                return
            self.began = True
        self.submit(self)

    def run(self, operation):
        """Run a command with one terminal result, including exceptions."""
        token = current_change.set(self)
        try:
            outcome, reason = operation() or ("ok", None)
        except Exception as error:  # noqa: BLE001
            host_config.log(f"settings operation failed: {type(error).__name__}")
            self.finish("error", "command_failed")
        else:
            self.finish(outcome, reason)
        finally:
            current_change.reset(token)

    def threaded(self, operation):
        Thread(target=self.run, args=(operation,), name="chat-settings", daemon=True).start()

    def mark_applied(self):
        """Called with the queue condition held, as the new state becomes visible."""
        self.applied = True
        self.timer.cancel()

    def finish(self, outcome, reason=None):
        """Release the queue before reporting. Return whether to send the normal confirmation."""
        barrier = self.barrier
        with barrier.condition:
            if self.done or (reason == "timeout" and self.applied):
                return False
            if self.expired and not self.applied:
                outcome, reason = "error", "timeout"
            self.done = True
            self.failed = outcome not in ("ok", "noop")
            self.timed_out = reason == "timeout"
            self.timer.cancel()
            lane = barrier.lanes[self.key]
            was_first = lane[0] is self
            lane.remove(self)
            next_change = lane[0] if was_first and lane else None
            if not lane:
                del barrier.lanes[self.key]
            barrier.condition.notify_all()
        if barrier.wake:
            barrier.wake()
        if next_change:
            next_change.start()
        barrier.report(self.body, self.action, outcome, reason)
        if not self.began:
            self.skip()
        return outcome in ("ok", "noop")
