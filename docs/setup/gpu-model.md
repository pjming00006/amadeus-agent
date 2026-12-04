Part of the setup and usage guides. Index: [README](../../README.md).

## GPU model box (on-demand, off by default)

An optional g6.xlarge (NVIDIA L4) for a self-hosted model, created **stopped**. Off by default: no GPU
resources and no cost. How it fits and what it costs: [GPU model box](../architecture/gpu-model.md).
This change only creates the machine; the model server, the gateway and the wake tool come later.

### Turn it on (laptop)

1. If Telegram deploys are on, let them read the box's budget first (once):
   `make apply ENV=deployer`.
2. Check the instance type is offered in the host's zone (read-only):

   ```bash
   aws ec2 describe-instance-type-offerings --region us-west-2 --location-type availability-zone \
     --filters Name=instance-type,Values=g6.xlarge --query 'InstanceTypeOfferings[].Location'
   aws ec2 describe-subnets --filters Name=tag:Name,Values=remote-agent-public \
     --query 'Subnets[].AvailabilityZone'
   ```

   If the host's zone isn't in the first list, set `gpu_model_availability_zone` to one that is.
3. In `terraform/envs/prod/terraform.tfvars`:

   ```hcl
   gpu_model_enabled = true
   alert_email       = "you@example.com"   # the GPU budget alert ($60/month by default)
   ```

4. `make plan`, then `make apply`. Terraform launches the box and stops it right away (a minute or two of
   running, about 3¢). It doesn't restart the agent or touch the host.

Check: `terraform -chdir=terraform/envs/prod output gpu_model` shows the instance id, private IP and model
port. The budget's confirmation email doesn't need a click.

### Start and stop by hand (until the wake tool exists)

```bash
aws ec2 start-instances --instance-ids <id>   # $0.805/h from now on
aws ec2 stop-instances  --instance-ids <id>
```

Admin shell: `aws ssm start-session --target <id>` (no SSH).

### Turn it off

Set `gpu_model_enabled = false` and `make apply` (laptop). This **destroys** the box and its disk (the
driver, vLLM and the weights on it), the role, security group, the optional second subnet, the host's
`/remote-agent/gpu-model/host` parameter and the budget. Nothing bills afterwards. Just stopping it (above)
keeps the disk for $6.40/month.
