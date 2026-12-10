"""Keep-awake holds for the host's own services: the chat bridge (chat turns queued or running) and the dev-job
worker (running jobs). sync() is ra_common/awake.py's (the format, the reader and its limits live there), plus
one trace event when a hold starts or ends; refreshes aren't traced. docs/architecture/power.md "Keep-awake holds
and idle settings": a new flow that needs the host awake calls sync() (or ra_common.awake.register/release); it
never adds its own idle check to agentctl.
"""

import host_config  # same directory
from tracing import tracing

TTL = 15 * 60  # a hold lasts this long after its last refresh, so a crashed writer's hold ends by then
EVERY = 60     # how often the services refresh their holds (idle-check runs every 5 min)


def sync(source, wanted, ttl=TTL, d=None, until=None):
    """Make `source`'s holds exactly `wanted` ({key: reason}). Keys that aren't valid hold names are skipped.
    until: {key: epoch seconds} for holds with a fixed end instead of now + ttl. -> True when the holds were
    written."""
    awake = host_config.awake()
    keys = {k: v for k, v in wanted.items() if isinstance(k, str) and awake.NAME.fullmatch(k)}
    try:
        added, released = awake.sync(source, keys, ttl, until=until, d=d)
    except (OSError, ValueError) as e:
        host_config.log(f"keep-awake hold {source}: {e!r}")
        tracing.write_action("awake", "awake.sync", "error", "write_failed", tracing.new_trace_id(), source=source)
        return False
    for action, changed in (("awake.hold", added), ("awake.release", released)):
        if changed:
            tracing.write_action("awake", action, "ok", None, tracing.new_trace_id(), source=source,
                                 holds=len(changed))
    return True
