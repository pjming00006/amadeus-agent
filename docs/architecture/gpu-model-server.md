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
  gw["host: model gateway<br/>(later PR)"] -->|"HTTP :8000, Bearer key<br/>(security group: host only)"| vllm
  subgraph box["GPU box (g6.xlarge, Ubuntu 24.04)"]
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
  a per-token KV cache: about 64 KiB per token at 16 bits, 32 KiB with an FP8 cache. With ~3 GiB left for
  the cache (estimate: 22.5 GiB usable × 0.92 − 16.6 GiB weights − ~1.5 GiB activations and CUDA graphs), that
  is roughly 45K tokens at 16 bits or 90K with FP8 (estimate; the benchmark measures it).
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
`setup.sh` as the transient unit `gpu-model-setup` (journal: `journalctl -u gpu-model-setup`). Setup takes
about 15 to 30 minutes, mostly the 17.7 GiB download. A fresh driver needs a reboot: setup schedules it
(`shutdown -r +1`), and vLLM starts after the reboot. Running setup again is safe: the venv is rebuilt only
when the lock changes, the model only when its manifest changes.

What setup does, in order: settings to `/etc/gpu-model/`, apt packages (`python3-venv`, `python3-dev`,
`build-essential` for Triton's kernel builds, `ubuntu-drivers-common`), driver, the `vllm` system user,
scripts to `/opt/gpu-model/bin/`, the API key, the vLLM venv, the model, the systemd units.

### Server and API key

- `gpu-model-vllm.service` starts at boot as the `vllm` user (`ProtectSystem=strict`, `ProtectHome`,
  `NoNewPrivileges`; writes only `/var/lib/gpu-model/vllm` for caches). `vllm-serve.sh` runs `vllm serve`
  on `0.0.0.0:MODEL_PORT`. The security group (Terraform) lets only the host in.
- **API key:** 32 random bytes in `/etc/gpu-model/api-key` (root, 0600), made once by setup. systemd hands it
  to the service with `LoadCredential`, and it reaches vLLM as `VLLM_API_KEY`, never on a command line.
  Every `/v1/*` call needs `Authorization: Bearer <key>`. `make gpu-key` (laptop) hands it to the host's gateway
  sealed ([GPU model box setup](../setup/gpu-model.md#give-the-gateway-the-key)).
- **No auth on purpose:** `/health` (200 once the model is loaded) and `/metrics` (Prometheus). They show no
  request content.
- **Privacy:** vLLM's request logging is off by default and stays off (never add `--enable-log-requests`), so
  no prompt or reply text reaches the journal. Usage stats are off (`VLLM_NO_USAGE_STATS=1`, `DO_NOT_TRACK=1`),
  and `HF_HUB_OFFLINE=1` keeps vLLM from calling Hugging Face at start.

### Settings

`scripts/gpu-model/settings.env` holds the defaults (installed as `/etc/gpu-model/settings.env`, replaced on
each setup). Overrides go in `/etc/gpu-model/settings.local.env` on the box, which setup never touches; then
`sudo systemctl restart gpu-model-vllm`. Bash and Python both read the files (`KEY=value`, shell quoting).

- `MODEL` (`Intel/Qwen3.6-27B-int4-AutoRound`): the one setting that picks the model. It needs a manifest in
  `scripts/gpu-model/models/` and a setup run.
- `SERVED_MODEL_NAME` (`local-qwen`): the `model` name clients send. Stays the same when `MODEL` changes.
- `MODEL_PORT` (8000), `MAX_MODEL_LEN` (32768), `GPU_MEMORY_UTILIZATION` (0.92), `KV_CACHE_DTYPE` (`auto`;
  `fp8` halves the cache per token), `MAX_NUM_SEQS` (4), `EXTRA_VLLM_ARGS` (empty).
- `IDLE_STOP_MINUTES` (10), `DAILY_CAP_HOURS` (4), `CAP_TIMEZONE` (`America/Los_Angeles`),
  `STARTUP_GRACE_MINUTES` (10): self-shutdown, below.
- `NVIDIA_DRIVER_BRANCH` (`580-server-open`), `NVIDIA_DRIVER_MIN_MAJOR` (580).

`MAX_MODEL_LEN` starts at 32K so vLLM surely starts. Raise it once the benchmark shows what fits (vLLM
refuses to start if `MAX_MODEL_LEN` is more than the KV cache holds).

### Self-shutdown

`gpu-model-idle.timer` runs `gpu_idle.py` every minute from boot, as root, on the box. It needs neither the
host nor AWS permissions, so a crashed or stopped host can't leave the GPU running. It powers off
(`systemctl poweroff`; the instance's shutdown behaviour must be **stop**) when, after the first
`STARTUP_GRACE_MINUTES` since boot:

- **Idle:** no model request for `IDLE_STOP_MINUTES` (counted from boot or the last request), or
- **Daily cap:** the box has run `DAILY_CAP_HOURS` today, busy or not. The day starts at midnight in
  `CAP_TIMEZONE`. Run time is summed over every start that day in `/var/lib/gpu-model/idle-state.json`, which
  survives stop/start.

`0` turns a rule off. A missing or bad value falls back to the default, never to "off".

**How "no requests" is decided:** from vLLM's own metrics at `http://127.0.0.1:MODEL_PORT/metrics`. A
request counts if `vllm:num_requests_running` + `vllm:num_requests_waiting` is above 0 (in flight now), or if
`vllm:request_success_total`, `vllm:prompt_tokens_total` or `vllm:generation_tokens_total` went up since the
last check (a request started or ended in between, even a short one). Counters lower than last time mean vLLM
restarted, and are compared with zero. `/health`, `/metrics` and `/v1/models` don't move these counters, so
health checks don't keep the box awake. The gateway must not health-check with real completions. When vLLM
doesn't answer (loading, crashed), there is no request, so a broken server still powers off.

Also kept awake: `gpu-model-setup` or `gpu-model-benchmark` running, or an open SSM session (a forgotten
session keeps it up until the daily cap). Each power-off is one line in `/var/log/gpu-model/power.jsonl`
(UTC time, reason `idle` or `daily_cap`, minutes idle, hours today, uptime; no request content) and in the
journal (`journalctl -u gpu-model-idle`). On the host, `ra-gpu` traces starts, stops and waits ([Wake and stop](gpu-model.md#wake-and-stop-ra-gpu)).

To work past the cap on one day: within the startup grace, set `DAILY_CAP_HOURS` higher in
`settings.local.env` (it is read at every check).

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
- **Context that fits:** vLLM's "KV cache size: N tokens" for the configured KV cache type, then for the
  other one (`auto` vs `fp8`): vLLM restarts with a temporary `/run/gpu-model/override.env` and back.
  `--no-kv-compare` skips that.
- **Speed:** one 25,000-token prompt (`--prompt-tokens`; synthetic words behind a random prefix, so no cache
  helps), measured with a streamed `/v1/completions`: prompt processing tokens/s (prompt tokens / time to the
  first token) and generation tokens/s (256 tokens, `--gen-tokens`). Then the same prompt again, which shows
  what the prefix cache saves when the same instructions start every turn.
- **Memory:** GPU memory in use (nvidia-smi; vLLM reserves `GPU_MEMORY_UTILIZATION` up front), weights size,
  box RAM.
- **Attention:** hybrid or standard, from the model's `config.json`.

Output: `/var/lib/gpu-model/benchmark.txt` and `.json`. The benchmark sends only synthetic text.

### Updating vLLM or the model

- **vLLM:** `scripts/gpu-model/pins.py lock 0.35.0` (uses `uv` from `.venv`; `make dev`), check the release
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
with Marlin on the L4 (Ada, sm89), the memory estimates above, that the FP8 KV cache works for this hybrid
model, the `ubuntu-drivers` package names for the 580 branch, the vLLM log lines the benchmark parses, and the
SSM chunk size `push.sh` uses (16,000 characters).

### Cost

Nothing here bills by itself. While the box runs: about $0.81/h (g6.xlarge on-demand, us-west-2) plus its
public IPv4 address. Each setup run downloads ~18 GB (vLLM wheels + weights) at no AWS charge for inbound
traffic. The daily cap bounds a forgotten box to about $3.20 a day.
