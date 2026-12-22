"""Codex 0.173.0 v2 stdio through the real provider pipelines and chat preview reader."""

import json
import os
import subprocess
import threading
import time
from contextlib import contextmanager, nullcontext
from unittest.mock import patch

import support
from test_chat_fallback import GATEWAY_ADMISSION_REFUSAL
from test_live_reply import Client
from test_local_provider import GatewayChatHarness
from chat import chat_reply, chat_turn, live_reply, owner_notice, provider_progress, telegram_preview, turn_core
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

def gateway_503():
    # Resolve the generated provider table and the CLI overrides independently
    # of the wrapper. Each stream attempt has its own HTTP retry budget.
    import http.client, tomllib
    from contextlib import closing
    from urllib.parse import urlsplit
    config = tomllib.loads((Path(os.environ["CODEX_HOME"]) / "config.toml").read_text())
    selected = config.get("model_provider", "openai")
    provider = config["model_providers"]["ra-gateway"]
    unbounded = config.get("features", {}).get("unbounded_connection_retries", True)
    for i, arg in enumerate(sys.argv):
        if arg == "-c":
            settings = tomllib.loads(sys.argv[i+1])
            selected = settings.get("model_provider", selected)
            provider.update(settings.get("model_providers", {}).get("ra-gateway", {}))
            unbounded = settings.get("features", {}).get("unbounded_connection_retries", unbounded)
    assert selected == "ra-gateway"
    requests, streams = provider["request_max_retries"], provider["stream_max_retries"]
    log(retries=[requests, streams, unbounded])
    url = urlsplit(provider["base_url"] + "/responses")
    assert url.hostname == "127.0.0.1"
    for stream in range(streams + 1):
        if stream:
            message = f"Reconnecting... {stream}/{streams}"
            if sys.argv[1] == "exec":
                send(type="error", message=message)
            else:
                notify("error", error=dict(message=message), willRetry=True)
        for attempt in range(requests + 1):
            with closing(http.client.HTTPConnection(url.hostname, url.port, timeout=2)) as connection:
                connection.request("POST", url.path)
                response = connection.getresponse()
                assert response.status == 503
                body = response.read().decode()
    return f"unexpected status 503 Service Unavailable: {body}, url: {url.geturl()}"

log(argv=sys.argv[1:], home=os.environ["CODEX_HOME"], gateway="RA_GATEWAY_API_KEY" in os.environ)
proxy = "unexpected status 503 Service Unavailable: upstream request timed out"
quota = "You’ve hit your usage limit. Try again at 9:05 PM."
gateway_errors = {
    "gateway_quota": ("unexpected status 429 Too Many Requests: hidden", {"httpConnectionFailed": {"httpStatusCode": 429}}),
    "gateway_proxy": (proxy + " hidden", {"httpConnectionFailed": {"httpStatusCode": 503}}),
    # Codex 0.173.0 replaces HTTP 500 with a fixed message and a unit variant.
    "gateway_500": ("We’re currently experiencing high demand, which may cause temporary errors.", "internalServerError"),
    "gateway_backend": ("unexpected status 502 Bad Gateway: hidden", {"httpConnectionFailed": {"httpStatusCode": 502}}),
    "gateway_stream": ("stream disconnected before completion: hidden", {"responseStreamDisconnected": {"httpStatusCode": None}}),
}
cwd = str(home / "workdir")
additions = [str(home / p) for p in ("agent-memory", "files", "traces/turns", "traces/warehouse")]
configured = [str(home / "configured")] if scenario in ("permissions", "automatic", "lost_root") else []
workspace = [cwd, *additions, *configured]
reviewer = "auto_review" if scenario == "automatic" else "user"
# An explicitly untrusted project. Headless exec drops its never override for AutoReview.
approval = "untrusted" if reviewer == "auto_review" else "never"
assert os.getcwd() == cwd
def tool_outcome(roots, policy, who):
    # A permitted command needs both the configured folder and the wrapper's files directory.
    if set(roots) != set(workspace) or (policy, who) != (approval, reviewer):
        return "denied"
    return "reviewed" if policy == "untrusted" else "allowed"

if sys.argv[1] == "exec":
    argv = sys.argv[1:]
    details = {}
    if scenario in ("permissions", "automatic"):
        assert argv[argv.index("--sandbox")+1] == "workspace-write"
        assert argv[argv.index("-C")+1] == cwd
        assert "sandbox_workspace_write.network_access=true" in argv
        assert not any(a.startswith(("approval_policy=", "approvals_reviewer=", "sandbox_workspace_write.writable_roots="))
                       for a in argv)
        extra = [argv[i+1] for i, opt in enumerate(argv) if opt == "--add-dir"]
        details = dict(tool=tool_outcome([cwd, *extra, *configured], approval, reviewer))
    log(prompt=sys.stdin.read(), **details)
    send(type="thread.started", thread_id=thread)
    send(type="turn.started")
    failure = scenario.removeprefix("unsupported_")
    messages = {"proxy": proxy, "quoted": proxy + " (model_not_found)", "quota": quota,
                "early_500": gateway_errors["gateway_500"][0] + " (hidden details: 503)",
                "http_quota": gateway_errors["gateway_quota"][0],
                "model": "The model 'model' does not exist.", "admission": os.environ.get("ADMISSION"),
                "late_quota": "You’ve hit your usage limit. Try again at Jan 2nd, 2027 9:05 PM."}
    messages.update({name: message for name, (message, _) in gateway_errors.items()})
    if failure in messages:
        if failure in gateway_errors or failure == "late_quota":
            send(type="item.started", item=dict(type="command_execution", id="tool", command="pwd"))
            send(type="item.completed", item=dict(type="command_execution", id="tool", command="pwd",
                                                  status="completed", exit_code=0))
        message = gateway_503() if os.environ.get("PROBE_GATEWAY") else messages[failure]
        send(type="error", message=message)
        send(type="turn.failed", error=dict(message=message))
        sys.exit(1)
    if details:
        send(type="item.completed", item=dict(id="cmd", type="command_execution", command="pwd",
             status="completed" if details["tool"] != "denied" else "declined", exit_code=0))
    send(type="item.completed", item=dict(id="item_0", type="agent_message", text="Ordinary answer."))
    if scenario == "unsupported_stop":
        (home / "running").touch()
        signal.pause()
    send(type="turn.completed")
    sys.exit()
assert sys.argv[-3:] == ["app-server", "--listen", "stdio://"]
print("debug hidden", file=sys.stderr)
init = receive()
if scenario.startswith("unsupported"):
    sys.exit(2)
assert init["params"]["capabilities"]["experimentalApi"]
send(id=init["id"], result=dict(userAgent="codex/0.173.0", codexHome=os.environ["CODEX_HOME"],
                                  platformFamily="unix", platformOs="linux"))
assert receive()["method"] == "initialized"
request = receive()
assert request["method"] == "config/read" and request["params"] == dict(cwd=cwd, includeLayers=False)
config = dict(model_provider=os.environ.get("CONFIG_PROVIDER"), model=os.environ.get("CONFIG_MODEL"),
              approvals_reviewer=reviewer if configured else None,
              approval_policy="on-request" if scenario == "permissions" else None,
              projects={cwd: dict(trust_level="untrusted")},
              sandbox_workspace_write=dict(network_access=True, writable_roots=configured,
                                           exclude_slash_tmp=bool(configured), exclude_tmpdir_env_var=False))
if scenario == "missing_reviewer":
    del config["approvals_reviewer"]
if scenario == "named":
    config["default_permissions"] = "custom"
send(id=request["id"], result=dict(config=config, origins={}))
request = receive()
params = request["params"]
if scenario == "rules":
    send(method="configWarning", params=dict(summary="Error parsing rules; custom rules not applied.", details="hidden"))
readonly = os.environ.get("RA_CODEX_SANDBOX") == "read-only"
roots = [cwd] if readonly else workspace.copy()
if scenario == "extra_root":
    roots.append(str(home / "unexpected"))
policy = dict(type="readOnly", networkAccess=False) if readonly else dict(
    type="workspaceWrite", networkAccess=True, writableRoots=roots[1:], excludeSlashTmp=bool(configured),
    excludeTmpdirEnvVar=False)
if scenario == "lost_root":
    policy["writableRoots"].remove(configured[0])
if scenario == "different_runtime":
    roots.remove(additions[0])
if scenario == "changed_reviewer":
    reviewer = "auto_review"
if scenario == "changed_policy":
    approval = "on-request"
restore = request["method"] == "thread/resume" and not (params.get("model") or params.get("modelProvider"))
previous = "019b32f4-3333-7444-8555-000000000003"
history = request["method"] == "thread/resume" and not params.get("excludeTurns")
turns = [dict(id=previous, status="completed", error=None, items=[
    dict(type="agentMessage", id="old", text="hidden history", phase="final_answer")])] if history else []
send(id=request["id"], result=dict(thread=dict(id=thread, turns=turns), cwd=os.getcwd(), sandbox=policy,
                                   model=params.get("model", "previous" if restore else "default"),
                                   reasoningEffort="high" if restore else None,
                                   modelProvider=params.get("modelProvider","openai"),
                                   runtimeWorkspaceRoots=roots, approvalPolicy=approval, approvalsReviewer=reviewer))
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
assert "approvalPolicy" not in req["params"] and "approvalsReviewer" not in req["params"]
assert "sandboxPolicy" not in req["params"] and "runtimeWorkspaceRoots" not in req["params"]
assert params["sandbox"] == ("read-only" if readonly else "workspace-write")
assert params["approvalPolicy"] == approval and "approvalsReviewer" not in params
assert not any(s.startswith("sandbox_workspace_write.writable_roots=") for s in sys.argv)
if not readonly:
    assert "sandbox_workspace_write.network_access=true" in sys.argv
    if request["method"] == "thread/start":
        assert params["runtimeWorkspaceRoots"] == workspace
    else:
        assert "runtimeWorkspaceRoots" not in params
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
if scenario == "early_500":
    fail(*gateway_errors["gateway_500"])
if scenario == "disconnected":
    fail("You’ve hit your usage limit.", dict(responseStreamDisconnected=dict(httpStatusCode=429)))
if scenario in ("proxy", "admission"):
    fail(gateway_503() if os.environ.get("PROBE_GATEWAY") else os.environ.get("ADMISSION", proxy),
         dict(httpConnectionFailed=dict(httpStatusCode=503)))
item("started", type="reasoning", id="r", summary=[], content=[])
notify("item/reasoning/textDelta", itemId="r", delta="hidden", contentIndex=0)
item("completed", type="reasoning", id="r", summary=["hidden"], content=["hidden"])
item("completed", type="agentMessage", id="note", text="Checking now.", phase="commentary")
command = dict(type="commandExecution", id="call_1", command="echo hidden", cwd=os.getcwd(), commandActions=[])
if scenario == "permissions":
    outcome = tool_outcome([cwd, *policy["writableRoots"]], params["approvalPolicy"], reviewer)
    log(tool=outcome)
    if outcome == "denied":
        fail("permission denied", "other")
item("started", **command, status="inProgress")
notify("item/commandExecution/outputDelta", itemId="call_1", delta="hidden")
item("completed", **command, status="completed", exitCode=0, aggregatedOutput="hidden")
if scenario in gateway_errors:
    fail(*gateway_errors[scenario])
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
show = dict(mode="show", version=1, trustedContacts="skip")
hide = dict(mode="hide", version=1, replacement=dict(kind="wellbeingPromptHelpline"))
block = dict(mode="block", version=1, reason=dict(kind="protection", protectionType="test"))
def decide(key, **decision):
    notify("turn/moderationMetadata", metadata=dict(final_answer_moderation=dict(item_id=key, **decision)))

if scenario.startswith("queued_"):
    pending = answer | dict(id="pending")
    item("started", **pending, text="")
    notify("item/agentMessage/delta", itemId="pending", delta="Queued text.")
    if scenario == "queued_item":
        item("completed", **pending, text="Queued text.", moderation=dict(moderated=False, display=hide))
    else:
        if scenario == "queued_completed":
            item("completed", **pending, text="Queued text.")
        decide("pending", moderated=False, display=block)
    notify("item/agentMessage/delta", itemId="pending", delta="hidden")
    item("completed", **pending, text="Queued text.")
    while not (home / "next").exists():
        select.select([], [], [], .01)
if scenario == "moderation":
    for index, decision in enumerate([
        dict(moderated=True, display=show), dict(moderated=False, display=hide), dict(moderated=False, display=block),
        dict(moderated=False, display=dict(show, annotation=dict(kind="wellbeingHelpline", subject="answer"))),
        dict(moderated=False, display=dict(show, trustedContacts="check")),
        dict(moderated=False, display=dict(show, version=2)), dict(moderated=False, display=dict(show, mode="unknown")),
    ]):
        key = f"target{index}"
        item("started", **(answer | dict(id=key)), text="")
        decide(key, **decision)
        notify("item/agentMessage/delta", itemId=key, delta="This is hidden.")
        # Even a completion that omits the marker must stay private.
        item("completed", **(answer | dict(id=key)), text="This is hidden.")
item("started", **answer, text="")
if scenario == "moderation":
    for other in (dict(threadId="child"), dict(turnId="old")):
        notify("turn/moderationMetadata", metadata=dict(final_answer_moderation=dict(item_id="msg_7", moderated=True)),
               **other)
    decide("msg_7", moderated=False, display=show)
    answer["moderation"] = dict(moderated=False, display=dict(show, annotation=None))
for other in ({"threadId":"child"}, {"turnId":"old"}, {"itemId":"call_1"}):
    notify("item/agentMessage/delta", **(dict(itemId="msg_7", delta="hidden") | other))
signal.signal(signal.SIGTERM, signal.SIG_IGN)
notify("item/agentMessage/delta", itemId="msg_7", delta="The answer ")
if scenario.startswith("queued_"):
    decide("pending", moderated=True)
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
        for path in ("agent-memory", "files", "traces/turns", "traces/warehouse", "configured"):
            (self.tmp / path).mkdir(parents=True)
        self.image = self.tmp / "files" / "photo 1.png"
        self.image.touch()
        self.client_api = Client()
        self.channel = support.notice_sender(self.client_api)
        self.enterContext(patch.object(telegram_preview.Private, "interval", 0.01))
        self.store = Store(None, None, {"timezone": "UTC"})
        self.updates = []
        publish = telegram_preview.Preview.publish

        def record(preview, kind, text, message=None):
            with preview.condition:
                publish(preview, kind, text, message)
                self.updates.append((kind, text))

        self.enterContext(patch.object(telegram_preview.Preview, "publish", record))

    def calls(self):
        return [json.loads(line) for line in (self.tmp / "calls").read_text().splitlines()]

    def traces(self):
        return [json.loads(line) for f in (self.tmp / "traces").glob("*/*.jsonl") for line in f.read_text().splitlines()]

    def start(self, provider, session, env, **options):
        account = self.tmp / ("account-" + provider)
        # Keep the compaction helper offline even on a configured host.
        env = dict(HOME=str(self.tmp), PATH=f"{self.bin}:{os.environ['PATH']}", RA_WORKDIR=str(self.work), AWS_REGION="",
                   RA_ACCOUNT_DIR=str(account), CODEX_HOME=str(account), RA_GATEWAY_CLIENT_FILE=str(self.tmp / "client.json"),
                   RA_GPU_TOOL=str(self.gpu), RA_LAUNCH_SETTINGS='{"tool_trace":"on"}',
                   RA_TRACES=str(self.tmp / "traces")) | env
        script = (f". '{support.ROOT}/host/lib/common.sh'; . '{support.ROOT}/host/providers/{provider}/provider.sh'; "
                  f'{support.STDLIB_PYTHON}provider_chat "$1"')
        return subprocess.Popen(["bash", "-euo", "pipefail", "-c", script, "fixture", session or ""],
                                env={k: v for k, v in env.items() if v is not None}, text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True, **options)

    @contextmanager
    def run_chat(self, provider="codex", session="", scenario="normal", enabled=True, **extra):
        model = {"codex": "model", "local": "local-qwen", "deepseek": "deepseek-flash"}[provider]
        env = dict(RA_TRACE_ID=TRACE, RA_ATTEMPT_ID="t_0123456789abcdff", RA_MODEL=model,
                   RA_REASONING_EFFORT="high", RA_INSTRUCTIONS="hidden instructions",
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

    def wait_for_draft(self, proc, text="The answer is growing."):
        deadline = time.monotonic() + 6
        while not any(p.get("text") == text for p in self.client_api.delivered):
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

    def check_route(self, provider, scenario="normal"):
        # Only these end-to-end cases need the extra compaction lookup and window recording.
        with self.run_chat(provider, scenario=scenario, RA_CONV_ID="c0ffee01") as (turn, proc):
            self.wait_for_draft(proc)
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
            self.assertIn("first_progress_ms", turn.preview.stats)
            final, process = turn_core.answer_of(reply)
            turn.preview.finalize(owner_notice.Origin(42), final, process=process)
        sent, = [p["text"] for m, p, _ in self.client_api.calls if m == "sendMessage"]
        for part in ("Earlier messages", "Checking now.", "The answer is growing. <b>Done.</b>"):
            self.assertEqual(sent.count(part), 1)
        invocation, init, ready, config, start, dispatch, refusal = self.calls()
        self.assertEqual([r["method"] for r in (init, ready, config, start, dispatch)],
                         ["initialize", "initialized", "config/read", "thread/start", "turn/start"])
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
        self.assertIn(str(self.tmp / "files"), start["params"]["runtimeWorkspaceRoots"])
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
        self.assertEqual(self.updates, [("answer", "Checking now."), ("answer", "The answer "),
                                        ("answer", "is growing.")])
        self.assertNotIn("hidden", str((traces, self.client_api.calls)))
        self.assertNotIn("The answer", str(traces))

    def test_codex(self):
        self.check_route("codex")

    def test_local(self):
        self.check_route("local")

    def test_deepseek(self):
        self.check_route("deepseek")

    def test_targeted_moderation_retires_only_the_matching_answer(self):
        self.check_route("codex", "moderation")

    def test_restriction_before_flush_clears_only_the_pending_answer(self):
        self.enterContext(patch.object(telegram_preview, "WORKING_DELAY_S", 0.01))
        start = telegram_preview.Preview.start
        for scenario in ("queued_notice", "queued_item", "queued_completed"):
            self.updates.clear()
            self.client_api.delivered.clear()
            with self.subTest(scenario=scenario), patch.object(telegram_preview.Preview, "start"), \
                    self.run_chat(scenario=scenario) as (turn, proc):
                preview = turn.preview
                with preview.condition:
                    self.assertTrue(preview.condition.wait_for(
                        lambda p=preview: ("answer", "Queued text.") in self.updates and not p.text, timeout=5))
                    self.assertEqual(preview.answer, "")
                start(preview, retried=True)
                self.wait_for_draft(proc, telegram_preview.WORKING)
                draft = self.client_api.delivered[0]
                self.assertEqual(draft["text"], telegram_preview.WORKING)
                self.assertTrue(draft["can_stop"])
                (self.tmp / "next").touch()
                self.wait_for_draft(proc)
                reply = self.finish(proc)
                self.assertEqual(reply["texts"], ["Checking now.", "The answer is growing. **Done.**"])
                self.assertNotIn("Queued text.", str(self.client_api.calls))
                (self.tmp / "next").unlink()
                (self.tmp / "release").unlink()

    def test_gap_blocks_new_text_but_still_clears_the_pending_snapshot(self):
        messages = provider_progress.Messages(str(support.ROOT / "host/providers/codex/progress.py"))
        messages.accept('{"type":"item.preview","id":"one","text":"","done":false}')
        delta = '{"type":"item.delta","id":"one","delta":"Part."}'
        self.assertEqual(messages.accept(delta), "partial 1 Part.")
        messages.missing()
        self.assertIsNone(messages.accept(delta))
        self.assertEqual(messages.accept('{"type":"item.restricted","id":"one"}'), "clear 1")

    def test_exec_and_stream_permissions(self):
        for session in ("", SESSION):
            for scenario, outcome in (("permissions", "allowed"), ("automatic", "reviewed")):
                for enabled in (False, True):
                    with self.subTest(session=session, scenario=scenario, enabled=enabled):
                        self.updates.clear()
                        (self.tmp / "calls").unlink(missing_ok=True)
                        with self.run_chat(session=session, scenario=scenario, enabled=enabled) as (_, proc):
                            reply = self.finish(proc)
                        calls = self.calls()
                        self.assertEqual([c["tool"] for c in calls if "tool" in c], [outcome])
                        self.assertEqual(reply["session_id"], SESSION)
                        self.assertIsNone(reply["error"])
                        streaming = enabled and scenario == "permissions"
                        self.assertEqual(sum(c.get("method") == "turn/start" for c in calls), int(streaming))
                        self.assertEqual(sum("prompt" in c for c in calls), int(not streaming))
                        if streaming:
                            method = "thread/resume" if session else "thread/start"
                            params, = [c["params"] for c in calls if c.get("method") == method]
                            self.assertEqual(params.get("threadId", ""), session)
                            self.assertEqual(reply["text"], "The answer is growing. **Done.**")
                        else:
                            self.assertEqual("resume" in calls[-2]["argv"], bool(session))
                            self.assertFalse(any(c.get("method", "").startswith("thread/") for c in calls))
                            self.assertEqual(reply["text"], "Ordinary answer.")
                            self.assertEqual(self.updates, [])

    def test_unverified_permissions_use_original_exec_before_dispatch(self):
        for session in ("", SESSION):
            for scenario in ("lost_root", "extra_root", "different_runtime", "missing_reviewer", "named",
                             "changed_reviewer", "changed_policy"):
                with self.subTest(session=session, scenario=scenario):
                    (self.tmp / "calls").unlink(missing_ok=True)
                    with self.run_chat(session=session, scenario=scenario) as (_, proc):
                        self.assertEqual(self.finish(proc)["text"], "Ordinary answer.")
                    calls = self.calls()
                    self.assertFalse(any(c.get("method") == "turn/start" for c in calls))
                    self.assertEqual([c["prompt"].strip() for c in calls if "prompt" in c], ["hidden prompt"])
                    self.assertEqual("resume" in calls[-2]["argv"], bool(session))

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
            self.wait_for_draft(proc)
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
                    self.assertEqual(self.updates, [])
                else:
                    self.assertTrue(result["error"])
                (self.tmp / "calls").unlink()
        self.assertTrue(any(e.get("reason") == "transport" for e in self.traces()))
        self.assertNotIn("hidden", str((self.traces(), self.client_api.calls)))

    def test_stop_during_exec_fallback(self):
        with self.run_chat(scenario="unsupported_stop") as (turn, proc):
            deadline = time.monotonic() + 6
            while not (self.tmp / "running").exists() or not self.client_api.delivered:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            draft = self.client_api.delivered[0]
            self.assertEqual(draft["text"], telegram_preview.WORKING)
            self.assertTrue(draft["can_stop"])
            self.assertTrue(turn.stop_control.matches(str(draft["draft_id"]), None))
            turn.abort("owner_stop")
            proc.communicate(timeout=6)
        self.assertEqual(self.updates, [])
        self.assertFalse(any(m == "sendMessage" for m, _, _ in self.client_api.calls))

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
        cases = [(mode, failure) for mode in ("on", "off", "socket", "receiver", "startup")
                 for failure in ("proxy", "quota", "late_quota")]
        cases += [("on", failure) for failure in ("diagnostic", "resume_unchanged", "resume_increased",
                                                   "resume_missing", "resume_wrong", "resume_incomplete")]
        self.check_routes("codex-main", "codex", cases)

    def test_local_gateway_notices_after_work(self):
        self.check_gateway_routes("local", "local")

    def test_deepseek_gateway_notices_after_work(self):
        self.check_gateway_routes("deepseek-flash", "deepseek")

    def check_gateway_routes(self, profile, provider):
        cases = [(mode, failure) for mode in ("on", "off")
                 for failure in ("gateway_quota", "gateway_proxy", "gateway_500", "gateway_backend",
                                 "gateway_stream", "early_500", "proxy", "http_quota", "admission")]
        cases += [(mode, failure) for mode in ("socket", "receiver", "startup") for failure in ("proxy", "admission")]
        self.check_routes(profile, provider, cases)

    def test_unattended_gateway_keeps_both_retry_budgets(self):
        with self.run_chat("local", scenario="proxy", RA_UNATTENDED_ROUTE="1", PROBE_GATEWAY="1") as (_, proc):
            self.assertTrue(self.finish(proc)["unavailable"])
        self.assertEqual([c["retries"] for c in self.calls() if "retries" in c], [[1, 1, True]])
        self.assertEqual(self.gateway_posts, ["/v1/responses"] * 4)

    def check_routes(self, profile, provider, cases):
        tb = turn_core
        chain = [profile, "codex-alt"]
        launches = []

        def start(agent, account, session, extra, root, *, legacy_gateway_resume, **options):
            launches.append((agent, account))
            # Keep the real transport and retry decisions, without looking up compaction on each attempt.
            extra.pop("RA_CONV_ID", None)
            extra["SCENARIO"] = scenario if len(launches) == 1 else "normal"
            if probe and len(launches) == 1:
                extra["PROBE_GATEWAY"] = "1"
            return self.start(agent, session, extra, **options)

        (self.tmp / "release").touch()
        settings = {"values": {"telegram_streaming": "on"}}
        self.enterContext(patch.multiple(tb, STATE_FILE=self.tmp / "chats.json", instructions=lambda _: "",
                                         default_agent=lambda: "codex", chat_agents=lambda: ["codex", "local", "deepseek"],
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
        real_start = threading.Thread.start

        def fail_receiver(thread):
            if thread._target is live_reply.receive:
                raise RuntimeError
            return real_start(thread)

        for mode, failure in cases:
            with self.subTest(mode=mode, failure=failure):
                scenario = "unsupported_" + failure if mode == "startup" else failure
                settings["values"]["telegram_streaming"] = "off" if mode == "off" else "on"
                setup = nullcontext()
                if mode == "socket":
                    setup = patch.object(live_reply.socket, "socketpair", side_effect=OSError)
                elif mode == "receiver":
                    setup = patch.object(threading.Thread, "start", fail_receiver)
                launches.clear()
                probe = provider != "codex" and failure in ("proxy", "admission")
                self.gateway_posts.clear()
                self.gateway_refusal = (b'{"detail":{"by":"ra-gateway","error":"model budget unavailable"}}'
                                        if failure == "admission" else b"upstream request timed out")
                first_call = len(self.client_api.calls)
                (self.tmp / "calls").unlink(missing_ok=True)
                resume = failure.startswith("resume_")
                state = {"42": dict(profile_id=profile, session=SESSION if resume else None)}
                with setup:
                    tb.handle(self.channel, {"42"}, state, {"chat_id": 42, "user_id": 42, "text": "Please check."})
                retry = failure in ("quota", "resume_unchanged", "http_quota", "admission")
                calls = self.calls()
                if probe:
                    self.assertEqual(self.gateway_posts, ["/v1/responses"])
                    self.assertEqual([c["retries"] for c in calls if "retries" in c], [[0, 0, False]])
                self.assertEqual(launches, [(provider, "main")] + ([("codex", "alt")] if retry else []))
                expected_exec = len(launches) if mode in ("off", "socket", "receiver") else int(mode == "startup")
                self.assertEqual(sum("prompt" in c for c in calls), expected_exec)
                self.assertEqual(sum(c.get("method") == "initialize" for c in calls),
                                 len(launches) if mode in ("on", "startup") else 0)
                self.assertEqual(sum("prompt" in c or c.get("method") == "turn/start" for c in calls), len(launches))
                if resume:
                    self.assertEqual([c["params"]["threadId"] for c in calls if c.get("method") == "thread/resume"],
                                     [SESSION])
                if provider != "codex" and not retry:
                    notices = [p["text"] for m, p, _ in self.client_api.calls[first_call:] if m == "sendMessage"]
                    expected = {"gateway_quota": "Usage limit reached", "gateway_stream": "couldn't be reached",
                                "gateway_proxy": "503", "proxy": "503"}.get(failure, "server error")
                    self.assertEqual(len(notices), 1)
                    self.assertIn(expected, notices[0])
                    self.assertNotIn("high demand", notices[0])
                    self.assertEqual(state["42"]["stalled"]["text"], "Please check.")
                    self.assertIsNone(state["42"]["stalled"]["resets"])
                elif failure == "late_quota":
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
