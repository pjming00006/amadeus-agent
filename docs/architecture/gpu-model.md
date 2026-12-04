Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

## GPU model box (on-demand, off by default)

An optional, normally stopped GPU instance for a self-hosted open-weight model. It is layer 1 of three:
the model server on this box, a model gateway on the host (later), and an agent provider that talks to the
gateway (later). This page covers the infrastructure only (`terraform/modules/gpu-model`).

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
  group; all outbound. No SSH: admin access is SSM Session Manager.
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
instance (`gpu_instance_id` in `modules/wake-bot`, inside the existing boundary's Project-tag rule). The
request path comes with the wake tool (a later change): a root-owned `ra-gpu` asks the Lambda with a request
root signs (the `ra-turn sign` pattern, approval key the agent can't read), so only root-owned tooling can
make the Lambda start the box. Until then nothing calls it; the owner can start it with
`aws ec2 start-instances` from the laptop.

### Cost

| Item | Rate | Bills when |
|---|---|---|
| g6.xlarge on-demand | $0.805/h | running |
| Public IPv4 | $0.005/h | running |
| 80 GB gp3 | $0.08/GB-month = $6.40/month | the box exists (running or stopped) |
| gp3 throughput above 125 MB/s | $0.04 per MB/s-month (250 MB/s = +$5/month) | the box exists |
| AWS Budgets (one budget) | free | — |

Left running all month: about $590. Off (`gpu_model_enabled = false`): $0.
