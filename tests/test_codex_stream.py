"""Codex 0.173.0 v2 stdio through the real provider pipelines and chat preview reader."""

import json
import os
import subprocess
import time
from contextlib import contextmanager
from unittest.mock import patch

import support
from test_live_reply import Client
from test_local_provider import GatewayChatHarness
from chat import chat_reply, chat_turn, live_reply, owner_notice, telegram_preview, turn_core
from ra_common.user_settings import Store

TRACE = "t_0123456789abcdef"
SESSION = "019b32f4-1111-7222-8333-000000000001"

# A distinct process. The controller withholds the completed message until it
# observes the draft. No sleeps in the model stream, and no real CLI or login.
SERVER = r'''
import json, os, select, signal, sys
from pathlib import Path

home = Path.home()
thread = "019b32f4-1111-7222-8333-000000000001"
turn = "019b32f4-2222-7333-8444-000000000002"
scenario = os.environ["SCENARIO"]
assert "RA_PROGRESS_FD" not in os.environ
def log(**data):
    with (home / "calls").open("a") as f:
        print(json.dumps(data), file=f)

def send(**data):
    print(json.dumps(data), flush=True)

def receive():
    req = json.loads(input())
    log(**req)
    return req

def notify(method, **data):
    send(method=method, params=dict(threadId=thread, turnId=turn) | data)

def item(stage, **data):
    notify("item/" + stage, item=data, **{stage + "AtMs": 1700000000000})

def end(status, **data):
    send(method="turn/completed", params=dict(threadId=thread, turn=dict(id=turn, status=status, items=[], **data)))

log(argv=sys.argv[1:], home=os.environ["CODEX_HOME"], gateway="RA_GATEWAY_API_KEY" in os.environ)
if sys.argv[1] == "exec":
    log(prompt=sys.stdin.read())
    send(type="thread.started", thread_id=thread)
    send(type="item.completed", item=dict(id="item_0", type="agent_message", text="Ordinary answer."))
    send(type="turn.completed")
    sys.exit()
assert sys.argv[-3:] == ["app-server", "--listen", "stdio://"]
print("debug hidden", file=sys.stderr)
init = receive()
if scenario == "unsupported":
    sys.exit(2)
send(id=init["id"], result=dict(userAgent="codex/0.173.0", codexHome=os.environ["CODEX_HOME"],
                                  platformFamily="unix", platformOs="linux"))
assert receive()["method"] == "initialized"
request = receive()
params = request["params"]
if scenario == "rules":
    send(method="configWarning", params=dict(summary="Error parsing rules; custom rules not applied.", details="hidden"))
roots = next((json.loads(s.split("=",1)[1]) for s in sys.argv if s.startswith("sandbox_workspace_write.writable_roots=")), [])
sandbox = {"workspace-write":"workspaceWrite", "read-only":"readOnly", "danger-full-access":"dangerFullAccess"}
policy = dict(type=sandbox[params["sandbox"]])
if roots:
    policy.update(networkAccess=True, writableRoots=roots)
send(id=request["id"], result=dict(thread=dict(id=thread, turns=[]), cwd=os.getcwd(), sandbox=policy,
                                   model=params["model"], modelProvider=params.get("modelProvider","openai"),
                                   approvalPolicy="never", approvalsReviewer="user"))
req = receive()
assert req["method"] == "turn/start"
if scenario == "disconnect":
    sys.exit(1)
started = dict(id=turn, items=[], status="inProgress", error=None)
send(method="turn/started", params=dict(threadId=thread, turn=started))
send(id=req["id"], result=dict(turn=started))
item("completed", type="userMessage", id="user", content=req["params"]["input"])
if scenario in ("quota", "diagnostic"):
    message = ("You've hit your usage limit. Try again at 9:05 PM." if scenario == "quota"
               else "debug hidden usage limit. Try again at hidden.")
    end("failed", error=dict(message=message, codexErrorInfo="usageLimitExceeded" if scenario=="quota" else "other"))
    sys.exit()
item("started", type="reasoning", id="r", summary=[], content=[])
notify("item/reasoning/textDelta", itemId="r", delta="hidden", contentIndex=0)
item("completed", type="reasoning", id="r", summary=["hidden"], content=["hidden"])
item("completed", type="agentMessage", id="note", text="Checking now.", phase="commentary")
command = dict(type="commandExecution", id="call_1", command="echo hidden", cwd=os.getcwd(), commandActions=[])
item("started", **command, status="inProgress")
notify("item/commandExecution/outputDelta", itemId="call_1", delta="hidden")
item("completed", **command, status="completed", exitCode=0, aggregatedOutput="hidden")
if scenario == "late_quota":
    end("failed", error=dict(message="You've hit your usage limit.", codexErrorInfo="usageLimitExceeded"))
    sys.exit()
mcp = dict(type="mcpToolCall", id="call_2", server="docs", tool="read", arguments={"key":"hidden"})
item("started", **mcp, status="inProgress")
item("completed", **mcp, status="completed", result=dict(content=[{"type":"text","text":"hidden"}]))
item("started", **(command | dict(id="call_3")), status="inProgress")
send(id=91, method="item/commandExecution/requestApproval", params=dict(threadId=thread, turnId=turn,
     itemId="call_3", command="hidden"))
assert "error" in receive()
item("completed", **(command | dict(id="call_3")), status="declined", exitCode=None)
for index, extra in enumerate([dict(phase="analysis"), dict(moderation=dict(moderated=True)), dict(delivery="async")]):
    private = dict(type="agentMessage", id=f"excluded{index}", **extra)
    item("started", **private, text="")
    notify("item/agentMessage/delta", itemId=private["id"], delta="hidden")
    item("completed", type="agentMessage", id=private["id"], text="hidden")
for i, parts in enumerate([("<thi", "nk>hidden"), ("password=", "hidden"), ('{"input":"hidden"', ',"type":"tool_use"}'),
                           ("[Now: ", "hidden]"), ("debug: ", "hidden"), ("NO_", "UPDATE hidden")]):
    key = "private" + str(i)
    item("started", type="agentMessage", id=key, text="", phase="commentary")
    for part in parts:
        notify("item/agentMessage/delta", itemId=key, delta=part)
    item("completed", type="agentMessage", id=key, text="".join(parts), phase="commentary")
answer = dict(type="agentMessage", id="msg_7", phase=None if os.environ.get("RA_GATEWAY_API_KEY") else "final_answer")
item("started", **answer, text="")
for other in ({"threadId":"child"}, {"turnId":"old"}, {"itemId":"call_1"}):
    notify("item/agentMessage/delta", **(dict(itemId="msg_7", delta="hidden") | other))
signal.signal(signal.SIGTERM, signal.SIG_IGN)
notify("item/agentMessage/delta", itemId="msg_7", delta="The answer ")
notify("item/agentMessage/delta", itemId="msg_7", delta="is growing.")
while not (home / "release").exists():
    if select.select([sys.stdin], [], [], .01)[0]:
        stop = receive()
        assert stop["method"] == "turn/interrupt"
        (home / "interrupted").touch()
        sys.exit()
item("completed", **answer, text="The answer is growing. **Done.**")
notify("item/agentMessage/delta", itemId="msg_7", delta="hidden")
usage = dict(inputTokens=100, cachedInputTokens=40, outputTokens=8, reasoningOutputTokens=3, totalTokens=108)
notify("thread/tokenUsage/updated", tokenUsage=dict(last=usage, total=usage, modelContextWindow=45056))
end("completed")
'''


class CodexStreamTest(GatewayChatHarness):
    def setUp(self):
        super().setUp()
        self.client({"local-qwen": None, "deepseek-flash": None}, windows={"local-qwen": 45056, "deepseek-flash": 65536})
        (self.tmp / "server.py").write_text(SERVER)
        self.fake("codex", 'exec python3 -I "$HOME/server.py" "$@"')
        (self.tmp / "files").mkdir()
        self.image = self.tmp / "files" / "photo 1.png"
        self.image.touch()
        self.client_api = Client()
        self.channel = support.notice_sender(self.client_api)
        self.enterContext(patch.object(telegram_preview.Private, "interval", 0.01))
        self.store = Store(None, None, {"timezone": "UTC"})
        self.updates = []
        publish = telegram_preview.Preview.publish

        def record(preview, kind, text, message=None):
            self.updates.append((kind, text))
            publish(preview, kind, text, message)

        self.enterContext(patch.object(telegram_preview.Preview, "publish", record))

    def calls(self):
        return [json.loads(line) for line in (self.tmp / "calls").read_text().splitlines()]

    def traces(self):
        return [json.loads(line) for f in (self.tmp / "traces").glob("*/*.jsonl") for line in f.read_text().splitlines()]

    @contextmanager
    def run_chat(self, provider="codex", session="", scenario="normal", enabled=True, **extra):
        model = {"codex": "model", "local": "local-qwen", "deepseek": "deepseek-flash"}[provider]
        account = self.tmp / ("account-" + provider)
        env = dict(HOME=str(self.tmp), PATH=f"{self.bin}:{os.environ['PATH']}", RA_WORKDIR=str(self.work),
                   RA_ACCOUNT_DIR=str(account), CODEX_HOME=str(account), RA_GATEWAY_CLIENT_FILE=str(self.tmp / "client.json"),
                   RA_GPU_TOOL=str(self.gpu), RA_LAUNCH_SETTINGS='{"tool_trace":"on"}', RA_TRACE_ID=TRACE,
                   RA_ATTEMPT_ID="t_0123456789abcdff", RA_TRACES=str(self.tmp / "traces"), RA_MODEL=model,
                   RA_CONV_ID="c0ffee01", RA_REASONING_EFFORT="high", RA_INSTRUCTIONS="hidden instructions",
                   RA_IMAGES=str(self.image), RA_REPLY_TEXTS="1", RA_ORDERED_ROUTE="1", SCENARIO=scenario)
        env.update(extra)
        script = (f". '{support.ROOT}/host/lib/common.sh'; . '{support.ROOT}/host/providers/{provider}/provider.sh'; "
                  'provider_chat "$1"')
        turn = chat_turn.Turn("42", body={"chat_id": 42})
        settings = {"values": {"telegram_streaming": "on" if enabled else "off"}}
        with patch.object(live_reply.host_config, "owner_settings_snapshot", return_value=(self.store, settings)), \
                live_reply.interactive(turn, self.channel, turn.body), live_reply.launch(turn, env, TRACE) as options:
            with subprocess.Popen(["bash", "-euo", "pipefail", "-c", script, "fixture", session],
                                  env={k: v for k, v in env.items() if v is not None}, text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  start_new_session=True, **options) as proc:
                turn.started(proc)
                proc.stdin.write("hidden prompt")
                proc.stdin.close()
                proc.stdin = None
                try:
                    yield turn, proc
                finally:
                    if proc.poll() is None:
                        turn.abort()

    def wait_for_answer(self, proc):
        deadline = time.monotonic() + 6
        while not any(p.get("text") == "The answer is growing." for p in self.client_api.delivered):
            if proc.poll() is not None:
                self.fail(proc.communicate())
            self.assertLess(time.monotonic(), deadline, self.client_api.calls)
            time.sleep(.01)
        self.assertIsNone(proc.poll())

    def finish(self, proc):
        (self.tmp / "release").touch()
        out, err = proc.communicate(timeout=8)
        self.assertEqual(proc.returncode, 0, err)
        self.assertNotIn("hidden", out + err)
        return json.loads(out)

    def check_route(self, provider):
        with self.run_chat(provider) as (turn, proc):
            self.wait_for_answer(proc)
            observed = turn.preview.last[1]
            result = self.finish(proc)
            self.assertEqual(result["session_id"], SESSION)
            self.assertEqual(result["metrics"]["usage"]["cache_read_input_tokens"], 40)
            self.assertEqual(result["metrics"]["usage"]["output_tokens"], 8)
            _, reply, limit = chat_reply.parse_reply(provider, 0, json.dumps(result), "")
            self.assertIsNone(limit)
            self.assertEqual(reply.process, ("Checking now.",))
            self.assertEqual(reply.final, "The answer is growing. **Done.**")
            turn.preview.resolved(reply.final)
            self.assertEqual(turn.preview.stats["first_answer_ms"], observed)
            final, process = turn_core.answer_of(reply)
            turn.preview.finalize(owner_notice.Origin(42), final, process=process)
        sent, = [p["text"] for m, p, _ in self.client_api.calls if m == "sendMessage"]
        for part in ("Earlier messages", "Checking now.", "The answer is growing. <b>Done.</b>"):
            self.assertEqual(sent.count(part), 1)
        invocation, init, ready, start, dispatch, refusal = self.calls()
        self.assertEqual([r["method"] for r in (init, ready, start, dispatch)],
                         ["initialize", "initialized", "thread/start", "turn/start"])
        self.assertEqual(invocation["home"], str(self.tmp / ("account-" + provider)))
        self.assertEqual(invocation["gateway"], provider != "codex")
        self.assertEqual(start["params"]["approvalPolicy"], "never")
        self.assertNotIn("cwd", start["params"])  # explicit cwd would grant project trust
        self.assertEqual(start["params"]["sandbox"], "workspace-write")
        self.assertEqual(start["params"]["developerInstructions"].strip(), "hidden instructions")
        self.assertEqual(dispatch["params"]["input"][0], dict(type="localImage", path=str(self.image)))
        self.assertEqual(dispatch["params"]["input"][1]["text"].strip(), "hidden prompt")
        self.assertIn("error", refusal)
        args = invocation["argv"]
        self.assertIn("sandbox_workspace_write.network_access=true", args)
        self.assertTrue(any(str(self.tmp / "files") in s for s in args))
        self.assertTrue(any("model_auto_compact_token_limit=" in s for s in args))
        if provider != "codex":
            self.assertEqual(start["params"]["modelProvider"], "ra-gateway")
            self.assertIn('shell_environment_policy.exclude=["RA_GATEWAY_API_KEY"]', args)
            self.assertTrue(any("x-ra-attempt-id" in s and "x-ra-trace-id" in s for s in args))
        else:
            self.assertEqual(dispatch["params"]["effort"], "high")
        traces = self.traces()
        tools = [e for e in traces if e["type"] == "tool"]
        self.assertEqual([(e["provider"], e["kind"], e["outcome"]) for e in tools],
                         [(provider, "shell", "ok"), (provider, "mcp", "ok"), (provider, "shell", "denied")])
        self.assertTrue(all(e["trace_id"] == TRACE for e in traces))
        self.assertTrue(any(e.get("action") == "bridge.app_server" and e["outcome"] == "ok" for e in traces))
        self.assertEqual(self.updates, [("progress", "Checking now."), ("answer", "The answer "),
                                        ("answer", "is growing.")])
        self.assertNotIn("hidden", str((traces, self.client_api.calls)))
        self.assertNotIn("The answer", str(traces))

    def test_codex(self):
        self.check_route("codex")

    def test_local(self):
        self.check_route("local")

    def test_deepseek(self):
        self.check_route("deepseek")

    def test_off_resume_stop_resume(self):
        with self.run_chat(enabled=False) as (turn, proc):
            self.assertIsNone(turn.preview)
            session = self.finish(proc)["session_id"]
        (self.tmp / "release").unlink()
        with self.run_chat(session=session) as (turn, proc):
            self.wait_for_answer(proc)
            turn.abort("owner_stop")
            proc.communicate(timeout=6)
        deadline = time.monotonic() + 4
        while not (self.tmp / "interrupted").exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        self.assertFalse(any(m == "sendMessage" for m, _, _ in self.client_api.calls))
        with self.run_chat(session=session, RA_CODEX_SANDBOX="read-only") as (_, proc):
            self.assertEqual(self.finish(proc)["session_id"], session)
        with self.run_chat(session=session, enabled=False) as (_, proc):
            self.assertEqual(self.finish(proc)["session_id"], session)
        calls = self.calls()
        resume = [c["params"] for c in calls if c.get("method") == "thread/resume"]
        self.assertEqual([p["threadId"] for p in resume], [session, session])
        self.assertEqual(resume[-1]["sandbox"], "read-only")
        self.assertEqual(resume[-1]["cwd"], str(self.work))
        self.assertIn(session, calls[-2]["argv"])
        self.assertEqual(sum(c.get("method") == "turn/interrupt" for c in calls), 1)

    def test_only_startup_can_fall_back_to_exec(self):
        for scenario in ("unsupported", "rules", "disconnect", "quota", "late_quota", "diagnostic"):
            with self.subTest(scenario=scenario), self.run_chat(scenario=scenario) as (_, proc):
                result = self.finish(proc)
                calls = self.calls()
                self.assertEqual(sum(c.get("method") == "turn/start" or "prompt" in c for c in calls), 1)
                self.assertEqual("prompt" in calls[-1], scenario in ("unsupported", "rules"))
                self.assertEqual(result.get("safe_retry"), "quota" if scenario == "quota" else None)
                if scenario == "quota":
                    self.assertEqual(result["resets"], "at 9:05 PM")
                if scenario in ("unsupported", "rules"):
                    self.assertEqual(calls[-1]["prompt"].strip(), "hidden prompt")
                    self.assertEqual(result["text"], "Ordinary answer.")
                else:
                    self.assertTrue(result["error"])
                (self.tmp / "calls").unlink()
        self.assertTrue(any(e.get("reason") == "transport" for e in self.traces()))

    def test_preview_failure_never_replays(self):
        self.client_api.fail = True
        with self.run_chat("deepseek") as (turn, proc):
            result = self.finish(proc)
            self.assertGreater(turn.preview.stats["failures"], 0)
        self.assertEqual(result["text"], "The answer is growing. **Done.**")
        self.assertEqual(sum(c.get("method") == "turn/start" for c in self.calls()), 1)
        self.assertFalse(any("prompt" in c for c in self.calls()))

    def test_unattended_and_reviewer_keep_exec(self):
        for flags in (dict(RA_UNATTENDED_ROUTE="1"), dict(RA_TASK_KIND="task"), dict(RA_READONLY="1")):
            with self.run_chat(**flags) as (_, proc):
                self.assertEqual(self.finish(proc)["text"], "Ordinary answer.")
        self.assertEqual([c["argv"][0] for c in self.calls() if "argv" in c], ["exec"] * 3)
