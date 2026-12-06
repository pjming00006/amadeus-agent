#!/usr/bin/python3
"""Measures the GPU model box and writes a plain-words report (root, on the box; stdlib only).

  benchmark.py [--prompt-tokens 25000] [--gen-tokens 256] [--no-kv-compare]

From the laptop: scripts/gpu-model/push.sh INSTANCE_ID benchmark, then ... report. Best right after a
fresh start of the box (the cold-start line reads this boot's first vLLM start). Reports:
- cold start: boot -> vLLM healthy, with the weight load and engine warm-up from vLLM's log
- context that fits: vLLM's "KV cache size: N tokens" for the KV cache type it runs with and, unless
  --no-kv-compare, the other one (auto vs fp8): vLLM restarts with a temporary override and back (auto at
  most FALLBACK_MAX_MODEL_LEN, which fits a 16-bit cache). fp8 is
  skipped when the box can't run it (no prebuilt kernels, or a failed fp8 start: kv_plan.py)
- prompt processing and generation tokens/s for one --prompt-tokens prompt (synthetic text, a fresh
  random prefix so no cache helps), then the same prompt again (prefix cache, if on)
- memory: GPU (nvidia-smi) and RAM in use; whether the model uses hybrid attention (its config.json)
Writes /var/lib/gpu-model/benchmark.txt (+ .json) every time, also when vLLM doesn't start: then the report
says so, with vLLM's own error lines from the journal (a start that fails or restarts ends the wait at once).
Sends synthetic text only; logs no prompt text.
"""

import argparse
import datetime
import json
import os
import pathlib
import random
import re
import subprocess
import sys
import time
import urllib.request
import zoneinfo

import gpu_settings
import kv_plan

OUT = gpu_settings.STATE / "benchmark.txt"
OVERRIDE = pathlib.Path("/run/gpu-model/override.env")
UNIT = "gpu-model-vllm.service"
WORDS = ("river stone ledger window quiet copper orbit signal harvest lantern meadow cipher velvet ember "
         "summit thread canyon pillar echo marble falcon garden anchor prism tundra beacon willow quartz "
         "harbor comet saddle nickel violet granite feather cobalt island timber crystal").split()


# ---- parsing (pure, unit-tested) ----

def parse_vllm_log(lines):
    """journalctl -o short-unix lines of one vLLM start -> numbers from its startup log (missing: absent)."""
    out = {}
    pats = {
        "kv_tokens": (r"KV cache size: ([\d,]+) tokens", lambda m: int(m.group(1).replace(",", ""))),
        "kv_gib": (r"Available KV cache memory: ([\d.]+) GiB", lambda m: float(m.group(1))),
        "weights_gib": (r"Model loading took ([\d.]+) GiB memory and ([\d.]+) seconds", lambda m: float(m.group(1))),
        "weights_load_s": (r"Model loading took ([\d.]+) GiB memory and ([\d.]+) seconds", lambda m: float(m.group(2))),
        "engine_init_s": (r"init engine \(profile, create kv cache, warmup model\) took ([\d.]+)", lambda m: float(m.group(1))),
        "ready_ts": (r"Application startup complete", None),
    }
    for line in lines:
        for key, (pat, conv) in pats.items():
            if key in out:
                continue
            m = re.search(pat, line)
            if m:
                if conv is None:
                    try:
                        out[key] = float(line.split(" ", 1)[0])
                    except ValueError:
                        continue
                else:
                    out[key] = conv(m)
    return out


def attention_layout(config):
    """config.json -> (linear-attention layers, full-attention layers), or None if it doesn't say."""
    text = config.get("text_config", config)
    types = text.get("layer_types")
    if not types:
        return None
    return sum(t == "linear_attention" for t in types), sum(t == "full_attention" for t in types)


def stream_stats(events, t0):
    """[(time, chunk dict)] of a streamed /v1/completions -> timings and token counts."""
    first = next((t for t, c in events if any(ch.get("text") for ch in c.get("choices", []))), None)
    usage = next((c["usage"] for _, c in reversed(events) if c.get("usage")), {})
    end = events[-1][0] if events else t0
    out = {"prompt_tokens": usage.get("prompt_tokens"), "gen_tokens": usage.get("completion_tokens")}
    if first is not None:
        out["ttft_s"] = first - t0
        if out["prompt_tokens"]:
            out["prefill_tps"] = out["prompt_tokens"] / max(first - t0, 1e-6)
        if out["gen_tokens"] and out["gen_tokens"] > 1 and end > first:
            out["gen_tps"] = (out["gen_tokens"] - 1) / (end - first)
    return out


def fmt_duration(s):
    s = int(round(s))
    return f"{s // 60} min {s % 60} s" if s >= 60 else f"{s} s"


def fmt_tokens(n):
    return f"{n:,}" if n is not None else "unknown"


def render(r):
    """Report dict -> plain-words lines (docs/STYLE.md: label: value, one thing per line)."""
    lines = [f"GPU model benchmark: {r['model']} ({r['when']})", f"vLLM: {r.get('vllm', 'unknown')}"]
    if r.get("error"):
        lines.append(f"Not finished: {r['error']}")
        lines += [f"  vLLM: {e}" for e in r.get("vllm_errors", [])]
    cold = r.get("cold_start_s")
    if cold is not None:
        parts = [f"{k} {fmt_duration(r[v])}" for k, v in (("weights load", "weights_load_s"),
                                                       ("engine warm-up", "engine_init_s")) if r.get(v) is not None]
        lines.append(f"Cold start: {fmt_duration(cold)} from boot to healthy"
                     + (f" ({', '.join(parts)})" if parts else "") + ". EC2's own start before boot not included.")
    else:
        lines.append("Cold start: unknown (vLLM's ready line not in this boot's log)")
    if r.get("kv_fallback"):
        lines.append(f"KV cache fallback: {r['kv_fallback']}")
    for kv in r.get("kv", []):
        if kv.get("skipped"):
            lines.append(f"Context with {kv['dtype']} KV cache: skipped, {kv['skipped']}")
            continue
        if kv.get("error"):
            lines.append(f"Context with {kv['dtype']} KV cache: {kv['error']}")
            lines += [f"  vLLM: {e}" for e in kv.get("vllm_errors", [])]
            continue
        fits = fmt_tokens(kv.get("kv_tokens"))
        lines.append(f"Context that fits with {kv['dtype']} KV cache: {fits} tokens"
                     + (f" ({kv['kv_gib']:.1f} GiB of KV cache)" if kv.get("kv_gib") else ""))
        run = kv.get("run") or {}
        if run.get("error"):
            lines.append(f"  Speed: {run['error']}")
        elif run:
            lines.append(f"  Prompt processing: {run.get('prefill_tps', 0):,.0f} tokens/s "
                         f"({fmt_tokens(run.get('prompt_tokens'))}-token prompt, first token after {run.get('ttft_s', 0):.1f} s)")
            lines.append(f"  Generation: {run.get('gen_tps', 0):.1f} tokens/s ({fmt_tokens(run.get('gen_tokens'))} tokens)")
            if run.get("cached_ttft_s") is not None:
                lines.append(f"  Same prompt again: first token after {run['cached_ttft_s']:.1f} s (prefix cache)")
    lines.append(f"MAX_MODEL_LEN: {fmt_tokens(r.get('max_model_len'))} (raise it in settings.local.env up to what fits)")
    gpu = r.get("gpu") or {}
    if gpu:
        lines.append(f"GPU memory: {gpu['used_gib']:.1f} of {gpu['total_gib']:.1f} GiB in use ({gpu['name']}, driver {gpu['driver']})"
                     + (f"; weights {r['weights_gib']:.1f} GiB" if r.get("weights_gib") else ""))
    ram = r.get("ram") or {}
    if ram:
        lines.append(f"Box RAM: {ram['used_gib']:.1f} of {ram['total_gib']:.1f} GiB in use")
    layout = r.get("attention")
    if layout:
        lines.append(f"Attention: hybrid, {layout[0]} linear-attention + {layout[1]} full-attention layers "
                     "(only the full-attention layers grow a per-token KV cache)" if layout[0]
                     else f"Attention: standard, {layout[1]} full-attention layers")
    else:
        lines.append("Attention: not stated in config.json")
    return "\n".join(lines) + "\n"


# ---- talking to the box ----

class Server:
    def __init__(self, settings, key):
        self.base = f"http://127.0.0.1:{settings.get('MODEL_PORT', '8000')}"
        self.model = settings.get("SERVED_MODEL_NAME", "qwen3.6-27b")
        self.key = key

    def post(self, path, body, timeout=600):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.key}"})
        return urllib.request.urlopen(req, timeout=timeout)

    def healthy(self):
        try:
            with urllib.request.urlopen(self.base + "/health", timeout=5) as r:
                return r.status == 200
        except (OSError, ValueError):
            return False

    def wait_healthy(self, timeout=1200, unit=None, clock=time.time, sleep=time.sleep):
        """(True, None) once /health answers; (False, why) as soon as vLLM exits or restarts (systemd's
        NRestarts goes up, or the unit failed or stopped), or after `timeout` seconds."""
        unit = unit or unit_state
        start = unit()
        end = clock() + timeout
        while clock() < end:
            if self.healthy():
                return True, None
            now = unit()
            if now["active"] in ("failed", "inactive") or now["restarts"] > start["restarts"]:
                return False, f"vLLM exited while starting (unit {now['active']}, {now['restarts']} restarts)"
            sleep(5)
        return False, f"vLLM wasn't healthy after {timeout // 60} min"

    def count(self, text):
        with self.post("/tokenize", {"model": self.model, "prompt": text, "add_special_tokens": False}) as r:
            return json.load(r)["count"]

    def prompt(self, tokens, seed):
        """Synthetic text of about `tokens` tokens (within 1%), starting with a random nonce."""
        rng = random.Random(seed)
        words = [f"Session {seed}:"]
        per_word = 1.5
        for _ in range(4):
            need = int((tokens - self.count(" ".join(words))) / per_word)
            if abs(need) * per_word < tokens * 0.01:
                break
            if need > 0:
                words += [rng.choice(WORDS) for _ in range(need)]
            else:
                del words[need:]
            per_word = max(0.5, self.count(" ".join(words)) / len(words))
        return " ".join(words)

    def complete(self, prompt, gen_tokens):
        body = {"model": self.model, "prompt": prompt, "max_tokens": gen_tokens, "temperature": 0,
                "ignore_eos": True, "stream": True, "stream_options": {"include_usage": True}}
        t0, events = time.time(), []
        with self.post("/v1/completions", body) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:") or line == "data: [DONE]":
                    continue
                events.append((time.time(), json.loads(line[5:])))
        return stream_stats(events, t0)


def unit_state():
    out = subprocess.run(["systemctl", "show", "-p", "ActiveState", "-p", "NRestarts", UNIT],
                         capture_output=True, text=True).stdout
    kv = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    try:
        restarts = int(kv.get("NRestarts", "0"))
    except ValueError:
        restarts = 0
    return {"active": kv.get("ActiveState", "unknown"), "restarts": restarts}


ERROR_RE = re.compile(r"(Error|Exception|error:|ERROR|CUDA out of memory|nvcc|exceeds|not enough|insufficient)")


def error_lines(lines, limit=8, width=300):
    """The last `limit` lines of a vLLM log that look like its error (tracebacks' last lines, ValueError...),
    without the journal prefix, each cut to `width` characters. vLLM logs no request text (request logging off)."""
    out = []
    for line in lines:
        msg = line.split(": ", 1)[1] if ": " in line else line
        if ERROR_RE.search(msg) and not msg.lstrip().startswith("File "):
            out.append(msg.strip()[:width])
    return out[-limit:]


def vllm_errors(since):
    return error_lines(journal("--since", f"@{int(since)}"))


def journal(*args):
    out = subprocess.run(["journalctl", "-u", UNIT, "-o", "short-unix", "--no-pager", *args],
                         capture_output=True, text=True)
    return out.stdout.splitlines()


def current_invocation_log():
    inv = subprocess.run(["systemctl", "show", "-p", "InvocationID", "--value", UNIT],
                         capture_output=True, text=True).stdout.strip()
    return parse_vllm_log(journal(f"_SYSTEMD_INVOCATION_ID={inv}") if inv else [])


def restart_vllm(server, override=None):
    """-> (ok, why). Restarts vLLM with a temporary override (or back to the configured settings)."""
    if override:
        OVERRIDE.parent.mkdir(parents=True, exist_ok=True)
        OVERRIDE.write_text(override)
    else:
        OVERRIDE.unlink(missing_ok=True)
    subprocess.run(["systemctl", "restart", UNIT], check=True)
    time.sleep(5)
    return server.wait_healthy()


def fp8_unsupported(kernels, state):
    """Why the box can't run an fp8 KV cache now, or None."""
    if not kernels:
        return "FlashInfer's prebuilt kernels aren't installed (run setup.sh)"
    if (state.get("fp8_failed") or {}).get("dtype", "").startswith("fp8"):
        return f"the last fp8 start failed ({state['fp8_failed'].get('result')}; see journalctl -u gpu-model-vllm)"
    return None


def kv_runs(configured, state, kernels, compare):
    """[(dtype, None or why it's skipped)]: the KV cache type vLLM runs with now first, then the other one."""
    running = state.get("dtype") if state.get("phase") == "healthy" else configured
    running = running or "auto"
    out = [(running, None)]
    if compare:
        other = "auto" if running.startswith("fp8") else "fp8"
        out.append((other, fp8_unsupported(kernels, state) if other == "fp8" else None))
    return out


def kv_override(dtype, settings):
    """The override.env for a comparison run with KV cache type dtype. A 16-bit cache holds about half the
    tokens of an fp8 one, so an `auto` run also gets at most FALLBACK_MAX_MODEL_LEN (as kv_plan's fallback)."""
    text = f"KV_CACHE_DTYPE={dtype}\n"
    if not dtype.startswith("fp8"):
        max_len = kv_plan.length(settings, "MAX_MODEL_LEN", kv_plan.FALLBACK_LEN)
        fallback = kv_plan.length(settings, "FALLBACK_MAX_MODEL_LEN", kv_plan.FALLBACK_LEN)
        text += f"MAX_MODEL_LEN={min(max_len, fallback)}\n"
    return text


def speed_run(server, prompt_tokens, gen_tokens, max_len):
    if prompt_tokens + gen_tokens > max_len:
        prompt_tokens = max_len - gen_tokens - 16
    try:
        server.complete("Warm-up.", 8)
        text = server.prompt(prompt_tokens, random.randrange(10**9))
        run = server.complete(text, gen_tokens)
        again = server.complete(text, 1)
        run["cached_ttft_s"] = again.get("ttft_s")
        return run
    except (OSError, ValueError, KeyError) as e:
        return {"error": f"request failed ({type(e).__name__})"}


def gpu_info():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,driver_version,memory.used,memory.total",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, check=True).stdout
        name, driver, used, total = [x.strip() for x in out.splitlines()[0].split(",")]
        return {"name": name, "driver": driver, "used_gib": float(used) / 1024, "total_gib": float(total) / 1024}
    except (OSError, subprocess.CalledProcessError, ValueError, IndexError):
        return {}


def ram_info():
    info = {}
    for line in pathlib.Path("/proc/meminfo").read_text().splitlines():
        k, v = line.split(":", 1)
        info[k] = int(v.split()[0]) / 2**20
    return {"total_gib": info["MemTotal"], "used_gib": info["MemTotal"] - info["MemAvailable"]}


def main(argv=None):
    p = argparse.ArgumentParser(description="GPU model box benchmark")
    p.add_argument("--prompt-tokens", type=int, default=25000)
    p.add_argument("--gen-tokens", type=int, default=256)
    p.add_argument("--no-kv-compare", action="store_true", help="skip the run with the other KV cache type")
    a = p.parse_args(argv)
    if os.geteuid() != 0:
        sys.exit("benchmark: run as root (reads the API key, restarts vLLM)")

    settings = gpu_settings.load(gpu_settings.SETTINGS_FILES[:2])
    tz = zoneinfo.ZoneInfo(settings.get("CAP_TIMEZONE") or "UTC")
    model = settings.get("MODEL", "")
    report = {"model": model, "when": datetime.datetime.now(tz).strftime("%a %Y-%m-%d %H:%M %Z"),
              "max_model_len": None, "kv": []}
    try:
        run(a, settings, report)
    except Exception as e:  # noqa: BLE001 (the report is written whatever happens)
        report.setdefault("error", f"benchmark failed: {type(e).__name__}: {e}")
    finally:
        text = write_report(report)
    print(text, end="")
    return 1 if report.get("error") else 0


def write_report(report):
    text = render(report)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text)
    OUT.with_suffix(".json").write_text(json.dumps(report, indent=1) + "\n")
    return text


def run(a, settings, report):
    model = report["model"]
    server = Server(settings, gpu_settings.API_KEY_FILE.read_text().strip())
    try:
        report["vllm"] = subprocess.run([str(gpu_settings.ROOT / "venv/bin/python"), "-c",
                                         "import importlib.metadata as m; print(m.version('vllm'))"],
                                        capture_output=True, text=True).stdout.strip() or "unknown"
    except OSError:
        pass
    try:
        layout = attention_layout(json.loads((gpu_settings.model_dir(model) / "config.json").read_text()))
        report["attention"] = list(layout) if layout else None
    except (OSError, ValueError):
        report["attention"] = None

    started = time.time()
    if OVERRIDE.exists():  # left over from an interrupted run: back to the configured settings first
        ok, why = restart_vllm(server)
    else:
        ok, why = server.wait_healthy()
    if not ok:
        report["error"] = f"{why}; nothing measured (push.sh <id> logs)"
        report["vllm_errors"] = vllm_errors(started - 1800)
        return

    boot = parse_vllm_log(journal("-b"))
    btime = next(int(ln.split()[1]) for ln in pathlib.Path("/proc/stat").read_text().splitlines() if ln.startswith("btime "))
    if boot.get("ready_ts"):
        report["cold_start_s"] = boot["ready_ts"] - btime
    report.update({k: boot[k] for k in ("weights_load_s", "engine_init_s", "weights_gib") if k in boot})

    state = kv_plan.load()
    report["kv_fallback"] = state.get("fallback")
    configured = settings.get("KV_CACHE_DTYPE", "auto")
    runs = kv_runs(configured, state, kv_plan.kernels_ready(arch=kv_plan.gpu_arch()), not a.no_kv_compare)
    restarted = False
    try:
        for i, (dtype, skip) in enumerate(runs):
            if skip:
                report["kv"].append({"dtype": dtype, "skipped": skip})
                continue
            if i:
                restarted, t0 = True, time.time()
                ok, why = restart_vllm(server, kv_override(dtype, settings))
                served = kv_plan.load()
                if ok and served.get("dtype") != dtype:
                    ok, why = False, f"vLLM fell back to {served.get('dtype')} ({served.get('fallback')})"
                if not ok:
                    report["kv"].append({"dtype": dtype, "error": f"vLLM did not start with it: {why}",
                                         "vllm_errors": vllm_errors(t0)})
                    continue
            served = kv_plan.load()
            max_len = int(served.get("max_model_len") or settings.get("MAX_MODEL_LEN", "28672"))
            if i == 0:
                report["max_model_len"] = max_len
            log = current_invocation_log()
            entry = {"dtype": dtype, "max_model_len": max_len, "kv_tokens": log.get("kv_tokens"), "kv_gib": log.get("kv_gib")}
            entry["run"] = speed_run(server, a.prompt_tokens, a.gen_tokens, max_len)
            if i == 0:
                report["gpu"], report["ram"] = gpu_info(), ram_info()
            report["kv"].append(entry)
    finally:
        if restarted:
            ok, why = restart_vllm(server)  # back to the configured settings
            if not ok:
                report["error"] = f"vLLM didn't come back with the configured settings: {why}"


if __name__ == "__main__":
    sys.exit(main())
