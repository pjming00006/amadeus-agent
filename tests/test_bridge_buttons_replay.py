"""Host button taps on the chat queue: what the chat bridge does with each, from the queue message to every call.

tests/fixtures/bridge_buttons.json holds one case per tap: each button command the Lambda queues (stay, new,
switch_model, go, retry_job, decide_job, release_job, sync_pr, sync_ignore, capabilities), the idle notice's old
idle_new and idle_summary and the usage-limit card's old fallback (no longer queued, but a body may still wait from
before a deploy) and one unknown command, from the owner, another allowed user and someone not allowed, with and without a trace id and a
token, and once each with a scheduled task's "task" or a "file" in the body. For each it lists, in order, what the
bridge did at main e144ba1, before the routing moved into one table (the idle_new and idle_summary rows changed and
the new rows were added when the answer's stateless buttons replaced the idle notice's token buttons; the New +
Summary rows went and the switch_model rows (a Switch model ▸ profile tap, in the chat's lane) were added when that
button was removed, since a body it left queued is an empty message like any unknown command; the fallback rows
changed when the chat began to switch profile by itself, so an old Continue with tap is an empty message like any
unknown command): queue deletes, the settings barrier (start_setting) and the lane queue
(queue_lane_turn), control() and answer() calls, threads started (target and arguments), the handlers and dev-job,
PR sync and trace calls they made, owner activity, and anything queued as a turn. Two entries
per tap: "dispatch" runs the queue loop (Bridge.dispatch), "direct" the button step alone (Bridge.button), as
tests and the reply-switch re-run call it. Threads run their target at once; the bridge's own handlers (tap_stay,
switch_to, tap_new, tap_idle_new, show_capabilities) and the barrier are fakes that record their call and run the operation.
Both must stay equal: a change meant to alter what a tap does edits its case.

Record: RECORD_BRIDGE_BUTTONS=1 make test T=tests/test_bridge_buttons_replay.py (writes the fixture, then fails).
"""

import contextlib
import io
import itertools
import json
import os
import threading
import unittest
from unittest import mock

import support
from chat import chat_bridge
from devjobs import dev_job_gates, job_failures, pr_sync
from tracing import tracing

FIXTURE = support.ROOT / "tests/fixtures/bridge_buttons.json"
OWNER, OTHER, STRANGER = "42", "77", "99"
COMMANDS = ("stay", "idle_new", "idle_summary", "new", "switch_model", "fallback", "go", "retry_job", "decide_job", "release_job",
            "sync_pr", "sync_ignore", "capabilities", "unknown_tap")
USERS = {"owner": OWNER, "other": OTHER, "stranger": STRANGER}
TRACE = "t_0123456789abcdef"


class Notices:
    """The bridge's channel: only passed through to handlers here."""


NOTICES = Notices()


def plain(value):
    """A JSON copy of a call's arguments, taken when the call happens: callables by name."""
    def name(obj):
        if obj is NOTICES:
            return "<notices>"
        if callable(obj):
            return f"<{getattr(obj, '__name__', type(obj).__name__)}>"
        return f"<{type(obj).__name__}>"

    return json.loads(json.dumps(value, default=name, sort_keys=True))


class FakeBridge(chat_bridge.Bridge):
    """Bridge.dispatch and Bridge.button as they are; every call they make records itself in self.log."""

    def __init__(self):  # no SQS, state or workers
        self.log = []
        self.cond = threading.Condition()
        self.done, self.pending = set(), {}
        self.allowed = {OWNER, OTHER}
        self.owner = OWNER
        self.notices = NOTICES
        self.marker = {}
        self.group_cards = None
        self.album_seen = {}

    def note(self, *event):
        self.log.append(plain(list(event)))

    def delete(self, receipt):
        self.note("delete", receipt)

    def mark(self, marker):
        self.note("mark")

    def activity(self):
        self.note("activity")
        return 0

    def enqueue(self, mid, item):
        self.note("enqueue", mid, item.get("handle"), item.get("sent"), item.get("body"))

    def start_setting(self, body, sent, action, operation, receipt):
        body["trace_id"] = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()
        self.note("start_setting", body, sent, action, receipt)
        return operation()

    def queue_lane_turn(self, body, mid, receipt, sent):
        body["trace_id"] = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()
        self.note("queue_lane_turn", body, mid, receipt, sent)

    def control(self, body, action, fn, *args):
        self.note("control", body, action, fn, args)
        result = fn(*args)
        self.note("control_result", action, result)
        return result

    def answer(self, chat_id, name, fn, *args):
        self.note("answer", chat_id, name, fn, args)
        try:
            self.note("answer_text", name, fn(*args))
        except Exception as e:  # noqa: BLE001 (answer() logs and goes on)
            self.note("answer_error", name, type(e).__name__)

    def tap_stay(self, body, mid, sent):
        self.note("tap_stay", body, mid, sent)
        return "ok", None

    def switch_to(self, chat_id, cid, *, menu=None, change=None):
        self.note("switch_to", chat_id, cid, menu, change)
        return "ok", None

    def tap_idle_new(self, body, mid, sent):
        self.note("tap_idle_new", body, mid, sent)
        return "refused", "out_of_date"

    def tap_new(self, body, mid, sent):
        self.note("tap_new", body, mid, sent)
        return "ok", None

    def show_capabilities(self, body):
        self.note("show_capabilities", body)


class RunNow:
    """threading.Thread whose start() records the thread and runs its target."""

    bridge = None

    def __init__(self, target, args=(), daemon=None):
        self.target, self.args, self.daemon = target, args, daemon

    def start(self):
        self.bridge.note("thread", self.target, self.args, self.daemon)
        self.target(*self.args)


@contextlib.contextmanager
def recording(bridge):
    ids = itertools.count(1)

    def retry(job, trace_id=None):
        bridge.note("job_failures.retry", job, trace_id)
        if job == "boom":
            raise RuntimeError("retry failed")
        return "retried"

    def tap_decision(notices, body):
        bridge.note("job_failures.tap_decision", notices, body)
        return "ok", None

    def request_release(token, kind, trace_id):
        bridge.note("dev_job_gates.request_release", token, kind, trace_id)
        return "released"

    def sync_tap(token, chat_id):
        bridge.note("pr_sync.tap", token, chat_id)
        return "synced"

    def sync_ignore(token, notices, owner):
        bridge.note("pr_sync.ignore", token, notices, owner)

    def write_action(*args, **kwargs):
        bridge.note("trace", args, kwargs)

    RunNow.bridge = bridge
    with mock.patch.object(threading, "Thread", RunNow), \
            mock.patch.object(job_failures, "retry", retry), \
            mock.patch.object(job_failures, "tap_decision", tap_decision), \
            mock.patch.object(dev_job_gates, "request_release", request_release), \
            mock.patch.object(pr_sync, "tap", sync_tap), mock.patch.object(pr_sync, "ignore", sync_ignore), \
            mock.patch.object(tracing, "write_action", write_action), \
            mock.patch.object(tracing, "new_trace_id", lambda: f"t_{next(ids):016x}"), \
            contextlib.redirect_stdout(io.StringIO()):
        yield


def cases():
    for command, (who, user), trace, token in itertools.product(COMMANDS, USERS.items(), (True, False),
                                                                ("tok1", None, "boom")):
        if token == "boom" and command != "retry_job":
            continue  # only Retry's handler fails on a token
        body = {"chat_id": int(OWNER), "user_id": int(user), "command": command, "message_id": 5}
        if trace:
            body["trace_id"] = TRACE
        if token:
            body["token"] = token
        if command == "release_job":
            body["release_kind"] = "lease"
        if command == "decide_job":
            body["card_text"] = "card"
        name = f"{command}/{who}/{'trace' if trace else 'no-trace'}/{token or 'no-token'}"
        yield name, body
    for command, (who, user), extra in itertools.product(COMMANDS, USERS.items(), ("task", "file")):
        # A button command in a scheduled task's body or with a file: dispatch reads these before the buttons.
        body = {"chat_id": int(OWNER), "user_id": int(user), "command": command, "message_id": 5, "trace_id": TRACE,
                "token": "tok1", extra: {"id": "t1"} if extra == "task" else {"file_id": "f1", "name": "a.txt"}}
        yield f"{command}/{who}/trace/tok1/{extra}", body


def replay(name, body):
    """{"dispatch": [events], "direct": [events]} for one tap."""
    out = {}
    for entry in ("dispatch", "direct"):
        bridge = FakeBridge()
        with recording(bridge):
            if entry == "dispatch":
                bridge.dispatch({"MessageId": "m1", "ReceiptHandle": "r1", "Body": json.dumps(body),
                                 "Attributes": {"SentTimestamp": "1000"}})
            else:
                bridge.button(dict(body), "m1", "r1", 1000)
        out[entry] = bridge.log
    return out


def record():
    return {name: replay(name, body) for name, body in cases()}


def dump(got):
    """One line per entry, so a changed tap shows as one changed line."""
    lines = []
    for name, entries in got.items():
        lines.append(f" {json.dumps(name)}: {{\n" + ",\n".join(
            f"  {json.dumps(entry)}: {json.dumps(events, ensure_ascii=False, sort_keys=True)}"
            for entry, events in entries.items()) + "\n }")
    return "{\n" + ",\n".join(lines) + "\n}\n"


class BridgeButtonsReplay(unittest.TestCase):
    def test_every_tap_does_what_it_did(self):
        got = record()
        if os.environ.get("RECORD_BRIDGE_BUTTONS"):
            FIXTURE.write_text(dump(got))
            self.fail(f"recorded {FIXTURE.name}; run again without RECORD_BRIDGE_BUTTONS")
        want = json.loads(FIXTURE.read_text())
        self.assertEqual(sorted(want), sorted(got))
        for name in want:
            with self.subTest(case=name):
                self.assertEqual(want[name], got[name])
        self.assertEqual(FIXTURE.read_text(), dump(got))

    def test_the_cases_reach_every_path(self):
        """Each handler, refusal and barrier shows up somewhere: a fake nobody calls checks nothing."""
        seen = {event[0] for entries in json.loads(FIXTURE.read_text()).values()
                for events in entries.values() for event in events}
        for kind in ("delete", "mark", "activity", "enqueue", "start_setting", "queue_lane_turn",
                     "control", "answer", "answer_error", "thread", "tap_stay", "switch_to", "tap_new", "tap_idle_new",
                     "show_capabilities",
                     "job_failures.retry", "job_failures.tap_decision", "dev_job_gates.request_release",
                     "pr_sync.tap", "pr_sync.ignore", "trace"):
            self.assertIn(kind, seen)


if __name__ == "__main__":
    unittest.main()
