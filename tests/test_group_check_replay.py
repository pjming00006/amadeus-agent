"""Group and private chat checks: what each host call site decides for a chat id, recorded before the Telegram rule
(a group's id starts with "-", digits after it; a private chat's id is all digits) moved behind one port.

tests/fixtures/group_check.json holds the inputs (fixed edge cases plus seeded random signs and digits, as text and
as int) and, per call site, the answer it gave at main e24e67c, before the move. Each probe runs the call site's own
code and stops it right after the check (a patched next step raises Stop), so a site that asks the port gets the same
answer only if it asks the right question. Sites that only ever get text (they call str methods on the id, or get a
str from their caller) are probed with the text inputs. Both must stay equal: a change meant to alter what a site
decides edits its answers.

Record: RECORD_GROUP_CHECK=1 make test T=tests/test_group_check_replay.py (writes the fixture, then fails).
"""

import contextlib
import json
import os
import pathlib
import random
import tempfile
import types
import unittest
from unittest import mock

import support
from chat import (
    bridge_controls,
    chat_decisions,
    chat_elsewhere,
    chat_reactions,
    chat_titles,
    dev_chat,
    group_cards,
    mail_turns,
)
from devjobs import job_failures
from tracing import tracing

FIXTURE = support.ROOT / "tests/fixtures/group_check.json"
OWNER = 42
NOTICES = types.SimpleNamespace(groups=None)


class Stop(Exception):
    """A probe's patched next step: the check said yes."""


def stop(*_a, **_k):
    raise Stop


def inputs():
    fixed = ["-0", "-", "", " ", " -5", "-5 ", "-100123456789", -100123456789, "-5", -5, "42", 42, "0", 0, None,
             "C0123", "-C0123", "D0ABC", "--5", "-1.5", "+5", "-²", "²", "-٣", True, False, "None"]
    rnd = random.Random(20261212)
    drawn = []
    for _ in range(24):
        digits = "".join(rnd.choice("0123456789") for _ in range(rnd.randint(1, 14)))
        text = rnd.choice(["", "-", "--", "+", " ", "-0"]) + digits
        as_int = rnd.random() < 0.3 and text.lstrip("-").isdigit() and text.count("-") <= 1
        drawn.append(int(text) if as_int else text)
    return fixed + drawn


def text_inputs():
    return [v for v in inputs() if isinstance(v, str)]


def answer(probe, value):
    try:
        return probe(value)
    except Stop:
        return "stop"
    except Exception as e:  # noqa: BLE001 (an error is an answer too)
        return f"error:{type(e).__name__}"


@contextlib.contextmanager
def state_files():
    with tempfile.TemporaryDirectory() as d:
        d = pathlib.Path(d)
        with mock.patch.object(chat_titles, "STATE", d / "titles.json"), mock.patch.object(chat_titles, "_client", []), \
                mock.patch.object(dev_chat, "STATE", d / "dev-chat.json"), \
                mock.patch.object(tracing, "write_action"):
            yield d


class RunNow:
    """threading.Thread that runs its target in start()."""

    def __init__(self, target, args=(), daemon=None):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


# --- one probe per call site ---------------------------------------------------------------------------------

def devchat_title(value):
    """bridge_controls Controls.cmd_devchat: a group's title is looked up, a private chat's isn't."""
    got = []
    me = types.SimpleNamespace(groups=object(), answer=lambda chat, name, run: got.append(run()))
    with mock.patch.object(bridge_controls.threading, "Thread", RunNow), \
            mock.patch.object(chat_titles, "title_of", lambda *a, **k: "T"), \
            mock.patch.object(dev_chat, "command", lambda chat, text, name: name):
        bridge_controls.Controls.cmd_devchat(me, value, "/devchat")
    return got[0]


def decision_wake_fallback(value):
    """chat_decisions.queue_wake: a wake asked in a group that lands in the owner's private chat notes a fallback."""
    made = []
    bridge = types.SimpleNamespace(owner=OWNER, activity=stop)
    st = {"wakes": [], "reqs": {"k": {"chat": value}}}
    with mock.patch.object(chat_decisions.host_config, "operational_limit", lambda *a: 10), \
            mock.patch.object(chat_decisions.chat_delivery, "Fallback", lambda *a: made.append(a) or a):
        try:
            chat_decisions.queue_wake(bridge, st, (str(OWNER), "c1"), "k", 100000)
        except Stop:
            pass
    return bool(made)


def reaction_meta(value):
    """chat_reactions.receive: the trace's "group" flag."""
    seen = []
    bridge = types.SimpleNamespace(allowed=set())
    with mock.patch.object(chat_reactions, "log"), \
            mock.patch.object(tracing, "write_action", lambda *a, **k: seen.append(k.get("group"))):
        chat_reactions.receive(bridge, {"chat_id": value, "user_id": 1, "reaction": {}}, None)
    return seen[0]


def titles_label(value):
    """chat_titles.label: "private" for a private chat (is_private)."""
    with state_files():
        return chat_titles.label(value, now=1000)


def titles_seen(value):
    """chat_titles.title_of: a group is noted as seen, a private chat isn't (is_private)."""
    with state_files() as d:
        chat_titles.title_of(value, now=1000)
        path = d / "titles.json"
        return sorted(json.loads(path.read_text())) if path.exists() else []


def titles_migration(value):
    """chat_titles.record_migration (both ids) and migrations(): only "-" + digits ids count (_group_id)."""
    with state_files():
        out = [chat_titles.record_migration("-5", value, now=1000), chat_titles.record_migration(value, "-6", now=1000)]
        return out + [chat_titles.migrations(), chat_titles.known()]


def elsewhere_where(value):
    """chat_elsewhere.where: a digest item's origin ("in private chat" for a private one)."""
    with state_files():
        return chat_elsewhere.where({"chat": value}, "other")


class Held:
    """The turn's lock: notes that for_turn went on to it."""

    def __init__(self):
        self.entered = False

    def __enter__(self):
        self.entered = True

    def __exit__(self, *a):
        return False


def elsewhere_for_turn(value):
    """chat_elsewhere.for_turn: the digest is added in a private chat only (only there it goes on to the turn's
    lock; the turn is aborted, so nothing more)."""
    turn = types.SimpleNamespace(conv_id="c1", lock=Held(), aborted=True)
    return [chat_elsewhere.for_turn({}, value, turn, "text", None, None), turn.lock.entered]


def devchat_get(value):
    """dev_chat.get: the saved dev chat counts only as "-" + digits."""
    with state_files() as d:
        (d / "dev-chat.json").write_text(json.dumps({"chat_id": value}))
        return dev_chat.get()


def devchat_here(value):
    """dev_chat.command "/devchat here": refused outside a group (else it saves)."""
    with state_files(), mock.patch.object(dev_chat, "save", stop):
        return dev_chat.command(value, "/devchat here", None)


def mailchat_here(value):
    """mail_turns.command "/mailchat here": refused outside a group (else the membership check runs)."""
    with state_files(), mock.patch.object(mail_turns, "private_group", stop):
        return mail_turns.command(None, OWNER, value, "/mailchat here")


def resume_problem(value):
    """mail_turns.resume_problem: a group chat's membership is checked; else it must be the owner's chat."""
    with mock.patch.object(dev_chat, "owner_in", stop):
        return list(mail_turns.resume_problem(NOTICES, None, None, OWNER, {"chat": value, "conv": "c1"}, ()))


def resume_private(value):
    """mail_turns.resume: the peer.resume trace's "private" flag."""
    seen = []
    tb = types.SimpleNamespace(run_agent=lambda *a, **k: ("s2", "reply", None), no_update=stop)
    msg = {"user_id": OWNER, "mail": {"id": "m1", "peer": {
        "resume": {"chat": value, "conv": "c1"}, "request": "r1", "fallback": None, "name": "n"}}}
    dest = types.SimpleNamespace(agent="claude", account="main", alias=None)
    with mock.patch.object(mail_turns, "resume_problem", lambda *a: (None, {"session": "s1"})), \
            mock.patch.object(mail_turns.chat_selection, "current", lambda conv: dest), \
            mock.patch.object(mail_turns.named_profiles, "launch_options", lambda *a: {}), \
            mock.patch.object(mail_turns, "prompt", lambda mail: "p"), \
            mock.patch.object(tracing, "write_action", lambda *a, **k: seen.append(k.get("private"))), \
            contextlib.suppress(Stop):
        mail_turns.resume(tb, None, (), msg, None, None)
    return seen


def job_route_fallback(value):
    """job_failures.route_of: a job from a group whose route ends in the owner's chat notes a fallback."""
    bridge = types.SimpleNamespace(allowed=set(), owner=str(OWNER),
                                   notices=types.SimpleNamespace(dev_route=lambda d, o: (str(OWNER), None)))
    chat, fallback = job_failures.route_of(bridge, {"chat_id": value})
    return [chat, fallback is not None]


def job_origin(value):
    """job_failures.can_use_origin: a group origin's membership is checked."""
    with mock.patch.object(dev_chat, "owner_in", stop):
        return job_failures.can_use_origin(NOTICES, value, OWNER, {str(OWNER)})


def group_card_id(value):
    """group_cards.group_id: a queued body's int group id."""
    return group_cards.group_id(value)


def agent_tasks_known(value):
    """host/bin/agent-tasks known_chats: the bridge state's group ids ("-" + digits keys)."""
    tool = support.load_tool("agent-tasks")
    with state_files() as d:
        path = d / "chats.json"
        path.write_text(json.dumps({str(value): {}}))
        return tool.known_chats(path)


ANY, TEXT = "any", "text"
PROBES = {
    "bridge_controls.cmd_devchat": (devchat_title, ANY),
    "chat_decisions.queue_wake": (decision_wake_fallback, ANY),
    "chat_reactions.receive": (reaction_meta, ANY),
    "chat_titles.label": (titles_label, ANY),
    "chat_titles.title_of": (titles_seen, ANY),
    "chat_titles.migrations": (titles_migration, ANY),
    "chat_elsewhere.where": (elsewhere_where, ANY),
    "chat_elsewhere.for_turn": (elsewhere_for_turn, ANY),
    "dev_chat.get": (devchat_get, ANY),
    "dev_chat.command": (devchat_here, ANY),
    "mail_turns.command": (mailchat_here, ANY),
    "mail_turns.resume_problem": (resume_problem, ANY),
    "mail_turns.resume": (resume_private, TEXT),
    "job_failures.route_of": (job_route_fallback, ANY),
    "job_failures.can_use_origin": (job_origin, TEXT),
    "group_cards.group_id": (group_card_id, ANY),
    "agent-tasks.known_chats": (agent_tasks_known, ANY),
}


def record():
    out = {"inputs": inputs(), "sites": {}}
    for name, (probe, kind) in PROBES.items():
        values = inputs() if kind == ANY else text_inputs()
        out["sites"][name] = [[v, answer(probe, v)] for v in values]
    return json.loads(json.dumps(out))


class GroupCheckReplay(unittest.TestCase):
    def test_every_site_answers_as_recorded(self):
        got = record()
        if os.environ.get("RECORD_GROUP_CHECK"):
            FIXTURE.write_text(json.dumps(got, indent=1, ensure_ascii=False) + "\n")
            self.fail(f"recorded {FIXTURE.name}; run again without RECORD_GROUP_CHECK")
        want = json.loads(FIXTURE.read_text())
        self.assertEqual(want["inputs"], got["inputs"])
        self.assertEqual(sorted(want["sites"]), sorted(got["sites"]))
        for name in want["sites"]:
            with self.subTest(site=name):
                self.assertEqual(want["sites"][name], got["sites"][name])

    def test_the_probes_reach_both_answers(self):
        """Each probe's answers differ between some inputs: a probe stuck on one answer checks nothing."""
        for name, rows in json.loads(FIXTURE.read_text())["sites"].items():
            with self.subTest(site=name):
                self.assertGreater(len({json.dumps(a) for _, a in rows}), 1)


if __name__ == "__main__":
    unittest.main()
