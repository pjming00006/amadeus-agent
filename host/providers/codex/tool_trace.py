#!/usr/bin/env python3
"""Codex tool trace: `codex exec --json` stdout passes through unchanged; one tool event per finished
tool item goes to <traces>/tools/YYYY-MM-DD.jsonl (lib/tracing/tracing.py, docs/ARCHITECTURE.md "Tracing").

  codex exec --json ... | python3 -I tool_trace.py [RESUMED_SESSION_ID [PROVIDER]]

PROVIDER: the provider name on the events (default codex; the local provider runs Codex too).

Codex has no hooks, so provider_chat pipes the event stream through this. Items it records:
  {"type":"item.started","item":{"id","type":"command_execution",...}}      start time (duration_ms)
  {"type":"item.completed","item":{"id","type":"command_execution","command","aggregated_output",
                                   "exit_code","status": completed|failed|declined}}      -> kind shell
                                   (declined: Codex's approval policy refused it -> outcome "denied")
  {"type":"item.completed","item":{"type":"file_change","changes":[{"path","kind"}],"status"}} -> file
  {"type":"item.completed","item":{"type":"mcp_tool_call","server","tool","error","status"}}   -> mcp
  {"type":"item.completed","item":{"type":"web_search",...}}                                   -> web
An item that started but never completed by the end of the stream (codex killed, timeout) is written
as outcome "unfinished". Messages, reasoning, todo lists and error items are not tool calls. session_id: thread.started's
thread_id (the turn event's session_id), else the resumed id. tool_use_id: the item id (unique
within a session only; join on trace_id + session_id).

Same privacy rule as Claude's hook: program names (Codex's `bash -lc '...'` wrapper unwrapped), never
arguments or output; extensions and counts for file changes; the MCP server and tool; sizes in chars;
the names of shared agent-memory files a command or file change touched (lib/tracing/memory_files.py).

Never loses or changes the stream: every line is written out as it came, before it is looked at, and
any parsing or writing error is swallowed. If this script can't even start, provider_chat falls back
to plain `cat`. Stdlib only, runs as `python3 -I`.
"""

import json
import pathlib
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "lib"))
from tracing import memory_files  # noqa: E402
from tracing import tracing  # noqa: E402

PROVIDERS = ("codex", "local", "deepseek")  # the providers that run Codex (a fixed set: the name goes into the events)
TOOL_ITEMS = {"command_execution": "shell", "file_change": "file", "mcp_tool_call": "mcp", "web_search": "web"}


class Tracer:
    def __init__(self, resumed=None, clock=time.monotonic, provider="codex"):
        self.session_id = resumed or None
        self.provider = provider if provider in PROVIDERS else "codex"
        self.started = {}
        self.clock = clock

    def feed(self, line):
        try:
            ev = json.loads(line)
        except ValueError:
            return
        if not isinstance(ev, dict):
            return
        if ev.get("type") == "thread.started" and isinstance(ev.get("thread_id"), str):
            self.session_id = ev["thread_id"]
            return
        item = ev.get("item")
        if not isinstance(item, dict) or item.get("type") not in TOOL_ITEMS:
            return
        if ev.get("type") == "item.started" and isinstance(item.get("id"), str):
            self.started.setdefault(item["id"], (self.clock(), item))
        elif ev.get("type") == "item.completed":
            self.finish(item)

    def close(self):
        """End of the stream: items that started and never completed."""
        for _t0, item in list(self.started.values()):
            self.finish(item, unfinished=True)

    def finish(self, item, unfinished=False):
        kind = TOOL_ITEMS[item["type"]]
        start = self.started.pop(item.get("id"), None) if isinstance(item.get("id"), str) else None
        duration = int((self.clock() - start[0]) * 1000) if start is not None and not unfinished else None
        status = item.get("status")
        ok = status in (None, "completed")
        reason = "permission" if status == "declined" else None
        meta, tool_name, response = {}, item["type"], None
        if kind == "shell":
            cmd = item.get("command")
            if isinstance(cmd, list):  # older builds: argv
                cmd = " ".join(str(c) for c in cmd)
            progs = tracing.shell_programs(cmd) if isinstance(cmd, str) else []
            exit_code = item.get("exit_code")
            if isinstance(exit_code, int) and not isinstance(exit_code, bool):
                meta["exit_code"] = exit_code
                ok = ok and exit_code == 0
            meta.update(program=tracing.main_program(progs), programs=progs,
                        command_chars=len(cmd) if isinstance(cmd, str) else None)
            meta.update(memory_files.for_command(cmd))  # shared memory file names only
            response = item.get("aggregated_output")
        elif kind == "file":
            changes = [c for c in item.get("changes") or [] if isinstance(c, dict)]
            paths = [c.get("path") for c in changes]
            kinds = {}
            for c in changes:
                k = tracing.safe_name(c.get("kind")) or "other"
                kinds[k] = kinds.get(k, 0) + 1
            meta.update(files=len(changes), exts=tracing.exts_of(paths), changes=kinds)
            meta.update(memory_files.for_paths(paths))
        elif kind == "mcp":
            server = tracing.safe_name(item.get("server"), tracing.TOOL_NAME)
            tool = tracing.safe_name(item.get("tool"), tracing.TOOL_NAME)
            tool_name = f"mcp__{server}__{tool}" if server and tool else "mcp_tool_call"
            meta.update(mcp_server=server, mcp_tool=tool)
            ok = ok and not item.get("error")
            response = item.get("result") if ok else item.get("error")
        if unfinished:
            outcome, reason = "unfinished", "unfinished"
        elif status == "declined":
            outcome = "denied"
        else:
            outcome = "ok" if ok else "error"
        tracing.write_tool(self.provider, tool_name, kind, outcome, session_id=self.session_id,
                           tool_use_id=item.get("id"), duration_ms=duration, reason=reason,
                           input_chars=tracing.chars(item.get("arguments")) if kind == "mcp" else None,
                           response_chars=tracing.chars(response), meta=meta)


def run(resumed=None, stdin=None, stdout=None, provider="codex"):
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    tracer = Tracer(resumed, provider=provider)
    for raw in stdin:
        stdout.write(raw)  # first: the stream must get through whatever happens below
        try:
            tracer.feed(raw.decode("utf-8", "replace"))
        except Exception as e:  # noqa: BLE001 (a trace must never break the turn)
            print(f"tool_trace: warning: {e.__class__.__name__}: {e}", file=sys.stderr)
    stdout.flush()
    try:
        tracer.close()
    except Exception as e:  # noqa: BLE001
        print(f"tool_trace: warning: {e.__class__.__name__}: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1] if len(sys.argv) > 1 else None, provider=sys.argv[2] if len(sys.argv) > 2 else "codex"))
