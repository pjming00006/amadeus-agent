"""Wake the GPU model box before a turn whose agent needs it (docs/architecture/gpu-model.md "Wake and stop").

The contract for a provider that runs on the self-hosted model (the later `local` provider):
  - its provider_features prints the word FEATURE ("local-model") next to the others (lib/chat/telegram_files.py
    ignores words it doesn't show in /agent);
  - before every bridge turn of that agent (chat, scheduled task, follow-up, mail turn, job investigation: all go
    through telegram_bridge.run_agent), ensure_ready() checks the box with `sudo -n ra-gpu status --json`. When
    it isn't healthy, the owner gets one short notice (WARMING), then the bridge runs `sudo -n ra-gpu start
    --wait --json` (up to WAIT_MINUTES) and the turn goes on. If it doesn't get healthy, the turn is not run: its
    reply is the plain failure line (failure_line(); outcome "error", reason "gpu_unavailable", which the provider
    PR can turn into its fallback);
  - provider_chat then gets RA_GPU_READY=1. Callers outside the bridge (dev jobs, Remote Control) have no
    notice: the provider runs `sudo -n ra-gpu start --wait` itself before calling the gateway (a no-op, one
    status call, when the box is already healthy).
No box (gpu_model_enabled false) or no ra-gpu yet: nothing is checked, nothing is sent, the turn just runs.

Tracing: ra-gpu writes root's action events (gpu.status, gpu.start with waited_s and result) under the turn's
trace id (RA_TRACE_ID through sudo); this side adds one "bridge.gpu_wake" action (result, waited ms) when it had
to wake the box. Metadata only.
"""

import json
import subprocess
import time

from chat import telegram_files
from chat.telegram_format import notice
from tracing import tracing

FEATURE = "local-model"
RA_GPU = "/usr/local/bin/ra-gpu"
WAIT_MINUTES = 8  # ra-gpu's default --timeout
STATUS_TIMEOUT = 60
WARMING = notice("🧠 Local model warming up", "About 3 minutes; the reply follows.")


def failure_line(why):
    return f"The local model didn't start: {why}."


def needs_gpu(ra_root, agent):
    """The agent's provider_features names FEATURE."""
    return FEATURE in telegram_files.provider_features(ra_root, agent, known=(FEATURE,))


def ra_gpu(args, trace_id, timeout, run=subprocess.run):
    """`sudo -n ra-gpu ARGS --json` -> (exit code, parsed JSON or {})."""
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "RA_TRACE_ID": trace_id or ""}
    try:
        p = run(["sudo", "-n", RA_GPU, *args, "--json"], capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return 1, {"result": "timeout"}
    except OSError:
        return 1, {}
    try:
        out = json.loads(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else {}
    except ValueError:
        out = {}
    return p.returncode, out if isinstance(out, dict) else {}


def ensure_ready(send, trace_id, run=subprocess.run, clock=time.monotonic):
    """None when the turn may run (healthy, woke up, or no box at all), else why not (for failure_line()).
    send(text): one Telegram notice to the turn's chat (None: no chat, e.g. a test)."""
    code, status = ra_gpu(["status"], trace_id, STATUS_TIMEOUT, run)
    state = status.get("state")
    if code != 0 or state in (None, "absent", "healthy"):
        return None  # no ra-gpu / no box / can't tell: the provider's own `ra-gpu start --wait` has the last word
    if send:
        send(WARMING)
    began = clock()
    code, out = ra_gpu(["start", "--wait", "--timeout", str(WAIT_MINUTES)], trace_id, WAIT_MINUTES * 60 + 60, run)
    result = out.get("result") or ("healthy" if code == 0 else "error")
    waited = int((clock() - began) * 1000)
    ok = code == 0 and result == "healthy"
    tracing.write_action("bridge", "bridge.gpu_wake", "ok" if ok else "error", None if ok else result,
                         trace_id, from_state=state, result=result, waited_ms=waited)
    if ok:
        return None
    return {"timeout": f"the model server wasn't ready after {WAIT_MINUTES} min",
            "stopped": "the GPU box stopped while the model loaded"}.get(result) or (
        "ra-gpu refused to start it (sudo ra-gpu status)" if code == 3 else "ra-gpu couldn't start it")
