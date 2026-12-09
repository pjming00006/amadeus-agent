"""Per-chat dispatch deadlines for settings changes."""

from collections import deque
from contextvars import ContextVar
from copy import deepcopy
from threading import Thread, Timer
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

    def save_chat(self, path, state, previous, chat, lock, *, eligible, applied=None):
        """Stage slow I/O without queue or state locks, then publish a still-current chat update."""
        key = self.key
        with lock:
            baseline = deepcopy(state)
        while True:
            if (baseline.get(key) or {}) != previous:
                return False
            with self.barrier.condition:
                if not eligible():
                    return False
            with host_config.stage_json(path, {**baseline, key: chat}, indent=1) as publish:
                with lock:
                    if state != baseline:
                        # A different chat may have saved while the file was being staged.
                        baseline = deepcopy(state)
                        continue
                    with self.barrier.condition:
                        if not eligible():
                            return False
                        publish()
                        state[key] = chat
                        self.mark_applied()
                        if applied:
                            applied()
                        return True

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
