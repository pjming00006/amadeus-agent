"""Replay host cards, including the summary-first PR sync and job decision layouts.

Each case drives the real code (the pinned overview, the per-group conversation card, and notice() cards with
buttons from pr_sync, job_failures and dev_job_gates) through telegram_notices.TelegramNotices and a Bot API
client that only records. tests/fixtures/host_cards.json holds what the code at BASELINE asked Telegram to do,
except for the PR sync and job decision cards, refreshed for their new layout. Original recording procedure:

    git archive <BASELINE> | tar -x -C "$(mktemp -d)"     (call that directory BASE)
    cp tests/test_host_cards_replay.py BASE/tests/
    .venv/bin/python BASE/tests/test_host_cards_replay.py > tests/fixtures/host_cards.json

A case is the list of Bot API calls, in order, each [method, params] with every parameter exact. Message ids
count up from 1000; the clock and the card revisions are fixed, so nothing needs normalizing.

tests/fixtures/host_cards_more.json (recorded the same way from BASELINE, with `... test_host_cards_replay.py more`)
adds cases the first recording doesn't reach: an overview repin, the first safety refresh on overview state saved
by BASELINE, and group cards whose send or edit Telegram refuses because the group moved. Those cases also hold the
trace actions and the saved card state, not only the Bot API calls.
"""

import contextlib
import dataclasses
import json
import os
import pathlib
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

import support

support.add_wake_bot_src()
for key, value in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(key, value)
support.stub_boto3()
import usage_limits  # noqa: E402
from chat import chat_bridge, group_cards, overview, owner_notice, settings_barrier, telegram_api  # noqa: E402
from chat import turn_core as tb  # noqa: E402
from tracing import tracing  # noqa: E402
from chat.telegram_notices import TelegramNotices  # noqa: E402
from devjobs import dev_job_gates, dev_jobs, job_failures, pr_sync  # noqa: E402

BASELINE = "4f2dd6cbb72ab4a83d2c31ce2e1a8b8383f10352"
FIXTURE_PATH = support.ROOT / "tests/fixtures/host_cards.json"
MORE_PATH = support.ROOT / "tests/fixtures/host_cards_more.json"
OWNER, FIRST, SECOND = 42, -401, -402
NOW = datetime(2026, 12, 4, 18, 0, tzinfo=UTC)  # 10:00 in Los Angeles
CLOCK = 1796570000  # time.time() while a group card case runs
ZONE = "America/Los_Angeles"
# Every character the Markdown or HTML renderers treat specially, plus CJK and emoji.
ODD = "<Hi> & *bold* _it_ `code` 你好 **x** __y__ ~~z~~ [a](b) # 1. - + | > \\ 🙂"
REST = "\\ | > # - + . ! [a](b) {c} ~ _ * ` < & 中 ⚠️"  # the rest of md_escape's characters, kept short


class Recorder(telegram_api.Telegram):
    """The real client with call() recording each request. Answers like Telegram does for a working bot that is
    an admin everywhere, unless .refuse names a method (method -> answer)."""

    def __init__(self):
        super().__init__("T0KEN")
        self.requests, self.refuse, self.next_id = [], {}, 1000
        self.pins, self.messages = {}, set()

    def call(self, method, **params):
        self.requests.append([method, json.loads(json.dumps(params))])
        chat, mid = params.get("chat_id"), params.get("message_id")
        if method in self.refuse:
            return self.refuse[method]
        if method == "sendMessage":
            self.next_id += 1
            self.messages.add((chat, self.next_id))
            return {"ok": True, "result": {"message_id": self.next_id}}
        if method == "editMessageText" and (chat, mid) not in self.messages:
            return {"ok": False, "error_code": 400, "description": "Bad Request: message to edit not found"}
        if method == "getMe":
            return {"ok": True, "result": {"id": 123}}
        if method == "getChatMember":
            return {"ok": True, "result": {"status": "administrator", "can_pin_messages": True}}
        if method == "getChat":
            pins = self.pins.get(chat, set())
            return {"ok": True, "result": {"id": chat, "pinned_message": {"message_id": max(pins)} if pins else None}}
        if method == "pinChatMessage":
            self.pins.setdefault(chat, set()).add(mid)
        if method == "unpinChatMessage":
            self.pins.setdefault(chat, set()).discard(mid)
        return {"ok": True, "result": True}

    def take(self):
        out, self.requests = self.requests, []
        return out


# --- The pinned overview ---------------------------------------------------------------------------------------

def overview_data(now, extra=0, running=1):
    """What gather() would find at `now`: names full of characters Markdown or HTML treat specially."""
    start = (now - timedelta(minutes=26)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "approvals": [{"source": src, "rid": f"{i:012x}", "subject": f"to a@b.c: {ODD} {i}", "at": 0}
                      for i, src in enumerate(["email", "drive", "calendar", "app", "repo", "email"])],
        "pending_tasks": [{"id": "t1a2b", "summary": "Weekdays 09:00 · 每日 *新闻* _摘要_"},
                          {"id": "t3c4d", "summary": REST},
                          {"id": "t<&>", "summary": None}],
        "pr_cards": [{"repo": "o/remote_agent", "number": 76, "title": "Fix `foo` & <bar> **x**"},
                     {"repo": "o/x", "number": 0, "title": ""}],
        "running": [{"id": f"ab{i:02d}cd", "title": f"数据 `迁移` <测试> & __x__ {ODD * 3}", "started": start,
                     "round": 1 + i % 2} for i in range(running)],
        "queued": [{"id": f"q{i}aaaa", "title": f"Job {i} ~~old~~ <new>"} for i in range(4 + extra)],
        "due": [(NOW + timedelta(hours=h), {"id": "t1a2b", "summary": f"每日 {ODD}"}) for h in range(1, 10)]
        + [(NOW + timedelta(days=1, minutes=-5), {"id": "t9z", "summary": "Tomorrow-ish"})],
    }


class OverviewBridge:
    owner = str(OWNER)
    activity_bucket = None
    tb = tb

    def __init__(self, client):
        self.notices = TelegramNotices(client)
        self.groups = self.notices.groups


def overview_cases():
    cases = {}
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(overview, "STATE", pathlib.Path(tmp, "ov.json")):
        client = Recorder()
        data = [{}]
        ov = overview.Overview(OverviewBridge(client), tz_name=ZONE, list_tasks=list)
        def gather(self, now):
            return (overview_data(now, **data[0]) if data[0] is not None else {}), []

        with mock.patch.object(overview.Overview, "gather", gather):
            ov.refresh(now=NOW)
            cases["overview send"] = client.take()
            data[0] = {"extra": 1}
            ov.refresh(now=NOW + timedelta(minutes=4))
            cases["overview edit"] = client.take()
            ov.refresh(now=NOW + timedelta(minutes=5))
            cases["overview unchanged (no edit)"] = client.take()
            ov.refresh(safety=True, now=NOW + timedelta(minutes=15))
            cases["overview safety refresh repins"] = client.take()
            client.messages.clear()
            data[0] = {"extra": 2}
            ov.refresh(now=NOW + timedelta(minutes=20))
            cases["overview deleted, sent again"] = client.take()
            data[0] = {"running": 30}
            ov.refresh(now=NOW + timedelta(minutes=21))
            cases["overview over the message limit"] = client.take()
            data[0] = None
            ov.refresh(now=NOW + timedelta(minutes=22))
            cases["overview empty"] = client.take()
            client.refuse = {"editMessageText": {"ok": False, "error_code": 429, "description": "Too Many Requests"}}
            data[0] = {}
            ov.refresh(now=NOW + timedelta(minutes=23))
            cases["overview edit refused"] = client.take()
            client.refuse = {}
            with mock.patch("time.monotonic", return_value=time.monotonic() + 2):
                reply = ov.command("/overview off")
            cases["overview off"] = client.take() + [["(reply)", reply]]
    return cases


# --- The per-group conversation card ---------------------------------------------------------------------------

@contextlib.contextmanager
def card_world():
    """A bridge with group cards on a recording client: (client, bridge, cards, dispatch, event, serial)."""
    revisions = iter(f"{n:012x}" for n in range(1, 100))
    with contextlib.ExitStack() as stack:
        tmp = pathlib.Path(stack.enter_context(tempfile.TemporaryDirectory()))
        for target, name, value in (
                (usage_limits, "query", lambda *_: {"plan": "test", "windows": [
                    {"label": "5-hour", "used_percent": 24, "resets_at": CLOCK + 7200}]}),
                (tb, "STATE_FILE", tmp / "chats.json"),
                (settings_barrier.Change, "threaded", settings_barrier.Change.run),
                (tb, "default_agent", lambda: "codex"),
                (tb, "chat_agents", lambda: ["claude", "codex"]),
                (tb, "TIMEZONE", ZONE),
                (group_cards.secrets, "token_hex", lambda n=None: next(revisions)),
                (group_cards.time, "time", lambda: CLOCK)):
            stack.enter_context(mock.patch.object(target, name, value))
        client = Recorder()
        bridge = chat_bridge.Bridge(TelegramNotices(client), mock.Mock(), "q", {str(OWNER), "99"}, {}, owner=str(OWNER))
        cards = bridge.group_cards = group_cards.GroupCards(bridge, tmp / "group-cards.json")
        serial = [0]

        def dispatch(body):
            serial[0] += 1
            bridge.dispatch({"MessageId": str(serial[0]), "ReceiptHandle": str(serial[0]), "Body": json.dumps(body),
                             "Attributes": {"SentTimestamp": str(serial[0])}})
            cards.due.clear()
            cards.work()

        def event(kind, chat=FIRST, **kw):
            dispatch({"group_card_event": kind, "chat_id": chat, "user_id": OWNER, "date": serial[0] + 1, **kw})

        yield client, bridge, cards, dispatch, event, serial


def card_cases():
    cases = {}
    with card_world() as (client, bridge, cards, dispatch, event, serial):
        bridge.state[str(FIRST)] = {
            "conv_id": "aaaaaa", "title": f"Trip 京都 {ODD}", "agent": "codex", "account": "main",
            "created": CLOCK - 600, "last_active": CLOCK - 60, "session": "session-aaaaaa"}
        event("membership", present=True)
        cases["group card first send"] = client.take()
        with bridge.lock:
            bridge.state[str(FIRST)]["title"] = "Renamed <&> `x` 東京"
        cards.checked.clear()
        cards.due.clear()
        cards.work()
        cases["group card refresh"] = client.take()
        mid = cards.cards[str(FIRST)]["mid"]
        event("tap", message_id=mid, revision=cards.cards[str(FIRST)]["revision"], action="usage", target=None)
        cases["group card menu tap"] = client.take()
        dispatch({"chat_id": FIRST, "user_id": OWNER, "text": "/overview off", "date": serial[0] + 1})
        cases["group card pause (/overview off)"] = client.take()
        dispatch({"chat_id": FIRST, "user_id": OWNER, "text": "/overview on", "date": serial[0] + 1})
        cases["group card back on"] = client.take()
        event("migration", old=FIRST, new=SECOND)
        cases["group card migration"] = client.take()
    return cases


# --- notice() cards with buttons ---------------------------------------------------------------------------------

def notice_cases():
    cases = {}
    client = Recorder()
    notices = TelegramNotices(client)
    text, buttons = pr_sync.card_message(
        "o/remote_agent", "main", "0123456789abcdef",
        {"number": 76, "title": f"Fix {ODD}", "files": ["a_b.py", "c*d.md", "<e>.txt"], "cause": "PR #75 & <x>",
         "overlaps": [74, 73]}, "c0ffee01", waiting=2)
    notices.send_text(owner_notice.Origin(OWNER), text, buttons=buttons)
    cases["pr_sync conflicts card"] = client.take()

    job = {"id": "ab12cd", "pr_url": "https://github.com/o/r/pull/76?a=1&b=<2>",
           "decision": {"kind": "early", "round": 1, "state": "waiting", "findings": [f"major: {ODD}", "minor: 设置 `x`"]}}
    notices.send_text(owner_notice.Origin(OWNER), job_failures.decision_card(job, "🛠 Job ab12cd needs a decision"),
                      buttons=job_failures.decision_buttons(job, "accept"))
    cases["job_failures decision card"] = client.take()
    notices.send_dev(OWNER, job_failures.notice("🛠 Job ab12cd not investigated", ("Limit", "3 per day"),
                                                "Ask about it in chat, or tap Retry."), OWNER, ("job", "ab12cd"), None,
                     buttons=job_failures.retry_buttons("ab12cd"))
    cases["job_failures retry card"] = client.take()

    held = {"id": "cd34ef", "pr_number": 76, "status": "done"}
    with mock.patch.object(dev_jobs, "list_jobs", lambda: [held]), \
            mock.patch.object(dev_job_gates, "load", dict), \
            mock.patch.object(dev_job_gates, "held_leases", lambda jobs, state: [held]):
        text, buttons = dev_job_gates.release_card("cd34ef")
    notices.send_text(owner_notice.Origin(OWNER), text, buttons=buttons, markdown=False)
    cases["dev_job_gates release card"] = client.take()
    return cases


def record():
    with mock.patch("time.time", lambda: CLOCK):
        cases = {**overview_cases(), **card_cases(), **notice_cases()}
    return {"recorded_from": BASELINE, "cases": cases}


# --- More cases: requests, trace actions and saved state ---------------------------------------------------------

MOVED = {"ok": False, "error_code": 400, "description": "Bad Request: group chat was upgraded to a supergroup chat",
         "parameters": {"migrate_to_chat_id": SECOND}}
NO_RIGHTS = {"ok": False, "error_code": 400, "description": "Bad Request: not enough rights to send text messages"}


@contextlib.contextmanager
def traced():
    """tracing.write_action calls as [tool, action, outcome, reason, metadata] (the random trace id left out)."""
    actions = []

    def write_action(tool, action, outcome, reason=None, trace_id=None, **meta):
        actions.append([tool, action, outcome, reason, meta])

    with mock.patch.object(tracing, "write_action", write_action):
        yield actions


def taken(client, actions):
    out = {"requests": client.take(), "actions": list(actions)}
    actions.clear()
    return out


def overview_more(saved_state=None):
    """saved_state: overview.json as BASELINE wrote it after its first send (None: write it now, on BASELINE)."""
    cases = {}
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(overview, "STATE", pathlib.Path(tmp, "ov.json")), \
            mock.patch.object(overview.Overview, "gather", lambda self, now: (overview_data(now), [])), \
            traced() as actions:
        client = Recorder()
        ov = overview.Overview(OverviewBridge(client), tz_name=ZONE, list_tasks=list)
        ov.refresh(now=NOW)
        client.take(), actions.clear()
        client.pins.clear()  # someone unpinned it
        ov.refresh(safety=True, now=NOW + timedelta(minutes=15))
        cases["overview repin after the pin was lost"] = taken(client, actions)

        if saved_state is None:
            overview.STATE.unlink()
            client = Recorder()
            ov = overview.Overview(OverviewBridge(client), tz_name=ZONE, list_tasks=list)
            ov.refresh(now=NOW)
            saved_state = json.loads(overview.STATE.read_text())
        overview.STATE.write_text(json.dumps(saved_state))
        client = Recorder()
        mid = saved_state["message_id"]
        client.messages.add((OWNER, mid))
        client.pins[OWNER] = {mid}
        client.next_id = mid
        actions.clear()
        ov = overview.Overview(OverviewBridge(client), tz_name=ZONE, list_tasks=list)
        ov.refresh(safety=True, now=NOW + timedelta(minutes=15))
        first = taken(client, actions)
        ov.refresh(now=NOW + timedelta(minutes=16))
        cases["overview first safety refresh on saved state"] = {
            "saved_state": saved_state, "safety refresh": first, "next refresh": taken(client, actions)}
    return cases


def card_state(cards):
    """The card state as saved in group-cards.json (not only in memory)."""
    saved = json.loads(cards.path.read_text()) if cards.path.exists() else {}
    return {key: {k: st.get(k) for k in ("mid", "pinned", "sending", "moved")} for key, st in sorted(saved.items())}


def card_more():
    cases = {}
    conversation = {"conv_id": "aaaaaa", "title": "Trip", "agent": "codex", "account": "main",
                    "created": CLOCK - 600, "last_active": CLOCK - 60, "session": "session-aaaaaa"}
    with card_world() as (client, bridge, cards, dispatch, event, serial), traced() as actions:
        bridge.state[str(FIRST)] = dict(conversation)
        event("membership", present=True)
        client.take(), actions.clear()
        client.refuse = {"editMessageText": MOVED}
        with bridge.lock:
            bridge.state[str(FIRST)]["title"] = "Renamed"
        cards.checked.clear()
        cards.due.clear()
        cards.work()
        refused = {**taken(client, actions), "state": card_state(cards)}
        client.refuse = {}
        for _ in range(2):
            cards.checked.clear()
            cards.due.clear()
            cards.work()
        cases["group card edit refused: the group moved"] = {
            "refused": refused, "after": {**taken(client, actions), "state": card_state(cards)}}

    with card_world() as (client, bridge, cards, dispatch, event, serial), traced() as actions:
        bridge.state[str(FIRST)] = dict(conversation)
        client.refuse = {"sendMessage": MOVED}
        event("membership", present=True)
        refused = {**taken(client, actions), "state": card_state(cards)}
        client.refuse = {}
        for _ in range(2):
            cards.checked.clear()
            cards.due.clear()
            cards.work()
        cases["group card send refused: the group moved"] = {
            "refused": refused, "after": {**taken(client, actions), "state": card_state(cards)}}

    with card_world() as (client, bridge, cards, dispatch, event, serial), traced() as actions:
        bridge.state[str(FIRST)] = dict(conversation)
        client.refuse = {"sendMessage": NO_RIGHTS}
        event("membership", present=True)
        refused = {**taken(client, actions), "state": card_state(cards)}
        client.refuse = {}
        cards.checked.clear()
        cards.due.clear()
        cards.work()
        cases["group card send refused for good: sent again"] = {
            "refused": refused, "after": {**taken(client, actions), "state": card_state(cards)}}
    return cases


def record_more(saved_state=None):
    with mock.patch("time.time", lambda: CLOCK):
        cases = {**overview_more(saved_state), **card_more()}
    return {"recorded_from": BASELINE, "cases": cases}


class SameAsBeforeTest(unittest.TestCase):
    maxDiff = None

    def test_cards_reach_telegram_as_main_sent_them(self):
        fixture = json.loads(FIXTURE_PATH.read_text())
        self.assertEqual(fixture["recorded_from"], BASELINE)
        now = json.loads(json.dumps(record()))
        self.assertEqual(list(now["cases"]), list(fixture["cases"]))
        for name, main_did in fixture["cases"].items():
            with self.subTest(name):
                self.assertEqual(now["cases"][name], main_did)

    def test_the_recording_shows_what_each_case_is_about(self):
        """The comparison above can't pass because a case did nothing on both sides."""
        cases = json.loads(FIXTURE_PATH.read_text())["cases"]

        def methods(name):
            return [method for method, _ in cases[name]]

        self.assertEqual(methods("overview send"), ["sendMessage", "pinChatMessage"])
        send = cases["overview send"][0][1]
        self.assertEqual((send["parse_mode"], send["disable_notification"]), ("HTML", True))
        self.assertIn("&lt;Hi&gt; &amp; *bold* _it_ `code` 你好", send["text"])
        self.assertIn("<b>Waiting for you</b> → 11", send["text"])
        self.assertIn("⏰ Task t3c4d · \\ | &gt; # - + . ! [a](b) {c} ~ _ * ` &lt; &amp; 中 ⚠️\n", send["text"])
        self.assertEqual(methods("overview edit"), ["editMessageText"])
        self.assertEqual(methods("overview unchanged (no edit)"), [])
        self.assertEqual(methods("overview safety refresh repins"), ["editMessageText", "getChat"])
        self.assertEqual(methods("overview deleted, sent again"), ["editMessageText", "sendMessage", "pinChatMessage"])
        self.assertEqual(len(cases["overview over the message limit"][0][1]["text"]), telegram_api.TG_LIMIT)
        self.assertEqual(methods("overview off"), ["unpinChatMessage", "(reply)"])
        first = cases["group card first send"]
        self.assertEqual([m for m, _ in first if m in ("sendMessage", "pinChatMessage", "editMessageText")],
                         ["sendMessage", "pinChatMessage", "editMessageText"])
        self.assertIn("entities", first[-1][1] if first[-1][0] == "editMessageText" else
                      next(p for m, p in first if m == "editMessageText"))
        self.assertIn("editMessageText", methods("group card refresh"))
        self.assertIn("unpinChatMessage", methods("group card pause (/overview off)"))
        self.assertTrue(any(p.get("chat_id") == SECOND for _, p in cases["group card migration"]))
        for name in ("pr_sync conflicts card", "job_failures decision card", "job_failures retry card",
                     "dev_job_gates release card"):
            self.assertIn("reply_markup", cases[name][-1][1], name)
            self.assertEqual(cases[name][-1][1]["entities"][0]["type"], "bold", name)


class MoreSameAsBeforeTest(unittest.TestCase):
    maxDiff = None

    def test_repin_refusals_and_saved_state_as_main_handled_them(self):
        fixture = json.loads(MORE_PATH.read_text())
        self.assertEqual(fixture["recorded_from"], BASELINE)
        saved = fixture["cases"]["overview first safety refresh on saved state"]["saved_state"]
        now = json.loads(json.dumps(record_more(saved)))
        self.assertEqual(list(now["cases"]), list(fixture["cases"]))
        for name, main_did in fixture["cases"].items():
            with self.subTest(name):
                self.assertEqual(now["cases"][name], main_did)

    def test_the_recording_shows_what_each_case_is_about(self):
        cases = json.loads(MORE_PATH.read_text())["cases"]

        def methods(part):
            return [method for method, _ in part["requests"]]

        repin = cases["overview repin after the pin was lost"]
        self.assertEqual(methods(repin), ["editMessageText", "getChat", "pinChatMessage"])
        saved = cases["overview first safety refresh on saved state"]
        self.assertIn("<b>Overview</b>", saved["saved_state"]["body"], "state as the HTML-body code wrote it")
        self.assertEqual(methods(saved["safety refresh"]), ["editMessageText", "getChat"])
        self.assertEqual(saved["safety refresh"]["actions"], [], "an unchanged card isn't traced")
        self.assertEqual(methods(saved["next refresh"]), [])
        for name in ("group card edit refused: the group moved", "group card send refused: the group moved"):
            case = cases[name]
            self.assertEqual(case["refused"]["state"][str(FIRST)]["moved"], str(SECOND), name)
            self.assertTrue(any(p.get("chat_id") == SECOND for _, p in case["after"]["requests"]), name)
        again = cases["group card send refused for good: sent again"]
        self.assertEqual(methods(again["refused"])[-1], "sendMessage")
        self.assertIs(again["refused"]["state"][str(FIRST)]["sending"], False, "a definite refusal is saved as such")
        self.assertIn(["sendMessage", FIRST], [[m, p.get("chat_id")] for m, p in again["after"]["requests"]])

    def test_a_lost_definite_refusal_would_show(self):
        """If the port dropped definitively_refused, the saved send would stay unconfirmed and nothing be sent."""
        fixture = json.loads(MORE_PATH.read_text())
        saved = fixture["cases"]["overview first safety refresh on saved state"]["saved_state"]
        real = TelegramNotices.send_card

        def lossy(self, *args, **kw):
            return dataclasses.replace(real(self, *args, **kw), definitively_refused=False)

        with mock.patch.object(TelegramNotices, "send_card", lossy):
            now = json.loads(json.dumps(record_more(saved)))
        name = "group card send refused for good: sent again"
        self.assertNotEqual(now["cases"][name], fixture["cases"][name])


if __name__ == "__main__":
    import sys
    print(json.dumps(record_more() if sys.argv[1:] == ["more"] else record(), ensure_ascii=False, indent=1))
