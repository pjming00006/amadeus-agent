"""Request-local trace metadata and outbox publication for the browser MCP services."""

import contextvars
import json
import os
import pathlib
import tempfile

from trace_id import valid_trace_id

TRACE_HEADER = "x-ra-trace-id"
_trace_id = contextvars.ContextVar("browser_trace_id", default=None)


def current_trace_id():
    return _trace_id.get()


async def call(ctx, browser, method, *args):
    """Use the current HTTP request's ID. MCP session identity stays independent of tracing."""
    request = ctx.request_context.request
    headers = request.headers if request is not None else {}
    sid = headers.get("mcp-session-id") or f"session-{id(ctx.session)}"
    token = _trace_id.set(valid_trace_id(headers.get(TRACE_HEADER)))
    try:
        return await browser.call(sid, method, *args)
    finally:
        _trace_id.reset(token)


def publish_event(state_dir, outbox, name, event):
    """Stage in the private state directory, outside the watched outbox."""
    state_dir = pathlib.Path(state_dir)
    destination = state_dir / outbox
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=state_dir, prefix=".event-", delete=False) as f:
        staged = pathlib.Path(f.name)
        try:
            json.dump(event, f, ensure_ascii=False)
            f.close()
            os.replace(staged, destination / name)
        finally:
            staged.unlink(missing_ok=True)
