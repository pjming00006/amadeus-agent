# The GPU model box (docs/architecture/gpu-model.md): one instance that is normally stopped. It runs the
# model server (vLLM) set up by a later change; this module only creates the machine, stopped.

data "aws_region" "current" {}
data "aws_caller_identity" "current" {}

data "aws_ssm_parameter" "ami" {
  count = var.ami_id == "" ? 1 : 0
  name  = var.ami_ssm_parameter
}

locals {
  box_name = "${var.name}-gpu-model"
  ami_id   = var.ami_id != "" ? var.ami_id : nonsensitive(data.aws_ssm_parameter.ami[0].value)
}

resource "aws_instance" "box" {
  ami                    = local.ami_id
  instance_type          = var.instance_type
  subnet_id              = local.subnet_id
  vpc_security_group_ids = [aws_security_group.box.id]
  iam_instance_profile   = aws_iam_instance_profile.box.name

  # Powering off from inside the OS (the model server's own idle stop) must stop, not terminate:
  # the disk with the driver, vLLM and the weights stays.
  instance_initiated_shutdown_behavior = "stop"

  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  root_block_device {
    volume_size           = var.disk_gb
    volume_type           = "gp3"
    throughput            = var.disk_throughput
    encrypted             = true
    delete_on_termination = true

    # default_tags don't reach volumes created inline with an instance.
    tags = merge(var.tags, { Name = "${local.box_name}-root" })
  }

  tags = { Name = local.box_name }

  lifecycle {
    # A new AMI or user_data must not rebuild the box (and throw away the weights on its disk).
    # Rebuild deliberately with `terraform apply -replace=...`.
    ignore_changes = [ami, user_data]
  }
}

# EC2 can't launch an instance in the stopped state, so Terraform launches it and this stops it right after
# (the box runs for a minute or two on the first apply only). After that the state belongs to the wake/idle
# tooling: ignore_changes keeps a later apply from stopping a box that is in use, or starting a stopped one.
resource "aws_ec2_instance_state" "box" {
  instance_id = aws_instance.box.id
  state       = "stopped"

  lifecycle {
    ignore_changes = [state]
  }
}
