"""Write the Claude adapter's redacted stream summary for unverified ordered failures."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
from tracing import tracing  # noqa: E402


def main():
    line = sys.stdin.readline()
    try:
        parsed = json.loads(line) if line else {}
    except ValueError:
        parsed = {}
    reply, events = parsed.get("reply"), parsed.get("events")
    if events is not None or not parsed:
        tracing.write_action("claude", "route.claude_rejection", "error", "replay_unverified",
                             attempt_id=tracing.current_attempt_id(), events=events or [])
    if reply is not None:
        print(json.dumps(reply))


if __name__ == "__main__":
    main()
