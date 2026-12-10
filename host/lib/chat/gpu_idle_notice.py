"""Heads-up before the GPU model box stops itself as idle (docs/architecture/gpu-model.md "Idle-stop heads-up").

The box powers itself off after IDLE_STOP_MINUTES without a model request (scripts/gpu-model/gpu_idle.py), and a
cold start takes 4-5 min. So the bridge tells the owner a few minutes before:
  - the last request: the newest model_call event of a self-hosted alias (the gateway's client file
    "self_hosted") in /srv/agent/traces/models/ (written by the gateway, readable by the agent);
  - due at last + (idle - lead) minutes, lead = max(1, idle // 5) (idle 10 -> 2 min before), until the stop;
  - once per idle period (keyed by that event's time), and only when `sudo ra-gpu status` says the box is
    healthy (a box already stopped, or stopped by `ra-gpu stop`, gets nothing);
  - to the owner's private chat (bridge.owner), as a normal notice.
idle: agent_settings.gpu_idle_stop_minutes, default IDLE_STOP_MINUTES (the box's own default; a test keeps the two
equal; set it when the box's settings.local.env changes IDLE_STOP_MINUTES); 0 turns the heads-up off.
Off when ra-gpu isn't installed, the gateway is off or nothing is self-hosted. The daily-cap stop has no heads-up.

Tracing: one "bridge.gpu_idle_notice" action per due check (ok: sent, error: the send failed, skipped: the box
wasn't healthy), with the idle and lead minutes and the box state. Metadata only.
"""

import datetime
import json
import os
import threading
import time

import host_config
from chat import owner_notice
from chat import gpu_wake
from chat.telegram_format import notice
from gateway import model_gateway
from tracing import tracing

IDLE_STOP_MINUTES = 10  # scripts/gpu-model/settings.env IDLE_STOP_MINUTES (tests/test_gpu_model.py keeps them equal)
CHECK_SECONDS = 30
COLD_START = "4-5 min"


def idle_minutes(settings):
    """agent_settings.gpu_idle_stop_minutes as whole minutes (0 = off); a bad value -> the default."""
    raw = str(settings.get("gpu_idle_stop_minutes", IDLE_STOP_MINUTES)).strip()
    return int(raw) if raw.isdigit() else IDLE_STOP_MINUTES


def lead_minutes(idle):
    return max(1, idle // 5)


def last_call(aliases, now, base=None):
    """The newest model_call time (epoch seconds) of one of `aliases` that reached the gateway's backend
    (refusals never did), from the two newest day files (today's, and yesterday's around midnight), at or before
    `now`; None when there is none."""
    d = (base or tracing.base_dir()) / "models"
    newest = None
    try:
        files = sorted(f for f in d.glob("????-??-??.jsonl") if f.is_file())[-2:]
    except OSError:
        return None
    for f in files:
        try:
            lines = f.read_text().splitlines()
        except OSError:
            continue
        for line in lines:
            ev = _event(line)
            if not ev or ev.get("type") != "model_call" or ev.get("alias") not in aliases \
                    or ev.get("outcome") == "refused":
                continue
            try:
                t = datetime.datetime.fromisoformat(ev["ts"]).timestamp()
            except (KeyError, TypeError, ValueError):
                continue
            if t <= now + 60 and (newest is None or t > newest):
                newest = t
    return newest


def _event(line):
    try:
        ev = json.loads(line)
    except ValueError:
        return None
    return ev if isinstance(ev, dict) else None


def due(last, now, idle):
    """-> minutes left until the idle stop when the heads-up is due now, else None."""
    if last is None or idle <= 0:
        return None
    stop = last + idle * 60
    if stop - lead_minutes(idle) * 60 <= now < stop:
        return max(1, round((stop - now) / 60))
    return None


def text(left, idle):
    return notice("🧠 Local model stops soon", ("Stops in", f"about {left} min (idle {idle} min)"),
                  f"A cold start after that takes {COLD_START}. A message to a local chat keeps it on.")


class Notice:
    """Per bridge: the last idle period warned about and the check throttle."""

    def __init__(self):
        self.warned = None
        self.checked = 0.0
        self.busy = threading.Lock()


def start(bridge):
    """telegram_bridge.main: on for this bridge (off for bridges that never call this, e.g. tests)."""
    bridge.gpu_idle_notice = Notice()
    return bridge.gpu_idle_notice


def of(bridge):
    return bridge.__dict__.get("gpu_idle_notice") if bridge is not None else None


def tick(bridge, now=None, mono=None, settings=None, client=None, status=None, background=True):
    """Bridge.run, after each SQS poll. Never raises. The status call and the send run on a thread (the Lambda
    call behind `ra-gpu status` mustn't hold up the poll loop)."""
    try:
        owner, st = getattr(bridge, "owner", None), of(bridge)
        if not owner or st is None or (status is None and not os.path.exists(gpu_wake.RA_GPU)):
            return
        mono = time.monotonic() if mono is None else mono
        if mono - st.checked < CHECK_SECONDS:
            return
        st.checked = mono
        idle = idle_minutes(host_config.settings() if settings is None else settings)
        c = (model_gateway.client() if client is None else client) or {}
        aliases = [a for a in c.get("self_hosted") or [] if isinstance(a, str)]
        if idle <= 0 or not aliases:
            return
        now = time.time() if now is None else now
        last = last_call(aliases, now)
        left = due(last, now, idle)
        if left is None or st.warned == last or not st.busy.acquire(blocking=False):
            return
        st.warned = last  # once per idle period, whatever the check finds
        args = (bridge, owner, left, idle, status, st)
        if background:
            threading.Thread(target=_check_and_send, args=args, daemon=True).start()
        else:
            _check_and_send(*args)
    except Exception as e:  # noqa: BLE001
        host_config.log(f"gpu idle notice: {e!r}")


def _check_and_send(bridge, owner, left, idle, status, st):
    trace_id = tracing.new_trace_id()
    try:
        state = (status or (lambda: gpu_wake.ra_gpu(["status"], trace_id, gpu_wake.STATUS_TIMEOUT)[1]))().get("state")
        meta = {"idle_min": idle, "lead_min": lead_minutes(idle), "left_min": left, "state": state}
        if state != "healthy":
            tracing.write_action("bridge", "bridge.gpu_idle_notice", "skipped", "not_healthy", trace_id, **meta)
            return
        errors = []
        owner_notice.send_text(bridge.tg, owner_notice.Private(owner), text(left, idle), errors=errors)
        ok = not errors
        tracing.write_action("bridge", "bridge.gpu_idle_notice", "ok" if ok else "error",
                             None if ok else "send_failed", trace_id, **meta)
    except Exception as e:  # noqa: BLE001
        host_config.log(f"gpu idle notice: {e!r}")
    finally:
        st.busy.release()
