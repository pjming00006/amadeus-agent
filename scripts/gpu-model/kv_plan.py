#!/usr/bin/python3
"""Which KV cache type and context length vLLM starts with (on the box; stdlib only).

  kv_plan.py plan      vllm-serve.sh, before vLLM starts: prints "KV_CACHE_DTYPE MAX_MODEL_LEN" and records
                       "starting" (the reason for a fallback goes to stderr, so the journal shows it)
  kv_plan.py healthy   vllm-serve.sh's watcher, once /health answers: records "healthy"
  kv_plan.py stopped   ExecStopPost of gpu-model-vllm.service: a start that failed before it was healthy
                       (systemd's SERVICE_RESULT isn't "success") with fp8 is remembered as "fp8 failed"
  kv_plan.py reset     forget a failed fp8 start (setup.sh, after new kernels; as the vllm user)
  kv_plan.py kernels   setup.sh: "ok" (exit 0), or why fp8 can't run (exit 1), for this box's GPU
  kv_plan.py show      the state as JSON (benchmark.py, push.sh status)

KV_CACHE_DTYPE=fp8 needs FlashInfer's prebuilt kernels in vLLM's venv: flashinfer-jit-cache (a meta package)
plus the package with the kernels for this GPU's architecture, flashinfer-jit-cache-sm89 on the L4
(nvidia-smi's compute_cap 8.9). The box has no CUDA toolkit, so FlashInfer can't compile them itself (no nvcc). vLLM starts with KV_CACHE_DTYPE=auto and
FALLBACK_MAX_MODEL_LEN instead (never more than MAX_MODEL_LEN), with one clear journal line, when
- the kernels aren't installed (and there's no nvcc), or
- the last fp8 start failed before vLLM was healthy (e.g. a kernel that still wants nvcc, or a KV cache too
  small for MAX_MODEL_LEN): one failed start, then auto, never a crash loop.
State: /var/lib/gpu-model/vllm/kv-state.json (the vllm user's directory).
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time

import gpu_settings

STATE_FILE = gpu_settings.STATE / "vllm" / "kv-state.json"
FALLBACK_LEN = 28672  # fits the L4 with a 16-bit KV cache (first live test, 2026-12-05)
KERNELS = "flashinfer_jit_cache"


def gpu_arch(run=subprocess.run):
    """This box's GPU as FlashInfer names its kernel packages ("sm89" for compute_cap 8.9), or None when
    nvidia-smi can't tell (no driver loaded yet)."""
    try:
        p = run(["nvidia-smi", "--query-gpu=compute_cap", "--format=csv,noheader"], capture_output=True,
                text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.fullmatch(r"(\d+)\.(\d+)", (p.stdout or "").strip().splitlines()[0].strip() if p.stdout.strip() else "")
    return f"sm{m.group(1)}{m.group(2)}" if p.returncode == 0 and m else None


def kernels_problem(root=gpu_settings.ROOT, which=shutil.which, arch=None):
    """None when FlashInfer can run fp8 KV kernels without compiling: the meta package and the kernels for
    `arch` (gpu_arch(); None: any architecture's) are in the venv, or, unusually, a CUDA toolkit is there to
    compile them. Else why not, in plain words."""
    if which("nvcc") or which("nvcc", path="/usr/local/cuda/bin"):
        return None
    site = list((root / "venv").glob("lib/python3*/site-packages"))
    if not any((s / KERNELS / "__init__.py").exists() for s in site):
        return "FlashInfer's prebuilt kernels (flashinfer-jit-cache) aren't installed and there's no nvcc (run setup.sh)"
    pattern = f"{KERNELS}_{arch}-*.dist-info" if arch else f"{KERNELS}_sm*-*.dist-info"
    if not any(any(s.glob(pattern)) for s in site):
        want = f"flashinfer-jit-cache-{arch}" if arch else "flashinfer-jit-cache-smXX"
        return f"FlashInfer has no kernels for this GPU ({want} isn't installed; pins.py GPU_ARCH, then setup.sh)"
    return None


def kernels_ready(root=gpu_settings.ROOT, which=shutil.which, arch=None):
    return kernels_problem(root, which, arch) is None


def length(settings, key, default):
    try:
        n = int(settings.get(key, default))
    except (TypeError, ValueError):
        return default
    return n if n > 0 else default


def choose(settings, kernels, state):
    """(dtype, max_model_len, why it fell back or None). kernels: True, False or kernels_problem()'s reason. Pure."""
    dtype = settings.get("KV_CACHE_DTYPE") or "auto"
    max_len = length(settings, "MAX_MODEL_LEN", FALLBACK_LEN)
    if not dtype.startswith("fp8"):
        return dtype, max_len, None
    if kernels is not True:  # False, or why not (kernels_problem())
        why = kernels if isinstance(kernels, str) else (
            "FlashInfer's prebuilt kernels (flashinfer-jit-cache) aren't installed and there's no nvcc (run setup.sh)")
    elif (state.get("fp8_failed") or {}).get("dtype") == dtype:
        why = (f"the last start with it failed before vLLM was healthy ({state['fp8_failed'].get('result')}; "
               "setup.sh or kv_plan.py reset tries it again)")
    else:
        return dtype, max_len, None
    return "auto", min(max_len, length(settings, "FALLBACK_MAX_MODEL_LEN", FALLBACK_LEN)), why


def after_stop(state, result, exit_status=""):
    """The state after the unit stopped. result: systemd's SERVICE_RESULT ("success" for a stop or restart)."""
    st = dict(state)
    if st.get("phase") == "starting" and result and result != "success":
        st["phase"] = "failed"
        if str(st.get("dtype", "")).startswith("fp8"):
            st["fp8_failed"] = {"dtype": st["dtype"], "result": f"{result} {exit_status}".strip(), "ts": int(time.time())}
    return st


def load(path=STATE_FILE):
    try:
        return json.loads(pathlib.Path(path).read_text())
    except (OSError, ValueError):
        return {}


def save(state, path=STATE_FILE):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(state) + "\n")
    os.replace(tmp, path)


def main(argv, path=STATE_FILE, settings=None, kernels=None):
    verb = argv[0] if argv else ""
    state = load(path)
    if verb == "plan":
        settings = gpu_settings.load() if settings is None else settings
        kernels = (kernels_problem(arch=gpu_arch()) or True) if kernels is None else kernels
        dtype, max_len, why = choose(settings, kernels, state)
        if why:
            print(f"gpu-model: KV_CACHE_DTYPE={settings.get('KV_CACHE_DTYPE')} unavailable: {why}. "
                  f"Starting with KV_CACHE_DTYPE={dtype} MAX_MODEL_LEN={max_len} instead.", file=sys.stderr, flush=True)
        state.update(phase="starting", dtype=dtype, max_model_len=max_len, configured=settings.get("KV_CACHE_DTYPE"),
                     fallback=why, ts=int(time.time()))
        save(state, path)
        print(dtype, max_len)
    elif verb == "healthy":
        if state.get("phase") == "starting":
            state["phase"] = "healthy"
            if state.get("dtype") == (state.get("fp8_failed") or {}).get("dtype"):
                state.pop("fp8_failed", None)
            save(state, path)
    elif verb == "stopped":
        new = after_stop(state, os.environ.get("SERVICE_RESULT", ""), os.environ.get("EXIT_STATUS", ""))
        if new != state:
            save(new, path)
            if new.get("fp8_failed") != state.get("fp8_failed"):
                print(f"gpu-model: vLLM failed to start with KV_CACHE_DTYPE={new['dtype']}; the next start uses "
                      "KV_CACHE_DTYPE=auto (journalctl -u gpu-model-vllm for the error)", file=sys.stderr, flush=True)
    elif verb == "reset":
        state.pop("fp8_failed", None)
        if state:
            save(state, path)
    elif verb == "kernels":
        problem = kernels_problem(arch=gpu_arch())
        print(problem or "ok")
        return 1 if problem else 0
    elif verb == "show":
        print(json.dumps(state))
    else:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
