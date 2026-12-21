"""Codex 0.173.0 v2 stdio through the real provider pipelines and chat preview reader."""

import json
import os
import subprocess
import time
from contextlib import contextmanager
from unittest.mock import patch

import support
from test_chat_fallback import GATEWAY_ADMISSION_REFUSAL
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
proxy = "unexpected status 503 Service Unavailable: upstream request timed out"
quota = "You’ve hit your usage limit. Try again at 9:05 PM."
if sys.argv[1] == "exec":
    log(prompt=sys.stdin.read())
    send(type="thread.started", thread_id=thread)
    send(type="turn.started")
    if scenario.startswith("unsupported_"):
        message = {"unsupported_proxy": proxy, "unsupported_quoted": proxy + " (model_not_found)",
                   "unsupported_quota": quota, "unsupported_admission": os.environ.get("ADMISSION")}[scenario]
        send(type="error", message=message)
        send(type="turn.failed", error=dict(message=message))
        sys.exit(1)
    send(type="item.completed", item=dict(id="item_0", type="agent_message", text="Ordinary answer."))
    send(type="turn.completed")
    sys.exit()
assert sys.argv[-3:] == ["app-server", "--listen", "stdio://"]
print("debug hidden", file=sys.stderr)
init = receive()
if scenario.startswith("unsupported"):
    sys.exit(2)
send(id=init["id"], result=dict(userAgent="codex/0.173.0", codexHome=os.environ["CODEX_HOME"],
                                  platformFamily="unix", platformOs="linux"))
assert receive()["method"] == "initialized"
request = receive()
if request["method"] == "config/read":
    assert request["params"] == dict(cwd=os.getcwd(), includeLayers=False)
    config = dict(model_provider=os.environ.get("CONFIG_PROVIDER"), model=os.environ.get("CONFIG_MODEL"))
    send(id=request["id"], result=dict(config=config, origins={}))
    request = receive()
params = request["params"]
if scenario == "rules":
    send(method="configWarning", params=dict(summary="Error parsing rules; custom rules not applied.", details="hidden"))
roots = next((json.loads(s.split("=",1)[1]) for s in sys.argv if s.startswith("sandbox_workspace_write.writable_roots=")), [])
sandbox = {"workspace-write":"workspaceWrite", "read-only":"readOnly", "danger-full-access":"dangerFullAccess"}
policy = dict(type=sandbox[params["sandbox"]])
if roots:
    policy.update(networkAccess=True, writableRoots=roots)
restore = request["method"] == "thread/resume" and not (params.get("model") or params.get("modelProvider"))
previous = "019b32f4-3333-7444-8555-000000000003"
history = request["method"] == "thread/resume" and not params.get("excludeTurns")
turns = [dict(id=previous, status="completed", error=None, items=[
    dict(type="agentMessage", id="old", text="hidden history", phase="final_answer")])] if history else []
send(id=request["id"], result=dict(thread=dict(id=thread, turns=turns), cwd=os.getcwd(), sandbox=policy,
                                   model=params.get("model", "previous" if restore else "default"),
                                   reasoningEffort="high" if restore else None,
                                   modelProvider=params.get("modelProvider","openai"),
                                   approvalPolicy="never", approvalsReviewer="user"))
usage = dict(inputTokens=100, cachedInputTokens=40, cacheWriteInputTokens=0,
             outputTokens=8, reasoningOutputTokens=3, totalTokens=108)
snapshot = dict(last=usage, total=usage, modelContextWindow=45056)
# The pinned server sends restored usage after thread/resume, before the next turn lifecycle.
if history and scenario != "resume_missing":
    if scenario == "resume_unchanged":
        usage.pop("cacheWriteInputTokens")  # optional, defaults to zero in the v2 schema
    notify("thread/tokenUsage/updated", turnId="other" if scenario == "resume_wrong" else previous,
           tokenUsage=snapshot)
    usage["cacheWriteInputTokens"] = 0
req = receive()
assert req["method"] == "turn/start"
if scenario == "disconnect":
    sys.exit(1)
started = dict(id=turn, items=[], status="inProgress", error=None)
send(method="turn/started", params=dict(threadId=thread, turn=started))
send(id=req["id"], result=dict(turn=started))
item("completed", type="userMessage", id="user", content=req["params"]["input"])
def fail(message, info):
    error = dict(message=message, codexErrorInfo=info, additionalDetails="hidden")
    notify("error", error=error, willRetry=False)
    end("failed", error=error)
    sys.exit()
if scenario == "used_quota" or scenario.startswith("resume_"):
    if scenario == "resume_increased":
        snapshot["total"] = dict(usage, inputTokens=150, outputTokens=10, totalTokens=160)
        snapshot["last"] = dict(usage, inputTokens=50, outputTokens=2, reasoningOutputTokens=0, totalTokens=52)
    elif scenario == "resume_incomplete":
        usage.pop("reasoningOutputTokens")
    notify("thread/tokenUsage/updated", tokenUsage=snapshot)
    send(method="account/rateLimits/updated", params=dict(rateLimits=dict(limitId="codex")))
    fail(quota, "usageLimitExceeded")
if scenario == "quota":
    fail(quota, "usageLimitExceeded")
if scenario == "diagnostic":
    fail("debug hidden usage limit. Try again at 9:05 PM.", "other")
if scenario == "bad_reset":
    fail("You’ve hit your usage limit. Try again at hidden.", "usageLimitExceeded")
if scenario == "overloaded":
    fail("Selected model is at capacity. Please try a different model.", "serverOverloaded")
if scenario == "model":
    fail("The model 'model' does not exist.", "modelNotFound")
if scenario == "http_quota":
    fail("unexpected status 429 Too Many Requests: hidden", dict(httpConnectionFailed=dict(httpStatusCode=429)))
if scenario == "disconnected":
    fail("You’ve hit your usage limit.", dict(responseStreamDisconnected=dict(httpStatusCode=429)))
if scenario in ("proxy", "admission"):
    fail(os.environ.get("ADMISSION", proxy),
         dict(httpConnectionFailed=dict(httpStatusCode=503)))
item("started", type="reasoning", id="r", summary=[], content=[])
notify("item/reasoning/textDelta", itemId="r", delta="hidden", contentIndex=0)
item("completed", type="reasoning", id="r", summary=["hidden"], content=["hidden"])
item("completed", type="agentMessage", id="note", text="Checking now.", phase="commentary")
command = dict(type="commandExecution", id="call_1", command="echo hidden", cwd=os.getcwd(), commandActions=[])
item("started", **command, status="inProgress")
notify("item/commandExecution/outputDelta", itemId="call_1", delta="hidden")
item("completed", **command, status="completed", exitCode=0, aggregatedOutput="hidden")
if scenario == "late_quota":
    fail("You’ve hit your usage limit. Try again at Jan 2nd, 2027 9:05 PM.", "usageLimitExceeded")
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

    def start(self, provider, session, env, **options):
        account = self.tmp / ("account-" + provider)
        env = dict(HOME=str(self.tmp), PATH=f"{self.bin}:{os.environ['PATH']}", RA_WORKDIR=str(self.work),
                   RA_ACCOUNT_DIR=str(account), CODEX_HOME=str(account), RA_GATEWAY_CLIENT_FILE=str(self.tmp / "client.json"),
                   RA_GPU_TOOL=str(self.gpu), RA_LAUNCH_SETTINGS='{"tool_trace":"on"}',
                   RA_TRACES=str(self.tmp / "traces")) | env
        script = (f". '{support.ROOT}/host/lib/common.sh'; . '{support.ROOT}/host/providers/{provider}/provider.sh'; "
                  'provider_chat "$1"')
        return subprocess.Popen(["bash", "-euo", "pipefail", "-c", script, "fixture", session or ""],
                                env={k: v for k, v in env.items() if v is not None}, text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True, **options)

    @contextmanager
    def run_chat(self, provider="codex", session="", scenario="normal", enabled=True, **extra):
        model = {"codex": "model", "local": "local-qwen", "deepseek": "deepseek-flash"}[provider]
        env = dict(RA_TRACE_ID=TRACE, RA_ATTEMPT_ID="t_0123456789abcdff", RA_MODEL=model,
                   RA_CONV_ID="c0ffee01", RA_REASONING_EFFORT="high", RA_INSTRUCTIONS="hidden instructions",
                   RA_IMAGES=str(self.image), RA_REPLY_TEXTS="1", RA_ORDERED_ROUTE="1", SCENARIO=scenario) | extra
        turn = chat_turn.Turn("42", body={"chat_id": 42})
        settings = {"values": {"telegram_streaming": "on" if enabled else "off"}}
        with patch.object(live_reply.host_config, "owner_settings_snapshot", return_value=(self.store, settings)), \
                live_reply.interactive(turn, self.channel, turn.body), live_reply.launch(turn, env, TRACE) as options:
            with self.start(provider, session, env, **options) as proc:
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

    def test_cli_managed_resume_resets_model_and_one_turn_effort(self):
        with self.run_chat(enabled=False, RA_MODEL=None) as (_, proc):
            session = self.finish(proc)["session_id"]
        for effort, provider, model in ((None, None, None), ("high", "custom", "configured"),
                                        (None, "custom", None)):
            with self.run_chat(session=session, RA_MODEL=None, RA_REASONING_EFFORT=effort,
                               CONFIG_PROVIDER=provider, CONFIG_MODEL=model) as (_, proc):
                self.assertEqual(self.finish(proc)["session_id"], session)
            resume, dispatch = [r["params"] for r in self.calls()
                                if r.get("method") in ("thread/resume", "turn/start")][-2:]
            self.assertEqual(resume["threadId"], session)
            self.assertEqual(resume["modelProvider"], provider or "openai")
            self.assertEqual(resume.get("model"), model)
            self.assertEqual(dispatch.get("effort"), effort)
        invocations = [r["argv"] for r in self.calls() if "argv" in r]
        self.assertEqual(invocations[0][0], "exec")
        self.assertEqual(['model_reasoning_effort="high"' in args for args in invocations], [True, False, True, False])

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
        for scenario in ("unsupported", "rules", "disconnect", "quota", "used_quota", "late_quota", "diagnostic",
                         "bad_reset"):
            with self.subTest(scenario=scenario), self.run_chat(scenario=scenario) as (_, proc):
                result = self.finish(proc)
                calls = self.calls()
                self.assertEqual(sum(c.get("method") == "turn/start" or "prompt" in c for c in calls), 1)
                self.assertEqual("prompt" in calls[-1], scenario in ("unsupported", "rules"))
                _, _, limit = chat_reply.parse_reply("codex", 0, json.dumps(result), "")
                expected = {"quota": {"resets": "at 9:05 PM", "safe_retry": "quota"},
                            "late_quota": {"resets": "at Jan 2nd, 2027 9:05 PM"},
                            "used_quota": {"resets": "at 9:05 PM"},
                            "bad_reset": {"resets": None, "safe_retry": "quota"}}
                self.assertEqual(limit, expected.get(scenario))
                self.assertEqual(result.get("safe_retry"), (limit or {}).get("safe_retry"))
                if scenario in ("unsupported", "rules"):
                    self.assertEqual(calls[-1]["prompt"].strip(), "hidden prompt")
                    self.assertEqual(result["text"], "Ordinary answer.")
                else:
                    self.assertTrue(result["error"])
                (self.tmp / "calls").unlink()
        self.assertTrue(any(e.get("reason") == "transport" for e in self.traces()))
        self.assertNotIn("hidden", str((self.traces(), self.client_api.calls)))

    def test_retry_requires_a_matching_error_code_and_message(self):
        for scenario, expected in (("model", "model_refused"), ("overloaded", "capacity"), ("unsupported_quoted", None),
                                   ("http_quota", "quota"), ("disconnected", None)):
            with self.subTest(scenario=scenario), self.run_chat(scenario=scenario) as (_, proc):
                result = self.finish(proc)
                self.assertEqual(result.get("safe_retry"), expected)
                self.assertEqual(bool(result.get("limited")), expected == "quota")
        for scenario in ("admission", "unsupported_admission"):
            for message, expected in ((GATEWAY_ADMISSION_REFUSAL, "capacity"),
                                      (GATEWAY_ADMISSION_REFUSAL + " after forwarding", None)):
                with self.run_chat("deepseek", scenario=scenario, ADMISSION=message) as (_, proc):
                    result = self.finish(proc)
                    self.assertEqual(result.get("safe_retry"), expected)
        with self.run_chat(scenario="unsupported_admission", ADMISSION=GATEWAY_ADMISSION_REFUSAL) as (_, proc):
            self.assertNotIn("safe_retry", self.finish(proc))

    def test_interactive_route_replays_only_confirmed_refusals(self):
        tb = turn_core
        chain = ["codex-main", "codex-alt"]
        launches = []

        def start(agent, account, session, extra, root, *, legacy_gateway_resume, **options):
            launches.append(account)
            extra["SCENARIO"] = scenario if account == "main" else "normal"
            return self.start(agent, session, extra, **options)

        (self.tmp / "release").touch()
        settings = {"values": {"telegram_streaming": "on"}}
        self.enterContext(patch.multiple(tb, STATE_FILE=self.tmp / "chats.json", instructions=lambda _: "",
                                         default_agent=lambda: "codex", chat_agents=lambda: ["codex"],
                                         load_route_state=lambda _: {"chain": chain, "rules": {}}))
        self.enterContext(patch.object(tb.host_config, "owner_settings_snapshot", return_value=(self.store, settings)))
        self.enterContext(patch.object(tb.named_profiles, "load", return_value={}))
        self.enterContext(patch.object(tb.accounts, "logged_in", return_value=True))
        self.enterContext(patch.object(tb.accounts, "start_chat", side_effect=start))
        self.enterContext(patch.object(tb.gpu_wake, "before_turn", return_value=None))
        self.enterContext(patch.object(tb.turn_record, "kill_strays"))
        self.enterContext(patch.object(tb.tracing, "append"))
        self.enterContext(patch.object(tb.transcript_record, "record"))
        self.enterContext(patch.object(tb.chat_handoff, "carry", return_value=("", False)))
        for scenario in ("proxy", "unsupported_proxy", "unsupported_quoted", "unsupported_quota",
                         "late_quota", "diagnostic", "quota", "resume_unchanged", "resume_increased",
                         "resume_missing", "resume_wrong", "resume_incomplete"):
            with self.subTest(scenario=scenario):
                launches.clear()
                (self.tmp / "calls").unlink(missing_ok=True)
                resume = scenario.startswith("resume_")
                state = {"42": dict(tb.new_chat("codex", "main"), session=SESSION)} if resume else {}
                tb.handle(self.channel, {"42"}, state, {"chat_id": 42, "user_id": 42, "text": "Please check."})
                retry = scenario in ("quota", "unsupported_quota", "resume_unchanged")
                self.assertEqual(launches, ["main", "alt"] if retry else ["main"])
                calls = self.calls()
                self.assertEqual(sum("prompt" in c for c in calls), int(scenario.startswith("unsupported_")))
                self.assertEqual(sum("prompt" in c or c.get("method") == "turn/start" for c in calls), len(launches))
                if resume:
                    self.assertEqual([c["params"]["threadId"] for c in calls if c.get("method") == "thread/resume"],
                                     [SESSION])
                if scenario == "late_quota":
                    self.assertEqual(state["42"]["stalled"]["text"], "Please check.")
                    self.assertEqual(state["42"]["stalled"]["resets"], "at Jan 2nd, 2027 9:05 PM")
                elif resume and not retry:
                    self.assertEqual(state["42"]["stalled"]["resets"], "at 9:05 PM")
                else:
                    self.assertNotIn("stalled", state["42"])
        self.assertNotIn("hidden", str((self.traces(), self.client_api.calls)))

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
