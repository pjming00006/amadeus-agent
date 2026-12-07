#!/usr/bin/env python3
"""ra-gateway-egress.service: the model gateway's only way to the internet (docs/architecture/model-gateway.md).

LiteLLM is third-party code that sees every prompt and holds the backends' keys, so its unit has no network
but loopback and the self-hosted backends' private addresses (IPAddressDeny=any). Hosted APIs go through this
proxy (HTTPS_PROXY): lib/sandbox_net.py's Proxy with allow_hosts = the hosts of the usable aliases' backends
(/etc/ra-gateway/egress.json, written by model_gateway.py on install and key upload), public addresses
and ports 80/443 only.
A stolen key can't be sent anywhere else. Each refused connection is one trace event in traces/models/
("type": "egress", host name and fixed reason code only); allowed ones are only counted in the journal.

Runs as ra-gateway-egress (in the ra-gateway group: reads egress.json, writes the trace dir). Stdlib only.
"""

import json
import pathlib
import signal
import socket
import sys
import threading

sys.dont_write_bytecode = True
LIB = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LIB))
import sandbox_net  # noqa: E402
from tracing import tracing  # noqa: E402

CONFIG = pathlib.Path("/etc/ra-gateway/egress.json")


def load(path=CONFIG):
    cfg = json.loads(pathlib.Path(path).read_text())
    hosts = [h for h in cfg.get("hosts", []) if isinstance(h, str) and sandbox_net.ALLOW_PATTERN.fullmatch(h)]
    return int(cfg["port"]), hosts


def refusal_event(host, reason):
    return {"v": tracing.V, "ts": tracing.stamp(), "trace_id": None, "type": "egress", "writer": "gateway-egress",
            "outcome": "refused", "host": host if isinstance(host, str) else None,
            "reason": reason if reason in sandbox_net.DECISION_REASONS else "refused"}


def main():
    port, hosts = load()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", port))
    listener.listen(64)

    def decided(ok, host, reason):
        if not ok:
            tracing.append("models", refusal_event(host, reason))

    proxy = sandbox_net.Proxy(listener=listener, log=lambda line: print(line, flush=True), allow_hosts=hosts,
                              on_decision=decided, idle_timeout=900).start()
    print(f"egress proxy on 127.0.0.1:{port} for {', '.join(hosts) or 'no hosts'}", flush=True)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    stop.wait()
    proxy.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
