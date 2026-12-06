"""Request-local trace metadata for the two shared browser MCP services."""

import contextvars
import re

TRACE_HEADER = "x-ra-trace-id"
# The MCP units don't load root libraries. Root rechecks against ra_common.activity_event.valid_trace_id.
TRACE_ID = re.compile(r"t_[0-9a-f]{8,32}")
_trace_id = contextvars.ContextVar("browser_trace_id", default=None)


def current_trace_id():
    return _trace_id.get()


async def call(ctx, browser, method, *args):
    """Use the current HTTP request's ID. MCP session identity stays independent of tracing."""
    request = ctx.request_context.request
    headers = request.headers if request is not None else {}
    sid = headers.get("mcp-session-id") or f"session-{id(ctx.session)}"
    value = headers.get(TRACE_HEADER, "")
    token = _trace_id.set(value if TRACE_ID.fullmatch(value) else None)
    try:
        return await browser.call(sid, method, *args)
    finally:
        _trace_id.reset(token)
