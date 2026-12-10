Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md) (the index line for this
page comes with a later PR of the series).

## GPU model server (on-demand, self-hosted LLM)

The model-server layer of the on-demand personal LLM: one g6.xlarge (NVIDIA L4, 24 GB) running vLLM with an
open-weight model, normally stopped. The box itself (instance, disk, security group, IAM) is Terraform's
job; this page covers what runs on it, from `scripts/gpu-model/`. Later layers: a model gateway on the host
(LiteLLM, routes model names to backends and holds the key), a root tool that wakes the box, and a provider.
Nothing here starts the box or spends money by itself.

```mermaid
flowchart LR
  gw["host: model gateway"] -->|"HTTP :8000, Bearer key<br/>(security group: host only)"| nginx
  subgraph box["GPU box (g6.xlarge, Ubuntu 24.04)"]
    nginx["nginx.service<br/>auth on every path"] -->|"127.0.0.1:18000"| vllm
    vllm["gpu-model-vllm.service<br/>vLLM OpenAI-compatible API"]
    idle["gpu-model-idle.timer (1 min)<br/>gpu_idle.py"] -->|"/metrics"| vllm
    idle -->|"idle or daily cap"| off["systemctl poweroff<br/>(= instance stop)"]
  end
```

### What's on the box

- **OS:** plain Ubuntu 24.04 LTS (x86_64). `setup.sh` installs the NVIDIA driver with `ubuntu-drivers`
  (branch `NVIDIA_DRIVER_BRANCH`, default `580-server-open`). vLLM's PyTorch wheels are built for CUDA 13,
  which needs driver 580 or newer. An AWS Deep Learning AMI also works if its driver is 580+: setup skips the
  driver when one that new is loaded.
- **vLLM 0.34.0** in `/opt/gpu-model/venv`, installed with `pip --require-hashes --only-binary :all:` from
  `scripts/gpu-model/vllm-requirements.txt` (199 packages, torch 2.14.0). The lock has only the hashes of
  the wheels Python 3.12 on x86_64 Linux installs.
- **FlashInfer's prebuilt kernels** (`flashinfer-cubin`, `flashinfer-jit-cache` and the L4's
  `flashinfer-jit-cache-sm89` for CUDA 13, the same version as the locked `flashinfer-python`; `pins.py`
  `GPU_ARCH`): the lock's last block, direct wheel URLs with sha256 from FlashInfer's own
  wheel index (they're not on PyPI; `pins.py kernels`). The fp8 KV cache needs them: FlashInfer otherwise
  compiles its kernels at first use with `nvcc`, and the box has no CUDA toolkit (first live test: fp8 failed
  with no `/usr/local/cuda`). `flashinfer-jit-cache` alone is a meta package with no kernels (second live test:
  pip check said it "requires flashinfer-jit-cache-sm89"); setup checks the installed kernels against the GPU's
  `compute_cap` (`kv_plan.py kernels`) and says "fp8 can't run" when they don't match.
- **Model:** `Intel/Qwen3.6-27B-int4-AutoRound` at commit `abc86de1`, 17.7 GiB: Qwen3.6-27B (Apache 2.0)
  quantized to 4-bit (int4, group size 128, symmetric) by Intel's AutoRound and stored in GPTQ layout
  (`auto_round:auto_gptq`). vLLM 0.34.0 loads it through its `inc` quantization method with Marlin kernels.
  The pinned manifest `scripts/gpu-model/models/Intel--Qwen3.6-27B-int4-AutoRound.json` lists the sha256 of
  every file. `fetch_model.py` downloads exactly those files from that commit and checks each one.
- **Why this build:** Qwen publishes no official 4-bit Qwen3.6-27B (only BF16 and FP8, both too big for 24 GB).
  Among the 4-bit builds on Hugging Face (checked 2026-12-04), Intel's is the smallest and comes from a known
  publisher. Sizes from the safetensors headers: 11.8 GiB layers, 2.4 GiB embeddings, 2.4 GiB output head,
  0.9 GiB vision encoder, 0.3 GiB MTP head. `--language-model-only` skips the vision encoder, and the MTP
  head is only loaded for speculative decoding (off), so about 16.6 GiB stays on the GPU. Alternatives:
  `cyankiwi/Qwen3.6-27B-AWQ-INT4` (19.0 GiB, compressed-tensors AWQ, most downloaded) and
  `QuantTrio/Qwen3.6-27B-AWQ` (20.4 GiB). Both leave less room for context.
- **Hybrid attention (from the model's config.json):** 64 layers, 48 Gated DeltaNet (linear attention, a fixed
  state per request) and 16 full-attention layers with 4 KV heads of 256. Only the full-attention layers keep
  a per-token KV cache. **Measured on the first live start (2026-12-05):** weights 16.8 GiB, 2.13 GiB left for
  the KV cache, which vLLM said holds 29,952 tokens at 16 bits (~75 KiB per token with vLLM's overhead). An
  FP8 cache halves that per token: about 59,900 tokens (computed, not yet measured; the benchmark measures it).
  **Measured on the second live start:** at most 46,343 tokens with fp8. Defaults: fp8 with `MAX_MODEL_LEN`
  45,056 (44K), or 28,672 with the 16-bit fallback. The host's Codex gets the same number (the `local-qwen`
  alias's `context_window` in `host/gateway/models.json`, a test keeps them equal) and compacts at 2/3 of it.
- **Served flags from the manifest:** `--language-model-only --reasoning-parser=qwen3
  --enable-auto-tool-choice --tool-call-parser=qwen3_coder`, as on Qwen's model card.

### Setup (once per box, from the laptop)

The box must be running (start it from the EC2 console or the CLI; that is the owner's call, it costs about
$0.81/h). Then, from this checkout after `make dev`:

```bash
scripts/gpu-model/push.sh i-0123456789abcdef0 setup    # copy scripts/gpu-model over SSM, start setup.sh
scripts/gpu-model/push.sh i-0123456789abcdef0 status   # progress; repeat until "Health: ok"
```

`push.sh` sends the directory as a base64 tarball in SSM Run Command chunks (`scripts/ssm-exec.sh`, region
`AWS_REGION` or us-west-2), checks its sha256 on the box, unpacks it to `/opt/gpu-model/src` and runs
`setup.sh` as the transient unit `gpu-model-setup` (journal: `push.sh <id> logs setup`). Setup takes
about 15 to 30 minutes, mostly the 17.7 GiB download. A fresh driver needs a reboot: setup schedules it
(`shutdown -r +1`), and vLLM starts after the reboot. Running setup again is safe: the venv is rebuilt only
when the lock changes, the model only when its manifest changes.

What setup does, in order: settings to `/etc/gpu-model/`, apt packages (`python3-venv`, `python3-dev`,
`build-essential` for Triton's kernel builds, `ubuntu-drivers-common`), driver, the `vllm` system user,
scripts to `/opt/gpu-model/bin/`, the API key, the vLLM venv (with FlashInfer's prebuilt kernels; a failed fp8
start is forgotten, so fp8 is tried again), the model, the systemd units.

`push.sh <id> logs [vllm|setup|benchmark|idle] [LINES]` prints a unit's journal from the box (default: vLLM,
200 lines), e.g. when vLLM doesn't become healthy.

### Server and API key

- `gpu-model-vllm.service` starts at boot as the `vllm` user (`ProtectSystem=strict`, `ProtectHome`,
  `NoNewPrivileges`; writes only `/var/lib/gpu-model/vllm` for caches). `vllm-serve.sh` runs `vllm serve`
  on `127.0.0.1:18000`. The security group lets the host reach Nginx on `MODEL_PORT`.
- **KV cache plan** (`kv_plan.py`, state in `/var/lib/gpu-model/vllm/kv-state.json`): before each start it
  picks `KV_CACHE_DTYPE` and `MAX_MODEL_LEN`. With `fp8` it starts with `auto` and `FALLBACK_MAX_MODEL_LEN`
  instead (never above `MAX_MODEL_LEN`), with one journal line saying why, when FlashInfer's prebuilt kernels
  for this GPU's architecture aren't in the venv (and there's no `nvcc`), or when the last fp8 start failed before vLLM was healthy (the
  unit's `ExecStopPost` records a start that ended in failure; a stop or restart by systemd doesn't count). So
  a broken fp8 costs one failed start, never a crash loop. A background watcher in `vllm-serve.sh` records the
  first healthy `/health`. `setup.sh` (or `kv_plan.py reset` as the vllm user) forgets a failed fp8 start.
  `push.sh <id> status` shows the KV cache type and length vLLM runs with, and the fallback reason.
- **API key:** 32 random bytes in `/etc/gpu-model/api-key` (root, 0600), made once by setup. systemd hands it
  to the service with `LoadCredential`, and it reaches vLLM as `VLLM_API_KEY`, never on a command line.
  Nginx checks `Authorization: Bearer <key>` on every path and method before forwarding. Its root-only
  site config uses the same key. This covers paths such as `/invocations` and `/tokenize` that the pinned
  vLLM version leaves unauthenticated. [vLLM 0.34.0 security](https://docs.vllm.ai/en/v0.34.0/usage/security/)
- `make gpu-key` sends the key sealed to the host for the gateway and `ra-gpu`'s authenticated health probe.
  The box's own health and metrics probes use the loopback listener. See the [GPU setup](../setup/gpu-model.md).
- **Privacy:** vLLM's request logging is off by default and stays off (never add `--enable-log-requests`), so
  no prompt or reply text reaches the journal. Usage stats are off (`VLLM_NO_USAGE_STATS=1`, `DO_NOT_TRACK=1`),
  and `HF_HUB_OFFLINE=1` keeps vLLM from calling Hugging Face at start.

### Settings

`scripts/gpu-model/settings.env` holds the defaults (installed as `/etc/gpu-model/settings.env`, replaced on
each setup). Overrides go in `/etc/gpu-model/settings.local.env` on the box, which setup never touches; then
`sudo systemctl restart gpu-model-vllm`. Bash and Python both read the files (`KEY=value`, shell quoting).

- `MODEL` (`Intel/Qwen3.6-27B-int4-AutoRound`): the one setting that picks the model. It needs a manifest in
  `scripts/gpu-model/models/` and a setup run.
- `SERVED_MODEL_NAME` (`qwen3.6-27b`): the `model` name clients send. Stays the same when `MODEL` changes. It
  must equal the `model` of the gateway's `local-qwen` alias (`host/gateway/models.json`), else every request
  gets 404 "model does not exist"; `tests/test_gpu_model.py` checks the two match.
- `MODEL_PORT` (8000) is Nginx's port. Rerun setup after changing it and keep it in step with Terraform's
  `gpu_model_port`. `GPU_MEMORY_UTILIZATION` (0.92), `MAX_NUM_SEQS` (4), `EXTRA_VLLM_ARGS` (empty) tune vLLM.
- `KV_CACHE_DTYPE` (`fp8`: half the cache per token, so twice the context; `auto` = the model's 16 bits),
  `MAX_MODEL_LEN` (45056; change it together with `context_window` in `host/gateway/models.json`), `FALLBACK_MAX_MODEL_LEN` (28672: the length for the `auto` fallback, see "KV cache
  plan" above).
- `IDLE_STOP_MINUTES` (10), `DAILY_CAP_HOURS` (4), `STARTUP_GRACE_MINUTES` (10) and
  `LOAD_MAX_MINUTES` (30) control self-shutdown. Set `CAP_TIMEZONE` in
  `/etc/gpu-model/settings.local.env` on the GPU box to use a local time zone in benchmark reports.
- `NVIDIA_DRIVER_BRANCH` (`580-server-open`), `NVIDIA_DRIVER_MIN_MAJOR` (580).

The defaults fit the L4 with the numbers from the first live start: 32,768 tokens with a 16-bit cache needed
2.34 GiB of KV cache with 2.13 GiB free, so vLLM refused to start and crash-looped. vLLM refuses to start if
`MAX_MODEL_LEN` is more than the KV cache holds; the benchmark shows what fits, then raise or lower
`MAX_MODEL_LEN` in `settings.local.env`.

### Self-shutdown

`gpu-model-idle.timer` runs `gpu_idle.py` every minute from boot, as root, on the box. It needs neither the
host nor AWS permissions, so a crashed or stopped host can't leave the GPU running. It powers off
(`systemctl poweroff` with EC2 shutdown behaviour **stop**) in two cases:

- **Idle:** no model request for `IDLE_STOP_MINUTES` (counted from boot or the last request), after the
  first `STARTUP_GRACE_MINUTES` since boot.
- **Daily cap:** the box has run `DAILY_CAP_HOURS` in the past 24 hours, including during startup.
  `/var/lib/gpu-model/idle-state.json` keeps recent runs across stop/start. Previous runs end at the last
  timer observation. On upgrade, any saved calendar-day total is carried over as estimated runtime.

**Loading isn't idle:** until vLLM first answers after boot (model load, a slow first start, a crash loop),
the box counts as busy, for at most `LOAD_MAX_MINUTES` after boot. A slow first boot or a benchmark that waits
for vLLM isn't powered off as idle. A vLLM that never answers is powered off `IDLE_STOP_MINUTES` after that cap
(reason `not_healthy`). The daily cap applies all the time.

`0` turns a rule off. A missing or bad value falls back to the default, never to "off".

**How "no requests" is decided:** from vLLM's own metrics at `http://127.0.0.1:18000/metrics`. A
request counts if `vllm:num_requests_running` + `vllm:num_requests_waiting` is above 0 (in flight now), or if
`vllm:request_success_total`, `vllm:prompt_tokens_total` or `vllm:generation_tokens_total` went up since the
last check (a request started or ended in between, even a short one). Counters lower than last time mean vLLM
restarted, and are compared with zero. `/health`, `/metrics` and `/v1/models` don't move these counters, so
health checks don't keep the box awake. The gateway must not health-check with real completions. When vLLM
doesn't answer after it was up once (crashed), there is no request, so a broken server still powers off.

Also kept awake: `gpu-model-setup` or `gpu-model-benchmark` running, or an open SSM session (a forgotten
session keeps it up until the daily cap). Each power-off is one line in `/var/log/gpu-model/power.jsonl`
(UTC time, reason `idle`, `not_healthy` or `daily_cap`, minutes idle, hours in the past 24 h, uptime)
and in the journal (`push.sh <id> logs idle`). On the host, `ra-gpu` traces starts, stops and waits ([Wake and stop](gpu-model.md#wake-and-stop-ra-gpu)).

To allow more runtime, set `DAILY_CAP_HOURS` in `settings.local.env` before reaching the cap.
The timer reads it at each check.

### Benchmark

After setup, ideally right after a fresh start of the box:

```bash
scripts/gpu-model/push.sh i-0123456789abcdef0 benchmark   # about 10-15 min, in the background
scripts/gpu-model/push.sh i-0123456789abcdef0 report      # the report, plain words
```

`benchmark.py` (root on the box, stdlib only) reports:

- **Cold start:** boot to vLLM's "Application startup complete", from this boot's journal, with weight load
  and engine warm-up times from vLLM's log. EC2's own start before the OS boots isn't visible from inside;
  the wake tool will measure the whole wait.
- **Context that fits:** vLLM's "KV cache size: N tokens" for the KV cache type vLLM runs with (and the
  `kv_plan.py` fallback reason, if it fell back), then for the other one (`auto` vs `fp8`): vLLM restarts with a
  temporary `/run/gpu-model/override.env` and back (an `auto` run also gets at most `FALLBACK_MAX_MODEL_LEN`,
  since a 16-bit cache holds about half the tokens). fp8 is skipped, with the reason, when the box can't run it
  (no prebuilt kernels, or a failed fp8 start). `--no-kv-compare` skips the second run.
- **Speed:** one 25,000-token prompt (`--prompt-tokens`; synthetic words behind a random prefix, so no cache
  helps), measured with a streamed `/v1/completions`: prompt processing tokens/s (prompt tokens / time to the
  first token) and generation tokens/s (256 tokens, `--gen-tokens`). Then the same prompt again, which shows
  what the prefix cache saves when the same instructions start every turn.
- **Memory:** GPU memory in use (nvidia-smi; vLLM reserves `GPU_MEMORY_UTILIZATION` up front), weights size,
  box RAM.
- **Attention:** hybrid or standard, from the model's `config.json`.

Output: `/var/lib/gpu-model/benchmark.txt` and `.json`, written every time. When vLLM doesn't start, the wait
ends as soon as it exits or restarts (systemd's restart counter), and the report says so with vLLM's own error
lines from the journal (vLLM logs no request text). The benchmark sends only synthetic text.

### Updating vLLM or the model

- **vLLM:** `scripts/gpu-model/pins.py lock 0.35.0` (uses `uv` from `.venv`; `make dev`; it also re-pins
  FlashInfer's prebuilt kernels for the new `flashinfer-python`, `pins.py kernels` alone), check the release
  notes for the model's architecture and quantization, commit, then `push.sh <id> setup`. Dependabot
  opens security updates for this lock, never version bumps: vLLM and the model are upgraded together.
- **Model:** `scripts/gpu-model/pins.py model <org>/<name> [revision] --vllm-arg=--language-model-only ...`
  writes the manifest (full commit sha, sha256 of every file; Hugging Face's LFS hashes for weights, small
  files downloaded and hashed). Set `MODEL` in `settings.env` (or `settings.local.env` to try it on the box
  first), run setup, then the benchmark. The old model's files stay in `/opt/gpu-model/models/` until removed
  by hand (80 GB disk: room for about two models of this size).
- **Swap to a Qwen3.x 30B-A3B MoE later:** the same two steps, with that model's 4-bit build and its flags.
  Nothing else names the model; clients keep using `SERVED_MODEL_NAME`.

### Not verified (no GPU here)

Checked from source and Hugging Face only, never run on an L4: that vLLM 0.34.0 loads this AutoRound build
with Marlin on the L4 (Ada, sm89), the fp8 context estimate above, that FlashInfer uses the prebuilt
`flashinfer-jit-cache` kernels for the FP8 KV cache of this hybrid model without `nvcc` (if not, `kv_plan.py`
falls back after one failed start), the `ubuntu-drivers` package names for the 580 branch, the vLLM log lines the benchmark parses, and the
SSM chunk size `push.sh` uses (16,000 characters).

### Cost

Nothing here bills by itself. While the box runs: about $0.81/h (g6.xlarge on-demand, us-west-2) plus its
public IPv4 address. Each setup run downloads ~18 GB (vLLM wheels + weights) at no AWS charge for inbound
traffic. The daily cap bounds a forgotten box to about $3.20 a day.
