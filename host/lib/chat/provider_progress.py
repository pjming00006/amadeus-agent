"""Copy the CLI stream intact to the final parser. A slow or missing preview drops updates only."""

import json
import os
import runpy
import sys


def relay(path):
    try:
        extract = runpy.run_path(path)["progress"]
        fd = int(os.environ["RA_PROGRESS_FD"])
    except Exception:  # noqa: BLE001 (optional adapter)
        extract = None
    partial = False
    while line := sys.stdin.buffer.readline(256 * 1024):
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
        # Forward a large tool result in bounded pieces. Never parse a fragment as a new event.
        fragment, partial = partial, not line.endswith(b"\n")
        if not extract or fragment or partial:
            continue
        try:
            for text in extract(json.loads(line)):
                # Never cut a credential or control sequence before the receiver screens it.
                if isinstance(text, str) and len(text) <= 4096 and text.strip():
                    os.write(fd, b"progress " + text.encode())
        except Exception:  # noqa: BLE001 (including malformed events and nonblocking writes)
            continue


if __name__ == "__main__":
    relay(sys.argv[1])
