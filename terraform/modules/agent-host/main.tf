data "aws_ssm_parameter" "ubuntu_ami" {
  name = "/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id"
}

# Persistent data: agent home dir (agent logins, git keys, workspaces).
# Lives independently of the instance so a rebuild keeps your logins.
resource "aws_ebs_volume" "data" {
  availability_zone = aws_subnet.public.availability_zone
  size              = var.data_volume_gb
  type              = "gp3"
  encrypted         = true

  # Backup: the tag the daily DLM snapshot policy targets (snapshots.tf).
  tags = merge({ Name = "${var.name}-data" }, local.backup_tags)

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_instance" "host" {
  ami                    = data.aws_ssm_parameter.ubuntu_ami.value
  instance_type          = var.instance_type
  subnet_id              = aws_subnet.public.id
  vpc_security_group_ids = [aws_security_group.host.id]
  iam_instance_profile   = aws_iam_instance_profile.host.name

  # Idle auto-stop powers off from inside the OS; that must stop, not terminate.
  instance_initiated_shutdown_behavior = "stop"

  user_data = templatefile("${path.module}/templates/cloud-init.yaml.tftpl", {
    name           = var.name
    region         = data.aws_region.current.region
    data_volume_id = aws_ebs_volume.data.id
  })

  # "unlimited": when CPU credits run out the box keeps full speed and bills
  # the surplus (~$0.04/vCPU-hour). "standard" throttled it to the 20%
  # baseline after long dev-job validate runs, slowing every chat turn.
  credit_specification {
    cpu_credits = "unlimited"
  }

  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  root_block_device {
    volume_size           = var.root_volume_gb
    volume_type           = "gp3"
    encrypted             = true
    delete_on_termination = true

    # default_tags don't reach volumes created inline with an instance.
    tags = merge(var.tags, { Name = "${var.name}-root" })
  }

  tags = { Name = var.name }

  lifecycle {
    # New AMIs and cloud-init edits shouldn't silently rebuild the box.
    # Rebuild deliberately with `terraform apply -replace=...`.
    ignore_changes = [ami, user_data]
  }
}

resource "aws_volume_attachment" "data" {
  device_name = "/dev/sdf"
  volume_id   = aws_ebs_volume.data.id
  instance_id = aws_instance.host.id
}
