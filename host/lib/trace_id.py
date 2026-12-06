"""Trace ID format shared by host tracing and the browser MCP bundles."""

import re

TRACE_ID = re.compile(r"t_[0-9a-f]{8,32}")


def valid_trace_id(value):
    """Return a well-formed trace ID, or None. Format alone conveys no trust."""
    return value if isinstance(value, str) and TRACE_ID.fullmatch(value) else None
