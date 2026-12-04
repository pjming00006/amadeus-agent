Part of the setup and usage guides. Index: [README](../../README.md).

## Data volume snapshots

AWS Data Lifecycle Manager snapshots the persistent data volume (`/srv/agent`: home, logins, workspaces,
memory) once a day at 10:00 UTC and keeps the newest 7 (`data_snapshot_keep` in prod `terraform.tfvars`,
0 = off). It finds the volume by its `Backup = remote-agent-data-daily` tag; snapshots copy the volume's tags
(`Project`, ...) and get `SnapshotCreator = dlm`. Snapshots are incremental: ≈ $0.05/GB-month of changed
blocks, about $0.25–0.75/month here. The DLM role uses AWS's `AWSDataLifecycleManagerServiceRole` policy;
the host role gets no EC2 or DLM rights.

Turning it on, or changing it, is laptop-only (a Telegram `/deploy` can't create IAM roles or pass a role to DLM):

```bash
make apply ENV=deployer   # once: lets Telegram deploys read the DLM policy (refresh)
make plan                 # prod: + aws_iam_role.dlm, policy attachment, aws_dlm_lifecycle_policy.data,
                          #       ~ Backup tag on aws_ebs_volume.data (in place, nothing replaced)
make apply                # prod
.venv/bin/terraform -chdir=terraform/envs/prod output data_snapshot_policy_id
```

The raw commands below use the repo's `.venv` tools (the laptop has no global `aws` or `terraform`); once per
terminal: `export AWS_PROFILE=remote-agent AWS_PAGER=` (the profile name in `.env`).

Check after a day: `.venv/bin/aws --region us-west-2 ec2 describe-snapshots --owner-ids self --filters Name=tag:Backup,Values=remote-agent-data-daily --query 'Snapshots[].[SnapshotId,StartTime,State]' --output table`.

### Restore from a snapshot

**Get some files back** (host running, nothing else changes):

1. Pick a snapshot (command above) and note the data volume's AZ: `.venv/bin/aws --region us-west-2 ec2 describe-volumes --filters Name=tag:Backup,Values=remote-agent-data-daily --query 'Volumes[0].AvailabilityZone'`.
2. `.venv/bin/aws --region us-west-2 ec2 create-volume --snapshot-id snap-… --availability-zone <az> --volume-type gp3 --encrypted --tag-specifications 'ResourceType=volume,Tags=[{Key=Project,Value=remote-agent},{Key=Name,Value=remote-agent-restore}]'`
   (no `Backup` tag, so DLM ignores it).
3. `.venv/bin/aws --region us-west-2 ec2 attach-volume --volume-id vol-new --instance-id <instance_id> --device /dev/sdg`
4. `make shell`, then `lsblk` to find it (same `agent-data` label as the live one, so mount it by device):
   `sudo mkdir -p /mnt/restore && sudo mount -o ro /dev/nvme2n1 /mnt/restore`; copy what you need.
5. `sudo umount /mnt/restore`, then `.venv/bin/aws --region us-west-2 ec2 detach-volume --volume-id vol-new` and `.venv/bin/aws --region us-west-2 ec2 delete-volume --volume-id vol-new`.
   Detach it before any reboot: two `agent-data` labels make the boot mount ambiguous.

**Replace the whole volume** (the data volume is lost or broken):

1. `make stop`. Create the volume from the snapshot as above, in the instance's AZ, with the same tags as the
   old one (`Name=remote-agent-data`, `Backup=remote-agent-data-daily`, `Project=remote-agent`).
2. `.venv/bin/aws --region us-west-2 ec2 detach-volume --volume-id vol-old`, then `.venv/bin/aws --region us-west-2 ec2 attach-volume --volume-id vol-new --instance-id <id> --device /dev/sdf`.
3. Point Terraform at it (`prevent_destroy` blocks a replace), from the repo root:
   `.venv/bin/terraform -chdir=terraform/envs/prod state rm module.agent_host.aws_volume_attachment.data module.agent_host.aws_ebs_volume.data`,
   `.venv/bin/terraform -chdir=terraform/envs/prod import module.agent_host.aws_ebs_volume.data vol-new`,
   `.venv/bin/terraform -chdir=terraform/envs/prod import module.agent_host.aws_volume_attachment.data /dev/sdf:vol-new:<instance_id>`.
   `make plan` should then show no replacements.
4. `make start`. The fstab mounts `LABEL=agent-data`, so the restored volume mounts at `/srv/agent` as before.
   Keep the old volume until you're sure, then delete it.
