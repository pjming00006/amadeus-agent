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
sudo ra-gpu status          # state, uptime, hours and cost in the past 24 h
sudo ra-gpu start --wait    # $0.805/h from now on; waits until vLLM answers (up to 8 min)
sudo ra-gpu stop
```

The box stops after 10 idle minutes, 4 hours of runtime in the past 24 hours by default, or when the host powers off.
The runtime quota in `/settings limits` applies to the next GPU start.
`/host` in Telegram shows its state and rolling runtime. A chat on the `local` agent (with the self-hosted `local-qwen` alias)
gets a short "🧠 Local model warming up" notice while the box starts; if it doesn't start, the message goes to
the fallback agent with one line saying why ([local-provider.md](../architecture/local-provider.md)).

From the laptop (the host counts runs it observes, and the box tracks its own runtime):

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

### Update an existing GPU box

To keep the current benchmark report time zone, copy the effective `CAP_TIMEZONE` to
`/etc/gpu-model/settings.local.env` on the GPU box before running setup. Use the existing local override if
present, or copy the value from `/etc/gpu-model/settings.env`. The new default is UTC.

Deploy the host first so `ra-gpu` can authenticate its health probe. Start the box and run
`scripts/gpu-model/push.sh <instance id> setup` from the updated laptop checkout. Setup installs the proxy and
restarts vLLM. The installed key is reused. Run `make gpu-key` if the host has yet to receive that key.

### When vLLM doesn't come up

From the laptop, with the box running:

```bash
scripts/gpu-model/push.sh <instance id> status          # health, KV cache type + length, fallback reason
scripts/gpu-model/push.sh <instance id> logs            # vLLM's journal, last 200 lines
scripts/gpu-model/push.sh <instance id> logs setup 50   # or: benchmark, idle
```

The defaults (fp8 KV cache, `MAX_MODEL_LEN` 45056) need FlashInfer's prebuilt kernels, which setup installs. If
fp8 can't run, vLLM starts with the 16-bit cache and 28,672 tokens instead and `status` says why
([GPU model server](../architecture/gpu-model-server.md#server-and-api-key)). Overrides go in
`/etc/gpu-model/settings.local.env` on the box; keep it empty unless something needs one.

### Live checks (once, after turning it on)

1. For a new box, start it from the laptop, finish setup, then run `make gpu-key`. The host needs the key
   before `ra-gpu start --wait` can report healthy. Check `make gateway-status` for `vllm_api_key`.
2. With the box running, use its private IP and model port from the Terraform output. On the host, run the
   following without a key. It must print `401` or `403`.

   ```bash
   curl --noproxy '*' -sS -m 5 -o /dev/null -w '%{http_code}\n' -X POST "http://$GPU_BOX_IP:$GPU_BOX_PORT/invocations"
   ```

3. Check that `sudo ra-gpu status` and `/host` show healthy. Make one real request through `local-qwen` to
   check the authenticated route and its trace. After the last request, check that the local health probes
   leave the idle timer free to stop the box.
4. From a stopped box, run `sudo ra-gpu start --wait`. It should report healthy once the model loads.
5. Run `sudo ra-gpu stop`. After EC2 stops the box, check the state and rolling hours with `sudo ra-gpu status`.
6. Start it again, then `/sleep` the host: within a minute or two the box is stopped too (`make gpu-status`
   from the laptop, or `sudo ra-gpu status` after the next wake). `activity --source gpu`
   shows the stop asked at power-off.

### Turn it off

Set `gpu_model_enabled = false` and `make apply` (laptop). This **destroys** the box and its disk (the
driver, vLLM and the weights on it), the role, security group, the optional second subnet, the host's
`/remote-agent/gpu-model/host` parameter and the budget. Nothing bills afterwards. Just stopping it (above)
keeps the disk for $6.40/month.
