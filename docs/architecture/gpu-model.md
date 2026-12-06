Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

## GPU model box (on-demand, off by default)

An optional, normally stopped GPU instance for a self-hosted open-weight model. It is layer 1 of three:
the model server on this box, a model gateway on the host ([model-gateway.md](model-gateway.md)), and an agent
provider that talks to the gateway ([local-provider.md](local-provider.md)). This page covers the infrastructure (`terraform/modules/gpu-model`)
and how the host wakes and stops the box (`ra-gpu`); what runs on it: [gpu-model-server.md](gpu-model-server.md).

**Off by default.** `gpu_model_enabled = false` (envs/prod) creates nothing: no instance, disk, role,
security group, subnet, parameter or budget. Turning it on is a laptop `make apply` (Telegram deploys can't
launch instances, create roles or open inbound ports).

**What exists when it's on:**

- **Instance:** one `g6.xlarge` (1 × NVIDIA L4 24 GB, 4 vCPU, 16 GiB) in the host's VPC. Instance type, AMI
  (default: Canonical Ubuntu 24.04 x86_64; the model server setup installs the driver) and disk are variables.
  `instance_initiated_shutdown_behavior = "stop"`, so the box's own idle power-off keeps the disk. IMDSv2 only,
  hop limit 1.
- **Created stopped.** EC2 can't launch an instance stopped, so Terraform launches it and an
  `aws_ec2_instance_state` resource stops it right after (a minute or two of running on the first apply
  only). That resource ignores later state changes: a deploy never stops a box that is in use, or starts one.
- **Disk:** 80 GB gp3 root volume, encrypted, 125 MB/s (`gpu_model_disk_throughput` raises it). It stays across
  stop/start (driver, vLLM and weights don't need downloading again).
- **Network:** the host's public subnet, or, with `gpu_model_availability_zone` set to another zone, a second
  public subnet there (`10.42.1.0/24`, same route table, free) for when the type isn't offered in the host's
  zone. Auto-assigned public IPv4 for outbound traffic only. No NAT gateway, load balancer or Elastic IP.
- **Security group:** inbound only the model port (`gpu_model_port`, default 8000) from the host's security
  group. The box's proxy checks the key on every path. vLLM listens on loopback. Admin access uses SSM.
- **Role:** `AmazonSSMManagedInstanceCore`, plus a Deny on reading any SSM parameter outside
  `/remote-agent/gpu-model/*` (the box runs third-party code; same cap as the host role). No KMS decrypt.
- **Host config:** the SSM parameter `/remote-agent/gpu-model/host` holds `instance_id`, `private_ip`,
  `model_port` and `region` (the host role already reads `/remote-agent/*`). A parameter of its own rather
  than a key in `/remote-agent/config`, so turning the box on doesn't restart the agent service.
- **Budget:** AWS Budgets `remote-agent-gpu-model-monthly`, default $60/month, emails `alert_email` at 50%
  and 100% actual and at a 100% forecast. Budgets can't filter by instance, so it counts the usage type
  `USW2-BoxUsage:g6.xlarge` (this type's hours in this region; in the shared account another team's g6.xlarge
  would count too). The disk isn't in it.

### Who can start it

The agent user on the host can use the instance role: the bridge, agent-tasks and the agent's own tools read
SSM and call the Lambda with it, and only the `ra-app-*` users are blocked from the metadata endpoint
([Security boundaries](security.md#7-security-boundaries)). So start/stop rights on the host role would let
any agent turn (or a prompt injection) start a $0.805/h machine. They are **not** on the host role.

Instead the wake bot Lambda, which already starts and stops the host, may also start and stop this one
instance (`gpu_instance_id` in `modules/wake-bot`, inside the existing boundary's Project-tag rule), and only on
a request root signed: the root-owned `ra-gpu` (below). The owner can still start it from the laptop with
`make gpu-start` ([setup guide](../setup/gpu-model.md)).

### Wake and stop (ra-gpu)

```mermaid
flowchart LR
  bridge["chat bridge<br/>(lib/chat/gpu_wake.py)"] -->|"sudo -n ra-gpu start --wait"| ragpu
  agent["agent turn / provider"] -->|"sudo ra-gpu status, start, stop"| ragpu
  stopunit["remote-agent-gpu-stop.service<br/>(ExecStop at power-off)"] -->|"ra-gpu stop --host-shutdown"| ragpu
  ragpu["ra-gpu (root)<br/>signs with approval.key"] -->|"invoke gpu_request (signed)"| lambda["wake-bot Lambda<br/>src/gpu.py"]
  lambda -->|"Describe/Start/StopInstances<br/>(this box only)"| box["GPU box"]
  ragpu -->|"GET /health with GPU key"| box
```

- **`sudo ra-gpu status [--json|--brief]`:** the box's state in the owner's words: `stopped`, `stopping`,
  `starting` (EC2 pending, or running without a healthy vLLM for up to 15 minutes after a start), `running`
  (running, vLLM still not answering after that), `healthy` (vLLM's `/health` answers 200). Plus uptime,
  running hours in the past 24 h against the 4 h cap and the estimated cost at $0.805/h. No box (the
  SSM parameter `/<name>/gpu-model/host` is missing): "not set up", and `--brief` prints nothing.
- **`sudo ra-gpu start [--wait] [--timeout MIN]`:** a stopped box is started; a pending or running one isn't
  touched. `--wait` polls `/health` every 10 s (EC2's state every minute, so a box that stops itself ends the
  wait early) for up to 8 minutes (`--timeout`, at most 30), with a progress line every 30 s. Refused: in a
  read-only turn (a failed job's investigation) or from a process detached from its turn (root signs no start
  for them: `ra_common/signed.py` `sign_gpu`), once the past 24 h reaches the runtime cap, after 12 starts in 24
  hours, and while the box is still stopping. A timeout doesn't stop the box (it stops itself when idle).
- **`sudo ra-gpu stop`:** stops it now. Always allowed.
- **The signed request:** `{"v", "action", "via", "exp", "nonce", "sig"}`, HMAC-SHA256 with the shared approval
  key (`/srv/agent/secrets/approval.key`, root only; the Lambda's copy is a SecureString the host role can't
  read) in its own domain `ra-gpu-request/v1`, valid 5 minutes. ra-gpu signs and invokes in one root process,
  so the agent never holds a signed request to replay. The Lambda (`{"gpu_request": ...}`, `src/gpu.py`)
  checks it before any EC2 call and acts only on `GPU_INSTANCE_ID` (empty when the box is off).
- **Runtime ledger:** EC2 only reports the latest start (`LaunchTime`) and, once stopped, when
  (`StateTransitionReason`). ra-gpu keeps the runs it saw in `/srv/agent/secrets/gpu-model/runs.json` (root
  only); `agentctl idle-check` runs `ra-gpu refresh` every 5 minutes while a run is open or its stop is still
  pending (`stop_pending`: last seen `stopping`; no AWS call otherwise), so a stop the box did itself is noted. A run without an EC2 stop time ends when it was last seen
  running and is shown as "about". A start and stop between two looks can only be counted by the box.
  The host clips observed runs to the trailing 24 h and uses the box's default 4 h cap.
- **Where it shows:** `/host` and `agentctl status` show `GPU box: stopped · past 24 h: 0.5 h of the 4 h daily cap
  · ~$0.40 at $0.805/h` from `sudo -n ra-gpu status --brief`.
- **Stop with the host:** [power.md](power.md) (`remote-agent-gpu-stop.service`).
- **Tracing and activity:** one root action event per run (`gpu.status`; `gpu.start` with `from_state`,
  `started`, `result`, `waited_s`; `gpu.stop` with `stop_requested`), metadata only, under the caller's
  `RA_TRACE_ID`. When `status` or `refresh` first sees a tracked run `stopped`, ra-gpu writes one `gpu.refresh`
  event and a system `gpu stop done` activity event under one new trace id, with `reason` `instance_shutdown`
  (EC2's guest-shutdown code: the box stopped itself, idle or cap, which EC2 can't tell apart) or `unknown`; a
  failed refresh writes `gpu.refresh` `error` `status_failed`. Activity log (source `gpu`): a start that changed
  something, a refused start, a stop asked (`started`), the observed stop (`done`), and the stop asked at
  power-off.

#### The local-model turn hook (contract for the provider)

A provider whose agent runs on the self-hosted model prints `local-model` in its `provider_features` (the word
isn't an `/agent` column). The `local` provider ([local-provider.md](local-provider.md)) prints it exactly while
its alias is self-hosted (`local-qwen`, from the gateway client file's `self_hosted` list; not `luna`). Then,
before every bridge turn of that agent (chat, scheduled task, follow-up, mail turn, job investigation: all go
through `telegram_bridge.run_agent`), `lib/chat/gpu_wake.py`:

1. It runs `sudo -n ra-gpu status --json`. Healthy or no box: the turn runs with `RA_GPU_READY=1`. No answer
   (no ra-gpu, an error): the turn runs without it, and the provider wakes the box itself (below).
2. Otherwise it sends the turn's chat one notice, `🧠 Local model warming up` / `About 3 minutes; the reply
   follows.`, and runs `sudo -n ra-gpu start --wait --timeout 8 --json`.
3. Healthy: the turn runs, with `RA_GPU_READY=1` in provider_chat's environment, so the provider doesn't wake it
   a second time. Not healthy: the provider isn't called; the bridge answers as provider_chat does when its
   model is down, `"unavailable": "the GPU box didn't start: <why>"` (turn outcome `error`, reason
   `unavailable`, the same as the provider's own fallback). The message goes to the configured `chat_fallback`
   with the one line from [local-provider.md](local-provider.md#fallback-when-the-model-is-unavailable), in
   chats, scheduled tasks, follow-ups and mail turns alike. The bridge writes the action `bridge.gpu_wake`
   (result, waited ms) either way.

Outside the bridge (dev jobs, Remote Control) there is no notice: provider_chat runs `sudo -n ra-gpu start
--wait` itself before it calls the gateway, unless `RA_GPU_READY=1` (one status call when already healthy). Its
failure says the same `the GPU box didn't start: …` and falls back the same way.

#### Idle-stop heads-up

The box stops itself after `IDLE_STOP_MINUTES` (10) without a model request, and a cold start takes 4-5 min.
So the chat bridge (`lib/chat/gpu_idle_notice.py`, on each poll, at most every 30 s) sends the owner's private
chat `🧠 Local model stops soon` / `Stops in: about 2 min (idle 10 min)` shortly before that:

- last request: the newest `model_call` event of a self-hosted alias in `/srv/agent/traces/models/` (the
  gateway's own record; refusals don't count, they never reached the box);
- lead time: `max(1, idle // 5)` minutes; idle is `agent_settings.gpu_idle_stop_minutes` (default 10, the box's
  default, a test keeps them equal; set it when the box's `settings.local.env` changes `IDLE_STOP_MINUTES`;
  `0` turns the heads-up off);
- once per idle period, and only when `sudo ra-gpu status` says `healthy` (a box stopped with `ra-gpu stop`
  gets nothing). Trace: one `bridge.gpu_idle_notice` action (`ok`, `error` send_failed, or `skipped`
  not_healthy) with the minutes and the state.

No "keep it on" button (it would need a new Lambda callback); a message to a local chat keeps it on. The daily
cap stop has no heads-up. A single model call longer than the lead time isn't seen until it ends (the gateway
writes the event then), so the heads-up could come during it; not seen in practice.

#### Not verified (no GPU or AWS here)

Run only against fakes: that `StateTransitionReason` carries a `(YYYY-MM-DD HH:MM:SS GMT)` time for an
OS-initiated stop (otherwise the run ends at the last look, marked "about"), that `systemctl is-system-running`
says `stopping` while the unit's `ExecStop` runs at power-off with the network still up, the async invoke from a
host that is shutting down, and the real cold start behind "about 3 minutes" (the box's benchmark measures boot
to vLLM ready, not EC2's own start).

### Cost

| Item | Rate | Bills when |
|---|---|---|
| g6.xlarge on-demand | $0.805/h | running |
| Public IPv4 | $0.005/h | running |
| 80 GB gp3 | $0.08/GB-month = $6.40/month | the box exists (running or stopped) |
| gp3 throughput above 125 MB/s | $0.04 per MB/s-month (250 MB/s = +$5/month) | the box exists |
| AWS Budgets (one budget) | free | — |

Left running all month: about $590. Off (`gpu_model_enabled = false`): $0.
