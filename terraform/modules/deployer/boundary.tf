# Permissions boundary for every IAM role in the prod stack (host, wake bot,
# scheduler). It caps what those roles can ever do, whatever policies a
# Telegram deploy puts on them: the deployer may only edit roles that carry
# this boundary, and can't remove or change it.
#
# Exception: the DLM snapshot role (modules/agent-host/snapshots.tf) has no boundary on purpose,
# so the deployer can't edit it at all and this boundary never needs EC2 snapshot rights.
#
# It lists what the prod roles use today. If a new feature needs another
# action, add it here and apply envs/deployer from the laptop first.
# Size: ~5.8k of IAM's 6,144-character policy limit; keep additions small.

data "aws_iam_policy_document" "boundary" {
  # The SSM agent on the host (AmazonSSMManagedInstanceCore) and parameter reads.
  # Scoped command and parameter writes are granted separately below.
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
      "s3:GetObject", "s3:GetEncryptionConfiguration", "s3:ListBucket",
      "kms:Decrypt", "kms:CreateGrant",
      "sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes", "sqs:GetQueueUrl",
      "lambda:InvokeFunction",
      "scheduler:CreateSchedule", "scheduler:GetSchedule", "scheduler:UpdateSchedule",
      "scheduler:DeleteSchedule", "scheduler:ListSchedules",
      "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents",
      "logs:DescribeLogStreams", "logs:GetLogEvents", "logs:FilterLogEvents",
      "ec2:DescribeInstances",
      "ce:GetCostAndUsage", "ce:GetCostForecast",
    ]
    resources = ["*"]
  }

  # Separate authorizations for the fixed SSM document and its project-tagged targets.
  statement {
    actions   = ["ssm:SendCommand"]
    resources = ["arn:aws:ssm:*:${local.account}:document/${var.project}-wake-settings-count"]
    condition {
      test     = "ArnEquals"
      variable = "aws:PrincipalArn"
      values   = [local.bot_role_arn]
    }
  }

  statement {
    actions   = ["ssm:SendCommand"]
    resources = ["arn:aws:ec2:*:${local.account}:instance/*"]
    condition {
      test     = "ArnEquals"
      variable = "aws:PrincipalArn"
      values   = [local.bot_role_arn]
    }
    condition {
      test     = "StringEquals"
      variable = "ssm:resourceTag/Project"
      values   = [var.project]
    }
  }

  # The wake bot keeps the agent's waiting new-repo requests (ra-repo) in its own SSM path.
  statement {
    sid       = "WakeBotRepoProposals"
    actions   = ["ssm:PutParameter", "ssm:DeleteParameter"]
    resources = ["arn:aws:ssm:*:${local.account}:parameter/${var.project}-wake/repo-proposals/*"]
  }

  statement {
    actions   = ["ssm:PutParameter"]
    resources = ["arn:aws:ssm:*:${local.account}:parameter/${var.project}/gpu-model/runtime-cap"]
    condition {
      test     = "ArnEquals"
      variable = "aws:PrincipalArn"
      values   = [local.bot_role_arn]
    }
  }

  # The activity log (modules/wake-bot/activity.tf): only the bot adds events or stores settings and CI completions. No other prod role may put
  # objects anywhere, so a deploy can't let the host write (forge) the owner's activity.
  statement {
    sid     = "BotRecordsActivity"
    actions = ["s3:PutObject"]
    resources = [
      "arn:aws:s3:::${var.project}-wake-activity-${local.account}/events/*",
      "arn:aws:s3:::${var.project}-wake-activity-${local.account}/task-settings/*",
      "arn:aws:s3:::${var.project}-wake-activity-${local.account}/user-settings/*",
      "arn:aws:s3:::${var.project}-wake-activity-${local.account}/ci-completions/*",
    ]

    condition {
      test     = "ArnEquals"
      variable = "aws:PrincipalArn"
      values   = [local.bot_role_arn]
    }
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

  # StartBuild can override the build steps, source, image and role for one
  # build, which would run arbitrary code as the deploy role. The bot role
  # comes from the repo (a deploy can edit its policy and code), so these caps
  # live here, where deploys can't change them:
  # - only the wake bot may start builds, not the host or the scheduler;
  statement {
    sid       = "OnlyTheBotStartsDeploys"
    effect    = "Deny"
    actions   = ["codebuild:*"]
    resources = ["*"]

    condition {
      test     = "ArnNotEquals"
      variable = "aws:PrincipalArn"
      values   = [local.bot_role_arn]
    }
  }

  # - and only with the per-build variables (SHA, NOW, CHAT_ID);
  statement {
    sid       = "OnlyPerBuildVariables"
    effect    = "Deny"
    actions   = ["codebuild:StartBuild"]
    resources = ["*"]

    condition {
      test     = "ForAnyValue:StringNotEquals"
      variable = "codebuild:environment.environmentVariables.name"
      values   = ["SHA", "NOW", "CHAT_ID"]
    }
  }

  # - and no other override (a Null check is the only test these keys support).
  dynamic "statement" {
    for_each = local.forbidden_build_overrides
    content {
      effect    = "Deny"
      actions   = ["codebuild:StartBuild"]
      resources = ["*"]

      condition {
        test     = "Null"
        variable = "codebuild:${statement.value}"
        values   = ["false"]
      }
    }
  }
}

locals {
  bot_role_arn = "arn:aws:iam::${local.account}:role/${var.project}-wake"
  forbidden_build_overrides = [
    "source", "source.buildspec", "source.location", "source.auth.type", "source.auth.resource",
    "secondarySources", "serviceRole", "encryptionKey",
    "environment.image", "environment.type", "environment.computeType", "environment.privilegedMode",
    "environment.fleet.fleetArn", "environment.certificate", "environment.registryCredential",
    "artifacts", "secondaryArtifacts", "cache", "logsConfig",
  ]
}

resource "aws_iam_policy" "boundary" {
  name        = "${var.project}-boundary"
  description = "Upper limit for the ${var.project} prod roles (see terraform/modules/deployer/boundary.tf)"
  policy      = data.aws_iam_policy_document.boundary.json
}
