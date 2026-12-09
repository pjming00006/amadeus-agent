"""Write the Claude adapter's redacted stream summary for unverified ordered failures."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
from tracing import tracing  # noqa: E402


def finish(status):
    line = sys.stdin.readline()
    try:
        parsed = json.loads(line) if line else {}
    except ValueError:
        parsed = {}
    reply, events = parsed.get("reply"), parsed.get("events")
    # The bridge accepts replay signals only on exit 0 or 1.
    if reply is not None and status not in (0, 1):
        reply.pop("safe_retry", None)
    if not reply or (not reply.get("safe_retry") and (status or reply.get("error") is not None or reply.get("limited"))):
        tracing.write_action("claude", "route.claude_rejection", "error", "replay_unverified",
                             attempt_id=tracing.current_attempt_id(), exit_code=status, events=events or [])
    if reply is not None:
        print(json.dumps(reply))


if __name__ == "__main__":
    finish(int(sys.argv[1]))
