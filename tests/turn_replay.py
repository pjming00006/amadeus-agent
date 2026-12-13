"""Run queued chat messages through the bridge and its worker threads, and record what Telegram was asked to do.

tests/test_turn_channel.py compares every case with tests/fixtures/chat_turns.json. That file was recorded by this
script from the code at cefb683, before turns went through a channel object. To record it again:

    git archive cefb683 | tar -x -C "$(mktemp -d)"     (call that directory BASE)
    cp tests/turn_replay.py BASE/tests/
    .venv/bin/python BASE/tests/turn_replay.py > tests/fixtures/chat_turns.json

Changes that alter what a turn sends re-record only their rows from the code that made them, and say which in
tests/test_turn_channel.py (the stateless New Conversation / New + Summary pair is one).

A case holds "requests" (each Bot API call or file download, in order, with all its parameters), "runs" (what the
agent was asked) and "state" (the saved chat state). Random ids become $id1, $id2, ... by first appearance and
clock times become "$time" or "$date"; every other value is exact. PARAGRAPH is written "$PARAGRAPH". The fakes start at urlopen and at the provider process:
nothing reaches the network, and no provider runs.
"""

import contextlib
import io
import json
import pathlib
import re
import tempfile
import threading
import time
import urllib.error
from datetime import datetime, timezone
from unittest import mock

import support

support.stub_boto3()
from chat import chat_album, chat_files, chat_idle, settings_barrier, telegram_api  # noqa: E402
from chat import chat_bridge, turn_core as tb  # noqa: E402

BASELINE = "cefb68333552e1e472e94b5637541c3bf96c369f"
OWNER, GROUP = 42, -1001234
TOKEN = "T0KEN"
API, FILES = f"https://api.telegram.org/bot{TOKEN}/", f"https://api.telegram.org/file/bot{TOKEN}/"
WHEN = datetime(2026, 12, 11, 9, 30, 5, tzinfo=timezone.utc)
CAN_READ = {"claude": {"images", "documents"}, "codex": {"images"}}
CONTENTS = {"photo-1": b"\xff\xd8 one", "photo-2": b"\xff\xd8 two", "pdf-1": b"%PDF-1.4 test"}
WAIT = 20
PARAGRAPH = " ".join(["More detail about the plan."] * 60)
LIMIT = {"resets": "9pm (UTC)", "safe_retry": "quota"}


class Host:
    """One bridge with a fake queue, Bot API and provider. wire(client) -> the Bridge's first argument."""

    def __init__(self, wire, home):
        self.home = pathlib.Path(home)
        self.requests, self.runs, self.queue = [], [], []
        self.answers = {}       # the prompt's last words -> the agent's reply, or a function(run) returning a result
        self.refuse_html = None  # Telegram refuses an HTML part that has this text
        self.on_download = None
        self.typing, self.chat_runs = {}, {}
        self.message_id, self.sent = 1000, 0
        self.changed = threading.Condition()
        self.bridge = chat_bridge.Bridge(wire(telegram_api.Telegram(TOKEN)), self, "q", {str(OWNER)}, {}, owner=str(OWNER))
        self.bridge.start()

    # The queue: the bridge's SQS client.
    def receive_message(self, **_):
        batch, self.queue = self.queue, []
        return {"Messages": batch}

    def delete_message(self, **_):
        pass

    # The network: urllib.request.urlopen.
    def urlopen(self, request, timeout=None):
        if isinstance(request, str):
            assert request.startswith(FILES), request
            path = request.removeprefix(FILES)
            self.note(["download", path])
            if self.on_download:
                self.on_download()
            return io.BytesIO(CONTENTS[path.partition("/")[2]])
        assert request.full_url.startswith(API), request.full_url
        method, params = request.full_url.removeprefix(API), json.loads(request.data)
        with self.changed:
            if method == "sendChatAction":
                self.typing[params["chat_id"]] = self.typing.get(params["chat_id"], 0) + 1
            self.note([method, params])
            if method == "getFile":
                data = CONTENTS.get(params["file_id"])
                if data is None:
                    return self.refusal(request, "Bad Request: wrong file_id or the file is temporarily unavailable")
                result = {"file_path": f"files/{params['file_id']}", "file_size": len(data)}
            elif method == "sendMessage":
                if self.refuse_html and params.get("parse_mode") and self.refuse_html in params["text"]:
                    return self.refusal(request, "Bad Request: can't parse entities: unsupported start tag")
                self.message_id += 1
                result = {"message_id": self.message_id}
            else:
                result = True
        return io.BytesIO(json.dumps({"ok": True, "result": result}).encode())

    @staticmethod
    def refusal(request, description):
        body = json.dumps({"ok": False, "error_code": 400, "description": description}).encode()
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(body))

    def note(self, request):
        with self.changed:
            self.requests.append(request)
            self.changed.notify_all()

    # The provider: turn_core._run_agent.
    def run_agent(self, agent, session, text, chat_id, user_id, turn, images, account, trace_id, task_kind=None,
                  conv_id=None, model=None, **_):
        self.runs.append({"agent": agent, "session": session, "chat_id": chat_id, "user_id": user_id, "prompt": text,
                          "images": list(images), "account": account, "kind": task_kind})
        if not task_kind:  # "typing" comes from a thread of its own: let it be first, as it is in practice
            self.chat_runs[chat_id] = self.chat_runs.get(chat_id, 0) + 1
            self.until(lambda: self.typing.get(chat_id, 0) >= self.chat_runs[chat_id])
        session = session or f"{agent}-session-{len(self.runs)}"
        answer = next((a for end, a in self.answers.items() if text.rstrip().endswith(end)),
                      f"{agent} answers: {text.splitlines()[-1]}")
        if callable(answer):
            answer = answer(turn, agent)
        if turn is not None and turn.aborted:
            return (None, "", None), "aborted", turn.abort_reason, ""
        if isinstance(answer, str):
            answer = answer, None, "ok", None, ""
        reply, limit, outcome, reason, out = answer
        return (session, reply, limit), outcome, reason, out

    # What a case does.
    def until(self, ready):
        end = time.monotonic() + WAIT
        with self.changed:
            while not ready():
                assert time.monotonic() < end, f"timed out; requests: {self.requests}"
                self.changed.wait(0.01)

    def idle(self):
        with self.bridge.cond:
            return not (self.queue or self.bridge.pending or self.bridge.running or self.bridge.settings_barrier.lanes)

    def put(self, text="", wait=True, **body):
        self.sent += 10
        message = {"chat_id": OWNER, "user_id": str(OWNER), "text": text, "message_id": self.sent, **body}
        self.queue.append({"MessageId": f"m{self.sent}", "ReceiptHandle": f"r{self.sent}", "Body": json.dumps(message),
                           "Attributes": {"SentTimestamp": str(self.sent)}})
        if wait:
            self.run()
        return self.sent

    def run(self):
        self.bridge.poll(0)
        self.until(self.idle)

    def start(self):
        """Take the queued message and wait until its agent runs and the chat shows "typing"."""
        runs = len(self.runs)
        self.bridge.poll(0)
        self.until(lambda: len(self.runs) > runs and sum(self.typing.values()) >= len(self.runs))

    def tap(self, label):
        """Tap the newest button with this label, as the wake bot queues it. Nothing waits for the result."""
        data = next(button["callback_data"] for _, params in reversed(self.requests) if isinstance(params, dict)
                    for row in (params.get("reply_markup") or {}).get("inline_keyboard", ()) for button in row
                    if button["text"].startswith(label))
        action, *rest = data.split(":")[1:]
        self.put(wait=False, **({"command": "stay", "token": rest[0]} if action == "stay" else
                                {"command": "fallback", "agent": rest[0], "route_offer": rest[1]}))
        self.bridge.poll(0)

    def reply_to(self, message_id, text, wait=True, **body):
        return self.put(text, wait, reply_to={"message_id": message_id, "from": "bot", "name": None, "partial": False,
                                              "text": "an old answer", "media": None}, **body)

    def two_conversations(self):
        """A on claude and B on codex, B current. -> the message id of A's answer."""
        self.put("plan the garden")
        answer = self.message_id
        self.put("/new codex-main")
        self.put("sort the taxes")
        return answer


# --- Cases ---------------------------------------------------------------------

def photo(n=1, **more):
    return {"kind": "photo", "file_id": f"photo-{n}", "name": None, "mime": "image/jpeg", "size": 5, **more}


PDF = {"kind": "document", "file_id": "pdf-1", "name": "tax return.pdf", "mime": "application/pdf", "size": 13}


def limited(turn, agent):
    return f"{agent} error: You've hit your 5-hour limit · resets 9pm (UTC)", LIMIT, "error", "usage_limit", ""


def failed(turn, agent):
    return f"{agent} error: the process ended early", None, "error", "provider_error", ""


def until_stopped(turn, agent):
    end = time.monotonic() + WAIT
    while not turn.aborted and time.monotonic() < end:
        time.sleep(0.005)
    return "never sent"


def short_answer(host):
    host.put("what is 2+2", update_id=81, trace_id="t_" + "a" * 16)


def group_answer(host):
    host.put("what is 2+2", chat_id=GROUP, group_interaction=True)


def three_parts(host):
    host.answers["tell me everything"] = "\n\n".join(f"## Part {n}\n\n{PARAGRAPH}\n\n{PARAGRAPH}" for n in range(1, 4))
    host.put("tell me everything")


def code_and_links(host):
    host.answers["show me"] = ("Use **this** [guide](https://example.com/a_b?x=1&y=2):\n\n```python\nif a < b:\n"
                               "    print('a & b')\n```\n\n- `one_two`\n- _three_")
    host.put("show me")


def refused_markdown(host):
    host.answers["format it"] = f"**First** part\n\n{PARAGRAPH}\n\n{PARAGRAPH}\n\n{PARAGRAPH}"
    host.refuse_html = "<b>First</b>"
    host.put("format it")


def reply_switches(host):
    host.reply_to(host.two_conversations(), "and the roses?")


def stay(host):
    old = host.two_conversations()
    host.answers["and the roses?"] = lambda turn, agent: (until_stopped(turn, agent) if agent == "claude"
                                                          else "codex: the roses are fine")
    host.reply_to(old, "and the roses?", wait=False)
    host.start()
    host.tap("Stay")
    host.until(host.idle)


def stay_during_download(host):
    old = host.two_conversations()

    def tap():
        host.on_download = None
        host.tap("Stay")

    host.on_download = tap
    host.reply_to(old, "what is this?", file=photo())


def photo_turn(host):
    host.put("what is this?", file=photo())


def photo_without_caption(host):
    host.put(file=photo())


def document_turn(host):
    host.put("summarize", file=PDF)


def album(host):
    for n in (1, 2):
        host.put("both of these" if n == 1 else "", wait=False, file=photo(n), media_group_id="g1")
    host.run()


def album_one_fails(host):
    host.put("both of these", wait=False, file=photo(1), media_group_id="g1")
    host.put(wait=False, file=photo(9), media_group_id="g1")
    host.run()


def download_fails(host):
    host.put("what is this?", file=photo(9))


def file_too_large(host):
    host.put("read it", file=dict(PDF, size=21 * 1024 * 1024))


def file_without_id(host):
    host.put("read it", file=dict(PDF, file_id=None))


def unreadable_file(host):
    host.put("/new codex-main")
    host.put("summarize", file=PDF)


def usage_limit(host):
    host.put("hello")
    host.answers["plan my day"] = lambda turn, agent: limited(turn, agent) if agent == "claude" else "codex: done"
    host.put("plan my day")


def continue_tap(host):
    usage_limit(host)
    host.tap("Continue")
    host.until(host.idle)


def continue_hits_a_limit(host):
    host.answers["plan my day"] = limited
    host.put("plan my day")
    host.tap("Continue")
    host.until(host.idle)


def continue_tap_twice(host):
    usage_limit(host)
    host.tap("Continue")
    host.until(host.idle)
    host.tap("Continue")
    host.until(lambda: host.idle() and "Not changed" in str(host.requests[-1]))  # sent after the turn ends


def failed_provider(host):
    host.answers["break"] = failed
    host.put("break")


def stopped_by_new(host):
    host.answers["a slow question"] = until_stopped
    host.put("a slow question", wait=False)
    host.start()
    host.put("/new")
    host.put("something else")


def task_result(host):
    host.answers["check the news"] = "**Two** new [stories](https://example.com/news)"
    host.put("check the news", message_id=None, task={"id": "t1", "summary": "Daily news"})
    host.reply_to(host.message_id, "tell me more")


def task_no_update(host):
    host.answers["check the news"] = "NO_UPDATE"
    host.put("check the news", message_id=None, task={"id": "t1", "summary": "Daily news"})


def idle_notice(host):
    out = json.dumps({"metrics": {"usage": {"input_tokens": 5, "cache_read_input_tokens": 89_995}, "num_turns": 1,
                                  "total_cost_usd": 0.62}})
    answer = f"A long topic with **bold** text & more\n\n{PARAGRAPH}\n\n{PARAGRAPH}\n\n{PARAGRAPH}"
    host.answers["a long topic"] = lambda turn, agent: (answer, None, "ok", None, out)
    host.put("a long topic")
    host.bridge.idle_tick(int(host.bridge.state[str(OWNER)]["last_reply"]) + 35 * 60)
    host.put("go on")
    host.bridge.idle_tick(int(time.time()))


def long_conversation(host):
    out = json.dumps({"metrics": {"usage": {"input_tokens": 5, "cache_read_input_tokens": 129_995}, "num_turns": 1}})
    host.answers["a long topic"] = lambda turn, agent: ("**Done**", None, "ok", None, out)
    host.put("a long topic")


def two_chats_at_once(host):
    """The first chat's turn answers only after the second chat got its own answer."""
    def slow(turn, agent):
        host.until(lambda: any(method == "sendMessage" and params["chat_id"] == GROUP
                               for method, params in host.requests))
        return "the private answer"

    host.answers.update({"the private one": slow, "the group one": "the group answer"})
    host.put("the private one", wait=False)
    host.start()
    host.put("the group one", chat_id=GROUP, group_interaction=True)


CASES = {
    "short answer": short_answer,
    "answer in a group": group_answer,
    "answer in three parts": three_parts,
    "Markdown with code and links": code_and_links,
    "a Markdown part Telegram refuses": refused_markdown,
    "a reply switches conversation": reply_switches,
    "Stay stops the turn and runs it in the previous conversation": stay,
    "Stay while the photo downloads": stay_during_download,
    "photo": photo_turn,
    "photo without a caption": photo_without_caption,
    "document": document_turn,
    "album": album,
    "album with one failed download": album_one_fails,
    "a file whose download fails": download_fails,
    "a file over the limit": file_too_large,
    "a file without an id": file_without_id,
    "a file the profile can't read": unreadable_file,
    "usage limit with a fallback offer": usage_limit,
    "Continue tap": continue_tap,
    "Continue tap, and that profile is limited too": continue_hits_a_limit,
    "Continue tap on an old button": continue_tap_twice,
    "failed provider": failed_provider,
    "turn stopped by /new": stopped_by_new,
    "scheduled task result, then a reply to it": task_result,
    "scheduled task with NO_UPDATE": task_no_update,
    "idle notice on the last part, then the next answer": idle_notice,
    "long conversation notice on the answer": long_conversation,
    "two chats at once": two_chats_at_once,
}


def settled(value, home):
    """value with the home directory, PARAGRAPH, random ids and clock times replaced."""
    now, ids = time.time(), {}

    def text(s):
        s = s.replace(home, "$HOME").replace(PARAGRAPH, "$PARAGRAPH")
        s = re.sub(r"\b1[0-9]{9}\b", "$time", s)
        s = re.sub(r"\b[01]\d/[0-3]\d(?: [0-2]\d:[0-5]\d)?\b", "$date", s)  # in the text of a switch notice
        return re.sub(r"\b(?:t_)?(?:[0-9a-f]{16}|[0-9a-f]{8})\b", lambda m: ids.setdefault(m[0], f"$id{len(ids) + 1}"), s)

    def walk(v):
        if isinstance(v, dict):
            return {text(k): walk(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [walk(x) for x in v]
        if isinstance(v, str):
            return text(v)
        if isinstance(v, (int, float)) and abs(v - now) < 86400:
            return "$time"
        return v

    return walk(value)


@contextlib.contextmanager
def offline(home, run_agent, urlopen, *, log=None):
    """The bridge module with two profiles, its files under home, and the provider and the network replaced.

    run_agent=None keeps the real turn_core._run_agent (the caller replaces what it starts), urlopen=None leaves the
    Bot API's urlopen to the caller, and log (a text stream) gets the bridge's log lines."""
    with contextlib.ExitStack() as stack:
        def swap(target, **values):
            stack.enter_context(mock.patch.multiple(target, **values))

        swap(tb, STATE_FILE=pathlib.Path(home) / "chats.json", chat_agents=lambda: ["claude", "codex"],
             default_agent=lambda: "claude", timezone_name=lambda: "UTC",
             agent_features=lambda agent, model=None, **_: CAN_READ[agent])
        if run_agent is not None:
            swap(tb, _run_agent=run_agent)
        swap(tb.job_routes, load=lambda: {"rules": {}}, problem=lambda *args, **kwargs: None)
        swap(tb.host_config, chat_fallback=lambda *args: ["codex"])
        swap(chat_files, FILES_DIR=pathlib.Path(home) / "files", local_now=lambda tz_name: WHEN)
        if urlopen is not None:
            swap(telegram_api.urllib.request, urlopen=urlopen)
        swap(chat_idle, minutes=lambda cfg=None: 30, nudge_tokens=lambda cfg=None: 120_000)
        swap(chat_album, ALBUM_WAIT=0.05)
        # Settings changes run on the test's thread, so their messages have a fixed place in the order.
        swap(settings_barrier.Change, threaded=settings_barrier.Change.run)
        stack.enter_context(contextlib.redirect_stdout(io.StringIO() if log is None else log))
        yield


def replay(name, wire):
    """Run one case. -> {"requests", "runs", "state"}"""
    with tempfile.TemporaryDirectory() as home, \
            offline(home, lambda *args, **kwargs: host.run_agent(*args, **kwargs),
                    lambda *args, **kwargs: host.urlopen(*args, **kwargs)):
        host = Host(wire, home)
        CASES[name](host)
        state = json.loads(tb.STATE_FILE.read_text()) if tb.STATE_FILE.exists() else {}
        return settled({"requests": host.requests, "runs": host.runs, "state": state}, home)


def main():
    cases = {name: replay(name, lambda client: client) for name in CASES}
    print(json.dumps({"recorded_from": BASELINE, "cases": cases}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
