"""Telegram /host: a compact resource report for the agent host (runs inside the chat bridge).

Reads /proc, shutil.disk_usage and os.getloadavg only (no extra dependencies) and
never prints secrets. Provider-neutral: the agents' last activity (for the idle
auto-stop estimate) comes from the optional provider_last_activity of the main and
chat_fallback providers, plus the bridge's owner-activity marker (lib/idle_stop.py). Idle settings and keep-awake
holds come from ra_common/awake.py, the reader agentctl idle-check uses too.
"""

import os
import pathlib
import shutil
import socket
import subprocess
import time

import accounts  # same directory
import host_config  # same directory
from chat.notice_format import Detailed

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
RESTART_FLAG = pathlib.Path("/run/remote-agent/restart-pending")  # agentctl's deferred restart
DISKS = ("/", "/srv/agent")
GB = 1024 ** 3


def meminfo():
    """/proc/meminfo as {field: bytes}."""
    out = {}
    for line in pathlib.Path("/proc/meminfo").read_text().splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[name] = int(parts[0]) * 1024  # values are in kB
    return out


def size(n):
    return f"{n / GB:.1f}G" if n >= GB else f"{n / 1024 ** 2:.0f}M"


def duration(seconds):
    m = int(seconds // 60)
    if m >= 24 * 60:
        return f"{m // 1440}d {m % 1440 // 60}h"
    return f"{m // 60}h {m % 60}m" if m >= 60 else f"{m}m"


def uptime_seconds():
    return float(pathlib.Path("/proc/uptime").read_text().split()[0])


def config():
    return host_config.load()


def ssm_session_open():
    """An interactive SSM session (make shell / login / attach) keeps the host awake."""
    for comm in pathlib.Path("/proc").glob("[0-9]*/comm"):
        try:
            if comm.read_text().strip() == "ssm-session-wor":
                return True
        except OSError:
            pass
    return False


def provider_last_activity(provider):
    """Epoch seconds of the agent's last activity via provider.sh over all its accounts that have
    a dir (lib/accounts.py; agentctl provider_activity), or 0 (unknown/unsupported)."""
    script = accounts.provider_script(provider, "provider_last_activity", RA_ROOT, cd_home=False, optional=True)
    best = 0
    for account in accounts.accounts_of(provider, RA_ROOT):
        d = accounts.config_dir(provider, account, root=RA_ROOT)
        if account != accounts.default() and not (d and d.is_dir()):
            continue
        try:
            p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=5,
                               env=accounts.env(provider, account, root=RA_ROOT))
            best = max(best, int(p.stdout.strip() or 0))
        except (subprocess.SubprocessError, ValueError, OSError):
            pass
    return best


def default_agent_activity():
    """The default agent's last activity (provider_last_activity, epoch), or 0. The bridge's idle_stop clock."""
    try:
        return provider_last_activity(host_config.default_agent())
    except Exception as e:  # noqa: BLE001
        host_config.log(f"agent activity unknown: {e!r}")
        return 0


def activity_providers(cfg):
    """The main provider plus settings.chat_fallback (agentctl all_agents_last_activity)."""
    return [host_config.default_agent(cfg)] + host_config.fallback_providers(cfg, RA_ROOT)


def owner_activity():
    """The owner's last activity in the bridge's last-turn marker (idle_stop.owner_at), or 0."""
    try:
        import idle_stop  # same directory
        return idle_stop.owner_at(idle_stop.read_marker(idle_stop.MARKER))
    except Exception:  # noqa: BLE001
        return 0


def minutes_text(v):
    return "off" if v == 0 else f"{v} min"


def idle_lines(cfg, now=None):
    """Auto-stop status, mirroring `agentctl idle-check` (which runs on a timer, so it's approximate): the idle
    settings and where each comes from, the active keep-awake holds (ra_common/awake.py, the same reader), then
    when the host would stop."""
    now = time.time() if now is None else now
    settings, holds = host_config.awake().status(int(now))
    minutes = settings["idle_stop_minutes"][0]
    lines = ["Idle settings: " + " · ".join(
        f"{label} {minutes_text(settings[name][0])} ({settings[name][1]})"
        for label, name in (("stop", "idle_stop_minutes"), ("after a task", "task_idle_stop_minutes"),
                            ("hold max", "awake_hold_max_minutes")))]
    if holds:
        lines.append(f"Keep-awake holds: {len(holds)}")
        for h in holds:
            lines.append(f"  {h['source']} {h['key']} · {h['reason'] or 'no reason given'} · "
                         f"ends in {duration(max(0, h['ends'] - now))}")
    if minutes <= 0:
        return lines + ["Auto-stop: off"]
    head = f"Auto-stop: after {minutes} min idle"
    busy = ["hold"] if holds else []
    if ssm_session_open():
        busy.append("SSM session")
    if os.getloadavg()[1] >= 0.5:  # agentctl uses the 5-minute load
        busy.append("load")
    if busy:
        return lines + [f"{head} · busy ({', '.join(busy)})"]
    boot = now - uptime_seconds()
    last = max(boot, owner_activity(), *map(provider_last_activity, activity_providers(cfg)))
    idle = max(0, now - last)
    left = minutes * 60 - idle
    return lines + [f"{head} · idle {duration(idle)}, stops in ~{duration(max(0, left))}"]


def jobs_line():
    """Running + queued dev jobs (lib/devjobs/dev_jobs.py). Returns (text, a job is running)."""
    try:
        from devjobs import dev_jobs  # lazy so a job-module bug can't break /host
        jobs = dev_jobs.list_jobs()
        active = bool(dev_jobs.active_ids())  # one marker per running job
    except Exception as e:  # noqa: BLE001
        return f"Dev jobs: unavailable ({type(e).__name__})", False
    running = [j for j in jobs if j.get("status") == "running"]
    queued = [j for j in jobs if j.get("status") == "queued"]
    text = f"Dev jobs: {len(running)} running, {len(queued)} queued"
    for j in running:
        paused = " (paused)" if j.get("waiting") else ""
        text += f"\n  {j['id']}{paused} {(j.get('title') or j.get('task') or '')[:50]}"
    return text, active or bool(running)


def mcp_line():
    """"MCP: nitan active" (lib/mcp_host/mcp_runtime.py brief; details: agentctl mcp status)."""
    try:
        from mcp_host import mcp_runtime  # lazy so an MCP bug can't break /host
        return mcp_runtime.brief()
    except Exception as e:  # noqa: BLE001
        return f"MCP: unavailable ({type(e).__name__})"


def gateway_line():
    """"Model gateway: active, local-qwen (not set up), luna" when it's on (lib/gateway/model_gateway.py brief),
    else None."""
    try:
        from gateway import model_gateway  # lazy so a gateway bug can't break /host
        return model_gateway.brief()
    except Exception as e:  # noqa: BLE001
        return f"Model gateway: unavailable ({type(e).__name__})"


RA_GPU = "/usr/local/bin/ra-gpu"


def gpu_line(run=subprocess.run):
    """"GPU box: stopped · today 0.5 h of the 4 h daily cap · ~$0.40 at $0.805/h" when the GPU model box exists
    (`sudo -n ra-gpu status --brief`: root asks the wake bot for its state), else None."""
    if not os.path.exists(RA_GPU):
        return None
    try:
        p = run(["sudo", "-n", RA_GPU, "status", "--brief"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return "GPU box: unknown (ra-gpu didn't answer)"
    if p.returncode != 0:
        return "GPU box: unknown (sudo ra-gpu status)"
    return p.stdout.strip().splitlines()[0] if p.stdout.strip() else None


def report(bridge_note=None):
    """The /host reply. bridge_note: optional line about the chat bridge's own queue."""
    lines = [f"🖥 {socket.gethostname()} · up {duration(uptime_seconds())}"]

    m = meminfo()
    total, avail = m.get("MemTotal", 0), m.get("MemAvailable", 0)
    lines.append(f"RAM {size(total - avail)} used · {size(avail)} avail · {size(total)} total")
    swap_total = m.get("SwapTotal", 0)
    if swap_total:
        lines.append(f"Swap {size(swap_total - m.get('SwapFree', 0))} / {size(swap_total)}")
    else:
        lines.append("Swap: none")

    for path in DISKS:
        try:
            d = shutil.disk_usage(path)
        except OSError:
            continue
        lines.append(f"Disk {path} {size(d.used)}/{size(d.total)} ({d.used * 100 // max(d.total, 1)}%)"
                     f" · {size(d.free)} free")

    l1, l5, l15 = os.getloadavg()
    lines.append(f"Load {l1:.2f} {l5:.2f} {l15:.2f} · {os.cpu_count() or '?'} CPUs")

    metrics = lines[1:]
    lines = lines[:1]
    jobs, _ = jobs_line()
    lines.append(jobs)
    if bridge_note:
        lines.append(bridge_note)
    lines.append(mcp_line())
    gateway = gateway_line()
    if gateway:
        lines.append(gateway)
    gpu = gpu_line()
    if gpu:
        lines.append(gpu)
    if RESTART_FLAG.exists():
        lines.append("Agent restart pending (runs once the agent is quiet)")
    try:
        lines.extend(idle_lines(config()))
    except Exception as e:  # noqa: BLE001
        lines.append(f"Auto-stop: unknown ({type(e).__name__})")
    return Detailed.build("\n".join(lines), "\n".join(metrics))


if __name__ == "__main__":
    print(report())
