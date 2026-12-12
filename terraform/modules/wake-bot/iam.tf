data "aws_region" "current" {}
data "aws_caller_identity" "current" {}

locals {
  account      = data.aws_caller_identity.current.account_id
  region       = data.aws_region.current.region
  function_arn = "arn:aws:lambda:${local.region}:${local.account}:function:${var.name}"
  # Waiting new-repo requests (src/repo_create.py): plain String parameters only this function writes
  # (the host role is denied it explicitly, chat.tf). Standard parameters: free.
  repo_proposals_path = "/${var.name}/repo-proposals"
  repo_proposals_arns = [
    "arn:aws:ssm:${local.region}:${local.account}:parameter${local.repo_proposals_path}",
    "arn:aws:ssm:${local.region}:${local.account}:parameter${local.repo_proposals_path}/*",
  ]
  # The activity log (activity.tf). The deployer (modules/deployer) and its boundary use the same name.
  activity_bucket = "${var.name}-activity-${local.account}"
}

data "aws_iam_policy_document" "assume_lambda" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "bot" {
  name                 = var.name
  assume_role_policy   = data.aws_iam_policy_document.assume_lambda.json
  permissions_boundary = var.permissions_boundary
}

data "aws_iam_policy_document" "bot" {
  # The host, and the GPU model box when it exists. The box's power stays off the host role: the agent user can
  # use that role (docs/architecture/gpu-model.md "Who can start it").
  statement {
    sid       = "PowerThisInstanceOnly"
    actions   = ["ec2:StartInstances", "ec2:StopInstances"]
    resources = [for id in compact([var.instance_id, var.gpu_instance_id]) : "arn:aws:ec2:${local.region}:${local.account}:instance/${id}"]
  }

  # DescribeInstances has no resource-level permissions.
  statement {
    sid       = "DescribeInstances"
    actions   = ["ec2:DescribeInstances"]
    resources = ["*"]
  }

  # The instance's encrypted volumes use the AWS-managed EBS key; starting it needs a grant.
  statement {
    sid       = "StartEncryptedVolumes"
    actions   = ["kms:CreateGrant"]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ec2.${local.region}.amazonaws.com"]
    }

    condition {
      test     = "Bool"
      variable = "kms:GrantIsForAWSResource"
      values   = ["true"]
    }
  }

  statement {
    sid       = "ReadOwnSecrets"
    actions   = ["ssm:GetParameter"]
    resources = ["arn:aws:ssm:${local.region}:${local.account}:parameter/${var.name}/secrets/*"]
  }

  statement {
    sid       = "DecryptOwnSecureStrings"
    actions   = ["kms:Decrypt"]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.${local.region}.amazonaws.com"]
    }
  }

  # ra-repo's requests: store, read, list (housekeeping) and delete (single use) the waiting ones.
  # The admin token itself is under secrets/ (ReadOwnSecrets above).
  statement {
    sid       = "KeepRepoProposals"
    actions   = ["ssm:GetParameter", "ssm:GetParametersByPath", "ssm:PutParameter", "ssm:DeleteParameter"]
    resources = local.repo_proposals_arns
  }

  statement {
    sid     = "ReadHostCommitments"
    actions = ["ssm:SendCommand"]
    resources = [
      aws_ssm_document.settings_count.arn,
      "arn:aws:ec2:${local.region}:${local.account}:instance/${var.instance_id}",
    ]
  }

  dynamic "statement" {
    for_each = var.gpu_instance_id == null ? [] : [var.gpu_instance_id]
    content {
      sid       = "SetGpuBootCap"
      actions   = ["ssm:PutParameter"]
      resources = ["arn:aws:ssm:${local.region}:${local.account}:parameter${var.host_parameter_prefix}/gpu-model/runtime-cap"]
    }
  }

  dynamic "statement" {
    for_each = var.gpu_instance_id == null ? [] : [var.gpu_instance_id]
    content {
      sid       = "ReadGpuRuntimeDefault"
      actions   = ["ssm:GetParameter"]
      resources = ["arn:aws:ssm:${local.region}:${local.account}:parameter${var.host_parameter_prefix}/gpu-model/runtime-default"]
    }
  }

  # Task and user settings use compare-and-swap in a separate prefix of the existing bucket.
  statement {
    sid       = "Settings"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.activity.arn}/task-settings/*", "${aws_s3_bucket.activity.arn}/user-settings/*"]
  }

  statement {
    sid       = "FindSettings"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.activity.arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["task-settings/*", "user-settings/*"]
    }
  }

  # The activity log: add events (src/activity.py), nothing else (no reads, no deletes).
  statement {
    sid       = "RecordActivity"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.activity.arn}/events/*"]
  }

  statement {
    sid       = "StoreCiCompletions"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.activity.arn}/ci-completions/*"]
  }

  statement {
    sid       = "QueueChatMessages"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.chat.arn]
  }

  statement {
    sid = "ManageTaskSchedules"
    actions = [
      "scheduler:CreateSchedule", "scheduler:GetSchedule", "scheduler:UpdateSchedule",
      "scheduler:DeleteSchedule",
    ]
    resources = ["arn:aws:scheduler:${local.region}:${local.account}:schedule/${var.name}-tasks/*"]
  }

  # ListSchedules has no resource-level permissions; the code filters by group.
  statement {
    sid       = "ListTaskSchedules"
    actions   = ["scheduler:ListSchedules"]
    resources = ["*"]
  }

  statement {
    sid       = "PassSchedulerRole"
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.scheduler.arn]
  }

  # Async self-invoke that reports back once the host is up.
  statement {
    sid       = "InvokeSelf"
    actions   = ["lambda:InvokeFunction"]
    resources = [local.function_arn]
  }

  # Telegram /deploy: start the deployer's build and show the last deployed commit.
  dynamic "statement" {
    for_each = var.deploy == null ? [] : [var.deploy]
    content {
      sid       = "StartDeploys"
      actions   = ["codebuild:StartBuild"]
      resources = ["arn:aws:codebuild:${local.region}:${local.account}:project/${statement.value.project}"]
    }
  }

  dynamic "statement" {
    for_each = var.deploy == null ? [] : [var.deploy]
    content {
      sid       = "ReadLastDeploy"
      actions   = ["ssm:GetParameter"]
      resources = ["arn:aws:ssm:${local.region}:${local.account}:parameter${statement.value.parameter_prefix}/last-sha"]
    }
  }

  # /deploy buttons: read main's head and the compare list from GitHub with the
  # host's PR token. Just this one parameter; kms:Decrypt via SSM is above.
  dynamic "statement" {
    for_each = try(var.deploy.github_token_parameter, "") == "" ? [] : [var.deploy]
    content {
      sid       = "ReadGithubTokenForDeploy"
      actions   = ["ssm:GetParameter"]
      resources = ["arn:aws:ssm:${local.region}:${local.account}:parameter${statement.value.github_token_parameter}"]
    }
  }

  # Telegram /bill: the whole account's cost (Cost Explorer has no resource-level
  # permissions). Read-only; each call costs $0.01.
  statement {
    sid       = "ReadAccountCost"
    actions   = ["ce:GetCostAndUsage", "ce:GetCostForecast"]
    resources = ["*"]
  }

  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.bot.arn}:*"]
  }
}

resource "aws_iam_role_policy" "bot" {
  name   = var.name
  role   = aws_iam_role.bot.id
  policy = data.aws_iam_policy_document.bot.json
}
