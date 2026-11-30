# Daily EBS snapshots of the persistent data volume (/srv/agent: home, logins, workspaces, memory)
# by AWS Data Lifecycle Manager. DLM targets the volume by its Backup tag (main.tf), keeps the
# newest var.data_snapshot_keep snapshots and copies the volume's tags (Project, ...) onto them.
# Snapshots are incremental: ~$0.05/GB-month of changed blocks, well under $1/mo for this volume.
#
# Laptop-only (`make apply`): the DLM role is new (Telegram deploys can't create roles) and
# creating or changing the policy passes that role to DLM, which the deployer can't do either.
# Telegram deploys only read both (dlm read in modules/deployer/iam.tf). Restore: README,
# "Data volume snapshots".
#
# The role deliberately has no permissions boundary: the deployer may edit only roles that carry
# it, so this one stays laptop-only, and the boundary (which caps the host role) needs no EC2
# snapshot rights. The host's instance role gets nothing here.

locals {
  snapshots   = var.data_snapshot_keep > 0
  backup_tags = { Backup = "${var.name}-data-daily" } # unique in a shared account: DLM matches tags account-wide
}

data "aws_iam_policy_document" "assume_dlm" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["dlm.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "dlm" {
  count              = local.snapshots ? 1 : 0
  name               = "${var.name}-dlm"
  description        = "Data Lifecycle Manager: daily snapshots of the ${var.name} data volume"
  assume_role_policy = data.aws_iam_policy_document.assume_dlm.json
}

# AWS's own policy for DLM's default role: create/delete snapshots and tag them.
resource "aws_iam_role_policy_attachment" "dlm" {
  count      = local.snapshots ? 1 : 0
  role       = aws_iam_role.dlm[0].name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSDataLifecycleManagerServiceRole"
}

resource "aws_dlm_lifecycle_policy" "data" {
  count              = local.snapshots ? 1 : 0
  description        = "${var.name} data volume daily keep ${var.data_snapshot_keep}" # DLM allows only [0-9A-Za-z _-]
  execution_role_arn = aws_iam_role.dlm[0].arn
  state              = "ENABLED"

  policy_details {
    resource_types = ["VOLUME"]
    target_tags    = local.backup_tags

    schedule {
      name      = "daily"
      copy_tags = true

      create_rule {
        interval      = 24
        interval_unit = "HOURS"
        times         = [var.data_snapshot_time_utc]
      }

      retain_rule {
        count = var.data_snapshot_keep
      }

      tags_to_add = {
        SnapshotCreator = "dlm"
      }
    }
  }
}
