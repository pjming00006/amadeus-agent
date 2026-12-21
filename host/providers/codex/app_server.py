"""One interactive Codex turn over v2 stdio. Feed the usual exec pipeline, plus live text deltas."""

import contextlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
HOST = HERE.parents[1]
sys.path[:0] = [str(HERE), str(HOST / "lib"), str(HOST / "rootlib")]
import progress  # noqa: E402
from tracing import tracing  # noqa: E402


def launch(argv):
    """Translate only codex_chat's interactive flags. Unknown options keep the original exec command."""
    binary, *args = argv
    if args[:3] != ["exec", "--json", "--skip-git-repo-check"] or args[-1] != "-":
        raise ValueError
    options = iter(args[3:-1])
    command = [binary]
    thread = {}
    turn = {"input": []}
    roots = []
    for arg in options:
        if arg == "-c":
            setting = next(options)
            command.extend(["-c", setting])
            key, _, value = setting.partition("=")
            if key == "model_provider":
                thread["modelProvider"] = json.loads(value)
            elif key == "model_reasoning_effort":
                turn["effort"] = json.loads(value)
            elif key == "developer_instructions":
                thread["developerInstructions"] = json.loads(value)
        elif arg == "-C":
            thread["cwd"] = next(options)
        elif arg == "--sandbox":
            thread["sandbox"] = next(options)
        elif arg == "--add-dir":
            roots.append(next(options))
        elif arg == "-m":
            thread["model"] = next(options)
        elif arg == "resume":
            # The pinned server skips the restored usage notification with excludeTurns.
            thread.update(threadId=next(options), excludeTurns=False)
        elif arg.startswith("--image="):
            turn["input"].append({"type": "localImage", "path": arg.partition("=")[2]})
        else:
            raise ValueError
    return [*command, "app-server", "--listen", "stdio://"], thread, turn, roots


def emit(kind, **fields):
    print(json.dumps(dict(type=kind, **fields), ensure_ascii=False), flush=True)


def identifier(value):
    if not isinstance(value, str) or not 0 < len(value) <= 256:
        raise ValueError
    return value


def thread_permissions(config, params, additions):
    """Mirror exec's ordinary headless override. Leave AutoReview and named profiles to exec."""
    if (config["approvals_reviewer"] not in (None, "user")
            or config["approval_policy"] not in (None, "never", "on-request")
            or config.get("default_permissions") is not None or config.get("permissions")):
        raise ValueError
    params["approvalPolicy"] = "never"
    mode = {"read-only": "readOnly", "workspace-write": "workspaceWrite",
            "danger-full-access": "dangerFullAccess"}[params["sandbox"]]
    if mode != "workspaceWrite":
        return {"type": mode}

    settings = config["sandbox_workspace_write"]
    configured = settings["writable_roots"]
    if not isinstance(configured, list) or settings["network_access"] is not True:
        raise ValueError
    cwd = params["cwd"]
    roots = list(dict.fromkeys([cwd, *additions, *configured]))
    if not all(isinstance(path, str) and os.path.isabs(path) for path in roots):
        raise ValueError
    # exec seeds a fresh thread with these roots. Resume lets the server
    # restore saved roots. If they differ, let exec resolve the change.
    if "threadId" not in params:
        params["runtimeWorkspaceRoots"] = roots
    return {"type": mode, "networkAccess": True, "writableRoots": set(roots) - {cwd},
            "excludeSlashTmp": settings["exclude_slash_tmp"],
            "excludeTmpdirEnvVar": settings["exclude_tmpdir_env_var"]}


def verify_permissions(result, expected, cwd):
    if (result["approvalsReviewer"] != "user" or result["approvalPolicy"] != "never"
            or result.get("activePermissionProfile") is not None):
        raise ValueError
    sandbox = result["sandbox"]
    if expected["type"] == "workspaceWrite":
        # The legacy sandbox projection omits cwd. Check both the projection
        # and the runtime roots, so neither lost nor extra grants pass.
        if set(result["runtimeWorkspaceRoots"]) != expected["writableRoots"] | {cwd}:
            raise ValueError
        sandbox = dict(sandbox, writableRoots=set(sandbox["writableRoots"]))
    elif expected["type"] == "readOnly":
        expected["networkAccess"] = False
        sandbox = {"networkAccess": False, **sandbox}
    if sandbox != expected:
        raise ValueError


TOOLS = {"commandExecution": "command_execution", "fileChange": "file_change",
         "mcpToolCall": "mcp_tool_call", "webSearch": "web_search"}


def restricted(decision):
    """Codex 0.173.0 display v1. Chat can't add annotations or check trusted contacts."""
    if decision is None:
        return False
    if not isinstance(decision, dict) or decision.get("moderated") is not False:
        return True
    display = decision.get("display")
    return display is not None and not (
        isinstance(display, dict) and type(display.get("version")) is int
        and {"annotation": None, **display} == {
            "mode": "show", "version": 1, "annotation": None, "trustedContacts": "skip"})


def excluded(item):
    return (not progress.public(item, "agentMessage") or item.get("delivery") or item.get("questions")
            or item.get("role", "assistant") != "assistant"
            or item.get("agentId") or item.get("parentToolUseId") or item.get("isSynthetic")
            or restricted(item.get("moderation")))


def item_event(kind, item):
    """Only copy fields used by the reply selector and the existing tool tracer."""
    name, key = item["type"], item["id"]
    if name == "agentMessage":
        mapped = dict(type="agent_message", id=key, text=item["text"], phase=item.get("phase"))
    elif name in TOOLS:
        mapped = dict(type=TOOLS[name], id=key, status=item.get("status"))
        if name == "commandExecution":
            mapped.update(command=item["command"], exit_code=item.get("exitCode"),
                          aggregated_output=item.get("aggregatedOutput"))
        elif name == "fileChange":
            mapped["changes"] = [dict(path=c["path"], kind=c["kind"]["type"]) for c in item["changes"]]
        elif name == "mcpToolCall":
            mapped.update({k: item.get(k) for k in ("server", "tool", "arguments", "result", "error")})
    else:
        return
    emit(kind, item=mapped)


def failure_kind(error):
    """Classify v2 failures for notices. Only codex_parse can authorize a retry."""
    info = error.get("codexErrorInfo")
    if info == "usageLimitExceeded" or info in (
        {"httpConnectionFailed": {"httpStatusCode": 429}},
        {"responseTooManyFailedAttempts": {"httpStatusCode": 429}},
    ):
        return "quota"
    if info == "modelNotFound":
        return "model_refused"
    if info == "serverOverloaded":
        return "capacity"
    if info == "internalServerError":
        return "server"
    if info == {"httpConnectionFailed": {"httpStatusCode": 503}}:
        # codex_parse still requires the exact gateway admission response.
        return "gateway"
    if isinstance(info, dict):
        if "responseStreamDisconnected" in info or "responseStreamConnectionFailed" in info:
            return "connection"
        for name in ("httpConnectionFailed", "responseTooManyFailedAttempts"):
            if isinstance(info.get(name), dict):
                status = info[name].get("httpStatusCode")
                if status is None:
                    return "connection"
                if isinstance(status, int) and 500 <= status < 600:
                    return "server"
    return "unknown"


def usage_counts(snapshot):
    """Validate both v2 breakdowns. Only cacheWriteInputTokens has a schema default."""
    keys = {"totalTokens", "inputTokens", "cachedInputTokens", "cacheWriteInputTokens",
            "outputTokens", "reasoningOutputTokens"}
    if not isinstance(snapshot, dict):
        return None
    counts = {}
    for name in ("total", "last"):
        row = snapshot.get(name)
        if not isinstance(row, dict):
            return None
        row = {"cacheWriteInputTokens": 0, **row}
        if row.keys() != keys or any(type(n) is not int or n < 0 for n in row.values()):
            return None
        counts[name] = row
    return counts


class Client:
    def __init__(self):
        self.process = None
        self.thread = self.turn = None
        self.dispatched = self.active = False
        self.pending = []
        self.previous_turns = set()
        self.usage = None
        self.closed_items = {}
        self.failure = None

    def send(self, **message):
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()

    def read(self):
        while True:
            event = json.loads(self.process.stdout.readline())
            if event.get("method") == "configWarning" and event["params"]["summary"].startswith(
                    ("Error parsing rules", "Invalid configuration")):
                # exec fails closed on broken rules. App Server can continue with defaults.
                raise ValueError
            if "id" not in event or "method" not in event:
                return event
            # Same noninteractive policy as exec. Configured tools run normally.
            # A server request is never a notification or authorization to grant more access.
            self.active = True
            if event["method"] == "mcpServer/elicitation/request":
                self.send(id=event["id"], result={"action": "cancel"})
            else:
                self.send(id=event["id"], error={"code": -32601, "message": "Unsupported request"})

    def request(self, number, method, params):
        self.send(id=number, method=method, params=params)
        while True:
            event = self.read()
            if "id" in event:
                if event["id"] != number or "error" in event:
                    raise ValueError
                return event["result"]
            # A fast turn can start emitting before its response identifies it.
            if self.dispatched:
                self.pending.append(event)

    def start(self, command, params, roots):
        env = dict(os.environ, CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED="1")
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, env=env)
        signal.alarm(8)
        # The pinned server exposes runtimeWorkspaceRoots and the configured
        # reviewer to experimental clients, including exec itself.
        init = self.request(1, "initialize", {"clientInfo": {"name": "remote_agent", "version": "1"},
                                              "capabilities": {"experimentalApi": True}})
        if not os.path.samefile(init["codexHome"], os.environ["RA_ACCOUNT_DIR"]):
            raise ValueError
        self.send(method="initialized")
        signal.alarm(30)
        resume = params.get("threadId")
        # On 0.173.0 explicitly setting cwd on thread/start can persist project
        # trust. Inherit codex_chat's chdir, as exec does. Resume needs -C.
        cwd = params["cwd"]
        config = self.request("config", "config/read", {"cwd": cwd, "includeLayers": False})["config"]
        expected = thread_permissions(config, params, roots)
        if not resume:
            del params["cwd"]
        elif "modelProvider" not in params:
            # Like exec, override persisted provider/model/effort on resume even
            # when the CLI chooses the model. Read the same layered project config.
            provider = config.get("model_provider")
            params["modelProvider"] = "openai" if provider is None else identifier(provider)
            if "model" not in params and config.get("model") is not None:
                params["model"] = identifier(config["model"])
        result = self.request(2, "thread/resume" if resume else "thread/start", params)
        signal.alarm(0)
        self.thread = identifier(result["thread"]["id"])
        if resume:
            # Retain only IDs. Resumed items must never enter the current turn's output.
            self.previous_turns = {identifier(t["id"]) for t in result["thread"]["turns"]}
        verify_permissions(result, expected, cwd)
        if ((resume and self.thread != resume) or not os.path.samefile(result["cwd"], cwd)
                or any(result[k] != params[k] for k in ("model", "modelProvider") if k in params)):
            raise ValueError

    def restored_usage(self):
        # v0.173.0 sends the restored snapshot after the resume response and
        # before the next turn lifecycle. It is queued while awaiting turn/start.
        if not self.previous_turns or self.turn in self.previous_turns:
            return None
        baseline = None
        for event in self.pending:
            data = event.get("params") or {}
            if data.get("threadId") != self.thread:
                continue
            if event["method"] == "turn/started" or data.get("turnId") == self.turn:
                break
            if event["method"] == "thread/tokenUsage/updated":
                if baseline is not None or data.get("turnId") not in self.previous_turns:
                    return None
                baseline = usage_counts(data.get("tokenUsage"))
                if baseline is None:
                    return None
        return baseline

    def run(self, params):
        # No transport fallback beyond this point, even when the write or acknowledgement fails.
        self.dispatched = True
        params["threadId"] = self.thread
        params["input"].append({"type": "text", "text": sys.stdin.read(), "text_elements": []})
        emit("thread.started", thread_id=self.thread)
        result = self.request(3, "turn/start", params)
        self.turn = identifier(result["turn"]["id"])
        baseline = self.restored_usage()
        emit("turn.started")
        events = iter(self.pending)
        while True:
            event = next(events, None) or self.read()
            method, data = event["method"], event.get("params") or {}
            if data.get("threadId") != self.thread:
                continue
            if method == "turn/completed" and data["turn"]["id"] == self.turn:
                self.turn = None
                return self.finish(data["turn"])
            if data.get("turnId") != self.turn:
                continue
            if method in ("item/started", "item/completed"):
                self.item(data["item"], method == "item/completed")
            elif method == "turn/moderationMetadata":
                # v2 forwards the raw metadata before core annotates the completed
                # item. Retire its ID immediately, including for turn/completed.
                metadata = data.get("metadata")
                decision = metadata.get("final_answer_moderation") if isinstance(metadata, dict) else None
                if isinstance(decision, dict) and isinstance(decision.get("item_id"), str):
                    self.active = True
                    if restricted(decision):
                        self.restrict(decision["item_id"])
            elif method == "item/agentMessage/delta":
                self.active = True
                if data["itemId"] in self.closed_items:
                    continue
                # The pinned notification has exactly four fields. If its shape
                # changes, retire this item rather than releasing a disjoint suffix.
                delta = data.get("delta") if set(data) == {"threadId", "turnId", "itemId", "delta"} else None
                emit("item.delta", id=data["itemId"], delta=delta)
            elif method == "thread/tokenUsage/updated":
                # Rate-limit updates also repeat the previous turn's usage.
                counts = usage_counts(data.get("tokenUsage"))
                if baseline is None or counts != baseline:
                    self.active = True
                if counts is None:
                    continue
                total = counts["total"]
                self.usage = dict(input_tokens=total["inputTokens"], output_tokens=total["outputTokens"],
                                  cached_input_tokens=total["cachedInputTokens"])
            elif method == "error":
                error = data["error"]
                if data["willRetry"] is not False or self.failure not in (None, error):
                    self.active = True
                self.failure = error
            elif method.startswith(("item/", "hook/")):
                self.active = True

    def restrict(self, key):
        self.closed_items[key] = None
        emit("item.restricted", id=key)

    def item(self, item, done):
        if item["type"] == "userMessage":
            return
        self.active = True
        key = identifier(item["id"])
        assistant = item["type"] == "agentMessage"
        if assistant and excluded(item):
            self.restrict(key)
            return
        if key in self.closed_items:
            return
        if done:
            self.closed_items[key] = item if assistant else None
        if assistant:
            emit("item.preview", id=key, text=item["text"], done=done)
        else:
            item_event("item.completed" if done else "item.started", item)

    def finish(self, turn):
        for item in turn["items"]:
            self.item(item, True)
        # A later restriction can still remove a completion from the ordered reply.
        for item in self.closed_items.values():
            if item:
                item_event("item.completed", item)
        if turn["status"] == "completed":
            emit("turn.completed", usage=self.usage)
            return 0
        error = turn.get("error") or {}
        message = error.get("message")
        kind = failure_kind(error) if turn["status"] == "failed" and isinstance(message, str) else "unknown"
        before_activity = not self.active and self.failure in (None, error)
        # Reporting a limit and authorizing another run are independent decisions.
        if kind in ("unknown", "connection", "server") or not message:
            message = "The model stopped before finishing."
        emit("turn.failed", error={"message": message}, app_server=kind, before_activity=before_activity)
        return 1

    def close(self):
        if not self.process:
            return
        if self.turn:
            with contextlib.suppress(OSError):
                self.send(id=4, method="turn/interrupt", params={"threadId": self.thread, "turnId": self.turn})
        with contextlib.suppress(OSError):
            self.process.stdin.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()


class Cancelled(Exception):
    pass


def interrupt(signum, frame):
    if signum == signal.SIGALRM:
        raise TimeoutError
    raise Cancelled


def main(argv):
    started = time.monotonic()
    client = Client()
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGALRM, interrupt)
    reason, rc = None, 1
    try:
        command, thread, turn, roots = launch(argv)
        client.start(command, thread, roots)
        rc = client.run(turn)
        if rc:
            reason = "turn_failed"
    except Cancelled:
        reason = "cancelled"
    except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration, RecursionError):
        reason = "transport" if client.dispatched else "startup"
    finally:
        signal.alarm(0)
        client.close()
        tracing.write_action("bridge", "bridge.app_server", "error" if reason else "ok", reason,
                             duration_ms=int((time.monotonic() - started) * 1000))
    if reason == "startup":
        os.execvp(argv[0], argv)  # original stdin, flags and account, no turn sent
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
