#!/usr/bin/python3
"""Self-shutdown for the GPU model box: gpu-model-idle.timer runs this every minute, as root, on the box.

Powers the box off (the instance's shutdown behaviour is stop, so this is a stop) when:
- no model request for IDLE_STOP_MINUTES after the startup grace, or
- the box has run DAILY_CAP_HOURS in the past 24 hours, requests or not.
Until vLLM first answers after boot (model load, a slow first start), the box counts as busy, for at most
LOAD_MAX_MINUTES after boot: a slow boot or a benchmark isn't powered off as idle. A vLLM that never answers
is powered off LOAD_MAX_MINUTES + IDLE_STOP_MINUTES after boot (reason "not_healthy"). The daily cap applies
throughout.
It needs nothing but the box itself, so it works when the main host is down.

"A request" comes from vLLM's own Prometheus metrics on loopback (port 18000):
- vllm:num_requests_running + vllm:num_requests_waiting > 0 (a request in flight now), or
- vllm:request_success_total, vllm:prompt_tokens_total or vllm:generation_tokens_total went up since the
  last check (a request started or finished in between). Counters that go down mean vLLM restarted: the
  new values are compared with zero.
/health, /metrics and /v1/models calls don't move these, so health checks keep nobody awake.
Also active: the setup or benchmark unit running, or an open SSM session (ssm-session-worker).

State (recent runs, last request) is in /var/lib/gpu-model/idle-state.json, so the count survives
stop/start. Every power-off is one JSON line in /var/log/gpu-model/power.jsonl (time, reason, minutes idle,
hours in the past 24 hours, no request content) and in the journal.
"""

import json
import math
import os
import pathlib
import subprocess
import sys
import time
import urllib.request

import gpu_settings

STATE_FILE = gpu_settings.STATE / "idle-state.json"
POWER_LOG = pathlib.Path("/var/log/gpu-model/power.jsonl")
HOLD_UNITS = ("gpu-model-setup.service", "gpu-model-benchmark.service")
WINDOW = 24 * 3600
GAUGES = ("vllm:num_requests_running", "vllm:num_requests_waiting")
COUNTERS = ("vllm:request_success_total", "vllm:prompt_tokens_total", "vllm:generation_tokens_total")


def parse_metrics(text):
    """Prometheus text -> {name: sum over all label sets} for the gauges and counters above."""
    out = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        name = line.split("{", 1)[0].split(" ", 1)[0]
        if name not in GAUGES + COUNTERS:
            continue
        try:
            out[name] = out.get(name, 0.0) + float(line.rsplit(" ", 1)[1])
        except (IndexError, ValueError):
            continue
    return out


def requests_seen(prev, cur):
    """True if the counters show a request since `prev` (None: first sample since boot)."""
    cur_c = [cur.get(k, 0.0) for k in COUNTERS]
    prev_c = [prev.get(k, 0.0) for k in COUNTERS] if prev else None
    if prev_c is None or any(c < p for c, p in zip(cur_c, prev_c)):
        prev_c = [0.0] * len(COUNTERS)  # first sample, or vLLM restarted
    return any(c > p for c, p in zip(cur_c, prev_c))


def runtime(state, now, boot_id, boot_time):
    """Keep recent completed boot intervals and count their overlap with the last 24 hours."""
    same_boot = state.get("boot_id") == boot_id
    last_tick = state.get("last_tick")
    past = state.get("past_runs", [])
    if "day" in state and last_tick is not None:
        # Old state has only a calendar-day total. Keep it as an interval ending at the last observation.
        end = min(last_tick, boot_time) if same_boot else last_tick
        past = [(last_tick - state["run_seconds"], end)]
    elif not same_boot and last_tick is not None and "boot_time" in state:
        past = [*past, (state["boot_time"], last_tick)]
    cutoff = now - WINDOW
    past = [(max(start, cutoff), min(end, boot_time)) for start, end in past
            if max(start, cutoff) < min(end, boot_time)]
    return past, sum(end - start for start, end in past) + max(0, now - max(boot_time, cutoff))


def decide(state, now, boot_id, boot_time, metrics, held, settings):
    """One tick: (new state, None or "idle" or "daily_cap"). Pure: no I/O.

    metrics: parse_metrics() output, or None when vLLM didn't answer (still loading, or down).
    """
    idle_min = gpu_settings.number(settings, "IDLE_STOP_MINUTES", 10)
    cap_h = gpu_settings.number(settings, "DAILY_CAP_HOURS", 4)
    grace_min = gpu_settings.number(settings, "STARTUP_GRACE_MINUTES", 10)
    load_min = gpu_settings.number(settings, "LOAD_MAX_MINUTES", 30)
    st = dict(state)
    st.pop("day", None)
    past, seconds = runtime(state, now, boot_id, boot_time)
    if st.get("boot_id") != boot_id:
        st.update(boot_id=boot_id, last_active=boot_time, counters=None, healthy=False)
    st.update(boot_time=boot_time, past_runs=past, run_seconds=seconds, last_tick=now)

    if metrics is not None:
        st["healthy"] = True  # vLLM answered at least once since boot
    loading = not st.get("healthy") and now - boot_time < load_min * 60
    active = held or loading
    if metrics is not None:
        if sum(metrics.get(k, 0.0) for k in GAUGES) > 0 or requests_seen(st.get("counters"), metrics):
            active = True
        st["counters"] = {k: metrics.get(k, 0.0) for k in COUNTERS}
    if active:
        st["last_active"] = now

    if cap_h > 0 and st["run_seconds"] >= cap_h * 3600:
        return st, "daily_cap"
    if now - boot_time < grace_min * 60:
        return st, None
    if idle_min > 0 and now - st["last_active"] >= idle_min * 60:
        return st, "idle" if st.get("healthy") else "not_healthy"
    return st, None


# ---- I/O around decide() ----

def boot_info():
    boot_id = pathlib.Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    btime = next(int(ln.split()[1]) for ln in pathlib.Path("/proc/stat").read_text().splitlines()
                 if ln.startswith("btime "))
    return boot_id, float(btime)


def read_metrics():
    try:
        with urllib.request.urlopen("http://127.0.0.1:18000/metrics", timeout=5) as r:
            return parse_metrics(r.read().decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None


def held():
    for unit in HOLD_UNITS:
        if subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0:
            return True
    for proc in pathlib.Path("/proc").iterdir():
        try:
            if proc.name.isdigit() and (proc / "comm").read_text().strip() == "ssm-session-wor":
                return True  # comm is cut to 15 characters
        except OSError:
            continue
    return False


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, STATE_FILE)


def admitted_cap(boot_time):
    """Read only the cap issued for this start; keep the local self-stop cap offline."""
    try:
        descriptor = json.loads((gpu_settings.ETC / "runtime-settings.json").read_text())
        import boto3
        from botocore.config import Config

        config = Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1})
        ssm = boto3.client("ssm", region_name=descriptor["region"], config=config)
        value = json.loads(ssm.get_parameter(Name=descriptor["parameter"])["Parameter"]["Value"])
        hours = value["hours"]
        if type(hours) in (int, float) and math.isfinite(hours) and hours >= 0 and 0 <= boot_time - value["issued"] < 600:
            return hours
    except Exception as exc:  # noqa: BLE001 (the local idle and runtime safety checks must continue)
        print(f"gpu runtime settings unavailable ({type(exc).__name__})", file=sys.stderr)
    return None


def main():
    settings = gpu_settings.load()
    now = time.time()
    boot_id, boot_time = boot_info()
    metrics = read_metrics()
    previous = load_state()
    cap = previous.get("cap_hours") if previous.get("boot_id") == boot_id else None
    if cap is None:
        cap = admitted_cap(boot_time)
    effective = settings if cap is None else dict(settings, DAILY_CAP_HOURS=cap)
    state, reason = decide(previous, now, boot_id, boot_time, metrics, held(), effective)
    if cap is None:
        state.pop("cap_hours", None)
    else:
        state["cap_hours"] = cap
    save_state(state)
    if not reason:
        return
    event = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "event": "gpu_model.poweroff",
        "reason": reason,
        "idle_minutes": round((now - state["last_active"]) / 60, 1),
        "hours_24h": round(state["run_seconds"] / 3600, 2),
        "uptime_minutes": round((now - boot_time) / 60, 1),
    }
    POWER_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(POWER_LOG, "a") as f:
        f.write(json.dumps(event) + "\n")
    print(f"gpu-model: powering off: {reason} ({event['idle_minutes']} min idle, "
          f"{event['hours_24h']} h in the past 24 h)", flush=True)
    subprocess.run(["systemctl", "poweroff"], check=False)


if __name__ == "__main__":
    sys.exit(main())
