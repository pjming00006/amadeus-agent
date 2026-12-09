"""Per-chat fences for settings operations that run outside a turn worker."""

from collections import deque
from contextvars import ContextVar
from threading import Thread, Timer
from time import monotonic

from host_config import log

WAIT_SECONDS = 10
current_change = ContextVar("current_change", default=None)


def unchanged(profile):
    return f"❌ Not changed, still using {profile}"


class SettingsBarrier:
    def __init__(self, condition, report):
        self.condition = condition
        self.report = report
        self.lanes = {}

    def blocked(self, key, sent):
        """Called with the queue condition held. Earlier messages can still run."""
        return any(change.sent <= sent for change in self.lanes.get(key, ()))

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


class Change:
    def __init__(self, barrier, key, sent, body, action, start, skip):
        self.barrier, self.key, self.sent = barrier, key, sent
        self.body, self.action, self.submit, self.skip = body, action, start, skip
        self.deadline = monotonic() + WAIT_SECONDS
        self.timer = Timer(WAIT_SECONDS, self.finish, args=("error", "timeout"))
        self.timer.daemon = True
        self.began = self.done = False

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
            log(f"settings operation failed: {type(error).__name__}")
            self.finish("error", "command_failed")
        else:
            self.finish(outcome, reason)
        finally:
            current_change.reset(token)

    def threaded(self, operation):
        Thread(target=self.run, args=(operation,), name="chat-settings", daemon=True).start()

    def finish(self, outcome, reason=None):
        """Release the queue before reporting. Return whether to send the normal confirmation."""
        barrier = self.barrier
        with barrier.condition:
            if self.done:
                return False
            if self.expired:
                outcome, reason = "error", "timeout"
            self.done = True
            self.timer.cancel()
            lane = barrier.lanes[self.key]
            was_first = lane[0] is self
            lane.remove(self)
            next_change = lane[0] if was_first and lane else None
            if not lane:
                del barrier.lanes[self.key]
            barrier.condition.notify_all()
        if next_change:
            next_change.start()
        barrier.report(self.body, self.action, outcome, reason)
        if not self.began:
            self.skip()
        return outcome in ("ok", "noop")
