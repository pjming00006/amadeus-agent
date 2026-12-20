"""Wake the GPU model box before a turn whose agent needs it (docs/architecture/gpu-model.md "Wake and stop").

The contract for a provider that runs on the self-hosted model (providers/local, while its alias is self-hosted):
  - its provider_features prints the word FEATURE ("local-model") next to the others (lib/chat/chat_files.py
    ignores words it doesn't show in /agent);
  - before every bridge turn of that agent (chat, scheduled task, follow-up, mail turn, job investigation: all go
    through turn_core.run_agent), ensure_ready() checks the box with `sudo -n ra-gpu status --json`. When
    it isn't healthy, the owner gets one short notice (WARMING), then the bridge runs `sudo -n ra-gpu start
    --wait --json` (up to WAIT_MINUTES) and the turn goes on. If it doesn't get healthy, the provider isn't called:
    the bridge answers as provider_chat does when its model is down ("unavailable": unavailable(why); outcome
    "error", reason "unavailable"), so the turn goes to the chat_fallback exactly like the provider's own
    fallback (chat, scheduled task, follow-up, mail turn: lib/chat/turn_core.py, unattended_turn.py);
  - provider_chat gets RA_GPU_READY=1 when the bridge saw the box healthy (or woke it, or there is no box) and
    then skips its own wake. When the bridge couldn't tell (no ra-gpu, no answer), and for callers outside the
    bridge (dev jobs, Remote Control: no notice), the provider runs `sudo -n ra-gpu start --wait` itself before
    calling the gateway (one status call when the box is already healthy).
No box (gpu_model_enabled false) or no ra-gpu yet: nothing is checked, nothing is sent, the turn just runs.

Tracing: ra-gpu writes root's action events (gpu.status, gpu.start with waited_s and result) under the turn's
trace id (RA_TRACE_ID through sudo); this side adds one "bridge.gpu_wake" action (result, waited ms) when it had
to wake the box. Metadata only.
"""

import json
import subprocess
import threading
import time
from contextvars import copy_context
from functools import partial

from chat import owner_notice
from chat import chat_files
from chat.notice_format import notice
from tracing import tracing

FEATURE = "local-model"
RA_GPU = "/usr/local/bin/ra-gpu"
WAIT_MINUTES = 8  # ra-gpu's default --timeout
STATUS_TIMEOUT = 60
WARMING = notice("🧠 Local model warming up", "About 3 minutes; the reply follows.")


def unavailable(why):
    """The "unavailable" reason when the box didn't get healthy (providers/local says the same in its own wake)."""
    return f"the GPU box didn't start: {why}"


def needs_gpu(ra_root, agent, model=None):
    """The agent's provider_features names FEATURE (for the turn's model, RA_MODEL)."""
    return FEATURE in chat_files.provider_features(ra_root, agent, known=(FEATURE,), model=model)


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


def ensure_ready(send, trace_id, run=subprocess.run, clock=time.monotonic, *, interrupted=None):
    """-> (ready, why). ready: the box is healthy, woke up, or doesn't exist (RA_GPU_READY=1: the provider skips its
    own wake). why: None, or why it didn't get healthy (for unavailable()). (False, None): couldn't tell (no
    ra-gpu, no answer); the provider's own `ra-gpu start --wait` has the last word.
    send(text): one Telegram notice to the turn's chat (None: no chat, e.g. a test)."""
    code, status = ra_gpu(["status"], trace_id, STATUS_TIMEOUT, run)
    state = status.get("state")
    if code != 0 or state is None:
        return False, None
    if state in ("absent", "healthy"):
        return True, None
    if interrupted and interrupted.is_set():
        return False, None
    if send:
        send(WARMING)
    if interrupted and interrupted.is_set():
        return False, None
    began = clock()
    code, out = ra_gpu(["start", "--wait", "--timeout", str(WAIT_MINUTES)], trace_id, WAIT_MINUTES * 60 + 60, run)
    result = out.get("result") or ("healthy" if code == 0 else "error")
    waited = int((clock() - began) * 1000)
    ok = code == 0 and result == "healthy"
    tracing.write_action("bridge", "bridge.gpu_wake", "ok" if ok else "error", None if ok else result,
                         trace_id, from_state=state, result=result, waited_ms=waited)
    if ok:
        return True, None
    if result == "quota" and isinstance(out.get("detail"), str):
        return False, out["detail"]
    return False, {"timeout": f"the model server wasn't ready after {WAIT_MINUTES} min",
            "stopped": "it stopped while the model loaded"}.get(result) or (
        "ra-gpu refused to start it (sudo ra-gpu status)" if code == 3 else "ra-gpu couldn't start it")


def before_turn(ra_root, agent, notices, chat_id, trace_id, extra, *, interrupted=None, warming=None):
    """The bridge's hook before each provider_chat call: for an agent with FEATURE, ensure_ready() (the notice
    goes to chat_id through notices) and RA_GPU_READY in extra (None: unset). -> None, or the "unavailable" reason."""
    extra["RA_GPU_READY"] = None
    if not needs_gpu(ra_root, agent, extra.get("RA_MODEL")):
        return None
    send = partial(notices.send_text, owner_notice.Origin(chat_id)) if notices is not None and chat_id else None
    if interrupted and interrupted.is_set():
        return None
    ready, why = ensure_ready(warming or send, trace_id, **({"interrupted": interrupted} if interrupted else {}))
    if why:
        return unavailable(why)
    if ready:
        extra["RA_GPU_READY"] = "1"
    return None


def wait_for_turn(turn, *args):
    """Stop waiting promptly. An already issued shared wake may still finish."""
    preview = getattr(turn, "preview", None)
    if not preview:
        return before_turn(*args)
    interrupted = turn.interrupted
    done = threading.Event()
    results = []

    def prepare():
        try:
            results.append(before_turn(*args, interrupted=interrupted, warming=preview.working))
        except Exception as error:  # noqa: BLE001 (propagate on the turn worker)
            results.append(error)
        finally:
            done.set()

    threading.Thread(target=copy_context().run, args=(prepare,), daemon=True).start()
    while not done.wait(0.05):
        if interrupted.is_set():
            return None
    result = results[0]
    if isinstance(result, Exception):
        raise result
    return result
