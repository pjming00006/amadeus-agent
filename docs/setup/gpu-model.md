Part of the setup and usage guides. Index: [README](../../README.md).

## GPU model box (on-demand, off by default)

An optional g6.xlarge (NVIDIA L4) for a self-hosted model, created **stopped**. Off by default: no GPU
resources and no cost. How it fits and what it costs: [GPU model box](../architecture/gpu-model.md).
What runs on it: [GPU model server](../architecture/gpu-model-server.md); how the host wakes and stops it:
[Wake and stop](../architecture/gpu-model.md#wake-and-stop-ra-gpu).

### Turn it on (laptop)

The laptop has no global `aws` or `terraform`: the commands below use the repo's `.venv` (`make dev`) with your
profile from `.env`. Once per terminal:

```bash
export AWS_PROFILE=remote-agent AWS_PAGER=   # the profile name in .env
```

1. If Telegram deploys are on, let them read the box's budget first (once):
   `make apply ENV=deployer`.
2. Check the instance type is offered in the host's zone (read-only):

   ```bash
   .venv/bin/aws --region us-west-2 ec2 describe-instance-type-offerings --location-type availability-zone \
     --filters Name=instance-type,Values=g6.xlarge --query 'InstanceTypeOfferings[].Location'
   .venv/bin/aws --region us-west-2 ec2 describe-subnets --filters Name=tag:Name,Values=remote-agent-public \
     --query 'Subnets[].AvailabilityZone'
   ```

   If the host's zone isn't in the first list, set `gpu_model_availability_zone` to one that is.
3. Check the vCPU quota. New accounts get 0 vCPUs for "Running On-Demand G and VT instances" (quota code
   `L-DB2E81BA`), and a g6.xlarge needs 4, so EC2 refuses to start the box until it's raised:

   ```bash
   make gpu-quota   # the applied quota (none yet = 0) and any increase requests
   ```

   If it's below 4, ask for 4 (free; AWS usually answers within a day, sometimes after a support case):

   ```bash
   .venv/bin/aws --region us-west-2 service-quotas request-service-quota-increase \
     --service-code ec2 --quota-code L-DB2E81BA --desired-value 4
   ```

   Then `make gpu-quota` again until the request says `APPROVED` (or `CASE_CLOSED`) and the quota is 4. Only
   then go on: the first apply starts the box once.
4. In `terraform/envs/prod/terraform.tfvars`:

   ```hcl
   gpu_model_enabled = true
   alert_email       = "you@example.com"   # the GPU budget alert ($60/month by default)
   ```

5. `make plan`, then `make apply`. Terraform launches the box and stops it right away (a minute or two of
   running, about 3¢). It doesn't restart the agent or touch the host.

Check: `.venv/bin/terraform -chdir=terraform/envs/prod output gpu_model` shows the instance id, private IP and
model port, and `make gpu-status` shows `stopped`. The budget's confirmation email doesn't need a click.

### Start, check and stop

From the host (the agent runs these too; root signs the request the wake bot needs):

```bash
sudo ra-gpu status          # stopped / starting / running / healthy, uptime, today's hours and cost
sudo ra-gpu start --wait    # $0.805/h from now on; waits until vLLM answers (up to 8 min)
sudo ra-gpu stop
```

The box also stops itself after 10 idle minutes or 4 hours a day, and when the host powers off. `/host` in
Telegram shows its state and today's hours. A chat on the `local` agent (with the self-hosted `local-qwen` alias)
gets a short "🧠 Local model warming up" notice while the box starts; if it doesn't start, the message goes to
the fallback agent with one line saying why ([local-provider.md](../architecture/local-provider.md)).

From the laptop (bypasses the host; not counted in today's hours unless the host sees it running):

```bash
make gpu-status   # EC2 state, type, last start
make gpu-start    # $0.805/h from now on
make gpu-stop
```

Admin shell on the box (no SSH; the Session Manager plugin is in `.venv/bin` too, hence the `PATH`):
`PATH="$PWD/.venv/bin:$PATH" .venv/bin/aws --region us-west-2 ssm start-session --target <instance id>` (the id
from `make gpu-status`).

### Give the gateway the key

vLLM's API key is made on the box by its setup (`/etc/gpu-model/api-key`). Once setup finished, with the box
running:

```bash
make gpu-key
```

It copies the key to the host's model gateway as `vllm_api_key` (root-only there; rewrites the gateway's config
and its drop-in with the box's address, and restarts it; no deploy needed after it). The key
never prints, never reaches the laptop and never crosses SSM in the clear: the host and the box agree on a key
(Diffie-Hellman, the same sealed path as `make gateway-secret`), the box seals it, and only public values and the
sealed blob travel through SSM. Run it again after a new key (`/etc/gpu-model/api-key` deleted and setup rerun).

### When vLLM doesn't come up

From the laptop, with the box running:

```bash
scripts/gpu-model/push.sh <instance id> status          # health, KV cache type + length, fallback reason
scripts/gpu-model/push.sh <instance id> logs            # vLLM's journal, last 200 lines
scripts/gpu-model/push.sh <instance id> logs setup 50   # or: benchmark, idle
```

The defaults (fp8 KV cache, `MAX_MODEL_LEN` 53248) need FlashInfer's prebuilt kernels, which setup installs. If
fp8 can't run, vLLM starts with the 16-bit cache and 28,672 tokens instead and `status` says why
([GPU model server](../architecture/gpu-model-server.md#server-and-api-key)). Overrides go in
`/etc/gpu-model/settings.local.env` on the box; keep it empty unless something needs one.

### Live checks (once, after turning it on)

Nothing here could be tried against the real box before it shipped. After the first `/deploy` with the box on:

1. `sudo ra-gpu status` on the host: `State: stopped` and today's hours.
2. `sudo ra-gpu start --wait`: progress lines, then `healthy after …` (note the time: the "about 3 minutes" in
   the notice is a guess until then).
3. `make gpu-key`, then `make gateway-status`: `vllm_api_key` set.
4. `/host` in Telegram: the `GPU box: healthy · up …` line.
5. `sudo ra-gpu stop`, then a minute later `sudo ra-gpu status`: `stopped`, and today's hours no longer marked
   "about" (EC2 gave the stop time).
6. Start it again, then `/sleep` the host: within a minute or two the box is stopped too (`make gpu-status`
   from the laptop, or `sudo ra-gpu status` after the next wake). `activity --source gpu`
   shows the stop asked at power-off.

### Turn it off

Set `gpu_model_enabled = false` and `make apply` (laptop). This **destroys** the box and its disk (the
driver, vLLM and the weights on it), the role, security group, the optional second subnet, the host's
`/remote-agent/gpu-model/host` parameter and the budget. Nothing bills afterwards. Just stopping it (above)
keeps the disk for $6.40/month.
