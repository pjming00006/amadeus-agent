# Permissions boundary for every IAM role in the prod stack (host, wake bot,
# scheduler). It caps what those roles can ever do, whatever policies a
# Telegram deploy puts on them: the deployer may only edit roles that carry
# this boundary, and can't remove or change it.
#
# It lists what the prod roles use today. If a new feature needs another
# action, add it here and apply envs/deployer from the laptop first.

data "aws_iam_policy_document" "boundary" {
  # The SSM agent on the host (AmazonSSMManagedInstanceCore) and parameter reads.
  # No SendCommand, StartSession or parameter writes.
  statement {
    sid = "SsmAgentAndParameters"
    actions = [
      "ssm:DescribeAssociation", "ssm:DescribeDocument", "ssm:GetDocument", "ssm:GetManifest",
      "ssm:GetDeployablePatchSnapshotForInstance", "ssm:ListAssociations", "ssm:ListInstanceAssociations",
      "ssm:PutComplianceItems", "ssm:PutConfigurePackageResult", "ssm:PutInventory",
      "ssm:UpdateAssociationStatus", "ssm:UpdateInstanceAssociationStatus", "ssm:UpdateInstanceInformation",
      "ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath",
      "ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel",
      "ssmmessages:OpenControlChannel", "ssmmessages:OpenDataChannel",
      "ec2messages:AcknowledgeMessage", "ec2messages:DeleteMessage", "ec2messages:FailMessage",
      "ec2messages:GetEndpoint", "ec2messages:GetMessages", "ec2messages:SendReply",
    ]
    resources = ["*"]
  }

  statement {
    sid = "ProjectRuntime"
    actions = [
      "s3:GetObject", "s3:GetEncryptionConfiguration",
      "kms:Decrypt", "kms:CreateGrant",
      "sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes", "sqs:GetQueueUrl",
      "lambda:InvokeFunction",
      "scheduler:CreateSchedule", "scheduler:GetSchedule", "scheduler:UpdateSchedule",
      "scheduler:DeleteSchedule", "scheduler:ListSchedules",
      "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents",
      "ec2:DescribeInstances",
    ]
    resources = ["*"]
  }

  # Power on/off: only this project's instances.
  statement {
    sid       = "PowerProjectInstances"
    actions   = ["ec2:StartInstances", "ec2:StopInstances"]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/Project"
      values   = [var.project]
    }
  }

  # The wake bot passes the scheduler role to EventBridge Scheduler.
  statement {
    sid       = "PassProjectRoles"
    actions   = ["iam:PassRole"]
    resources = ["arn:aws:iam::${local.account}:role/${var.project}-*"]
  }

  # The wake bot starts Telegram deploys.
  statement {
    sid       = "StartDeploys"
    actions   = ["codebuild:StartBuild"]
    resources = [aws_codebuild_project.deploy.arn]
  }
}

resource "aws_iam_policy" "boundary" {
  name        = "${var.project}-boundary"
  description = "Upper limit for the ${var.project} prod roles (see terraform/modules/deployer/boundary.tf)"
  policy      = data.aws_iam_policy_document.boundary.json
}
