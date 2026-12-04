"""Runs the stays (Google Hotels) MCP server on stdio, with our stand-in for `ratelimit`.

stays imports `from ratelimit import limits, sleep_and_retry` (stays/search/client.py), but `ratelimit` is
sdist-only on PyPI and the host installs wheels only (docs/MCP.md, Google Hotels). So server.json omits it
and this file puts a small stdlib module with the same two names (and the same fixed-window behavior as
ratelimit 2.2.1) into sys.modules before stays is imported. Then it starts stays' own stdio server
(stays.mcp.server.run, what `stays mcp` calls) without the typer CLI.
"""

import functools
import sys
import threading
import time
import types


class RateLimitException(Exception):
    def __init__(self, message, period_remaining):
        super().__init__(message)
        self.period_remaining = period_remaining


class RateLimitDecorator:
    """At most `calls` calls per fixed window of `period` seconds, shared by every caller (a lock)."""

    def __init__(self, calls=15, period=900, clock=time.monotonic, raise_on_limit=True):
        self.clamped_calls = max(1, min(sys.maxsize, int(calls)))
        self.period = period
        self.clock = clock
        self.raise_on_limit = raise_on_limit
        self.last_reset = clock()
        self.num_calls = 0
        self.lock = threading.RLock()

    def __call__(self, func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            with self.lock:
                remaining = self.period - (self.clock() - self.last_reset)
                if remaining <= 0:
                    self.num_calls = 0
                    self.last_reset = self.clock()
                self.num_calls += 1
                if self.num_calls > self.clamped_calls:
                    if self.raise_on_limit:
                        raise RateLimitException("too many calls", remaining)
                    return None
            return func(*args, **kwargs)
        return wrapper


def sleep_and_retry(func):
    """Sleeps out the window and calls again while the limiter refuses."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        while True:
            try:
                return func(*args, **kwargs)
            except RateLimitException as e:
                time.sleep(e.period_remaining)
    return wrapper


def ratelimit_module():
    m = types.ModuleType("ratelimit", "remote-agent's stand-in for ratelimit 2.2.1 (limits, sleep_and_retry).")
    m.RateLimitException = RateLimitException
    m.RateLimitDecorator = m.limits = RateLimitDecorator
    m.sleep_and_retry = sleep_and_retry
    return m


def main():
    sys.modules["ratelimit"] = ratelimit_module()
    from stays.mcp.server import run
    run()


if __name__ == "__main__":
    main()
