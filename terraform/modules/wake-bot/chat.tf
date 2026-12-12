# Telegram chat: the Lambda queues non-command messages here; the chat bridge on
# the host (host/lib/chat/telegram_bridge.py) long-polls the queue, runs the agent and
# replies. Messages sent while the host is stopped wait in the queue (and wake it).

resource "aws_sqs_queue" "chat" {
  name                       = "${var.name}-chat"
  sqs_managed_sse_enabled    = true
  message_retention_seconds  = 86400
  receive_wait_time_seconds  = 20
  visibility_timeout_seconds = 60
}

# What the bridge needs to know; it reads this from the host's own SSM path.
resource "aws_ssm_parameter" "chat_config" {
  name = "${var.host_parameter_prefix}/chat"
  type = "String"
  value = jsonencode({
    queue_url           = aws_sqs_queue.chat.url
    bot_token_parameter = local.bot_token_parameter
    telegram_user_ids   = var.telegram_user_ids
    function_name       = var.name
    timezone            = var.timezone
    github_owner        = var.github_owner
    activity_bucket     = aws_s3_bucket.activity.id
  })
}

data "aws_iam_policy_document" "host_chat" {
  statement {
    sid       = "ConsumeChatQueue"
    effect    = var.host_telegram_access ? "Allow" : "Deny"
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
    resources = [aws_sqs_queue.chat.arn]
  }

  # agent-tasks asks the bot to create/list/cancel tasks. The bot creates them
  # disabled; enabling needs a Confirm tap in Telegram. Exception: bounded one-time
  # follow-ups (5 waiting, 10/day, <= 7 days), enabled at once with an FYI + Cancel.
  statement {
    sid       = "RequestTasks"
    effect    = var.host_telegram_access ? "Allow" : "Deny"
    actions   = ["lambda:InvokeFunction"]
    resources = [local.function_arn]
  }

  # Only the bot token; the webhook and Shortcut secrets stay Lambda-only.
  dynamic "statement" {
    for_each = var.host_telegram_access ? [1] : []
    content {
      sid       = "ReadBotToken"
      actions   = ["ssm:GetParameter"]
      resources = ["arn:aws:ssm:${local.region}:${local.account}:parameter${local.bot_token_parameter}"]
    }
  }

  # An explicit deny also overrides AmazonSSMManagedInstanceCore and the host's own parameter grants.
  dynamic "statement" {
    for_each = var.host_telegram_access ? [] : [1]
    content {
      sid     = "DenyHostTelegramParameters"
      effect  = "Deny"
      actions = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath", "ssm:GetParameterHistory"]
      resources = [
        "arn:aws:ssm:${local.region}:${local.account}:parameter${local.bot_token_parameter}",
        "arn:aws:ssm:${local.region}:${local.account}:parameter${aws_ssm_parameter.chat_config.name}",
      ]
    }
  }

  # Recursive reads must be denied at the parent path as well as at the parameter.
  dynamic "statement" {
    for_each = var.host_telegram_access ? [] : [1]
    content {
      sid       = "DenyRecursiveHostParameterRead"
      effect    = "Deny"
      actions   = ["ssm:GetParametersByPath"]
      resources = ["arn:aws:ssm:${local.region}:${local.account}:parameter${var.host_parameter_prefix}"]
    }
  }

  # AmazonSSMManagedInstanceCore (on the host role for SSM) allows ssm:GetParameter(s) on every
  # parameter in the account. The host role's DenyOtherParameters (agent-host/iam.tf) already blocks
  # everything outside /<host>/* and the bot token; this named Deny stays as defense in depth. With the
  # webhook secret the host could forge the owner's Telegram taps; with the approval key it could approve
  # its own emails to anyone (ra-email); with the GitHub admin token it could create, change or delete any
  # of the owner's repos (ra-repo); with the GitHub webhook secret it could fake GitHub events (only PR rescans,
  # but still). List a new Lambda-only secret here too.
  statement {
    sid     = "DenyLambdaOnlySecrets"
    effect  = "Deny"
    actions = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath", "ssm:GetParameterHistory"]
    resources = concat(
      [for s in local.lambda_only_secrets : "arn:aws:ssm:${local.region}:${local.account}:parameter/${var.name}/secrets/${s}"],
      ["arn:aws:ssm:${local.region}:${local.account}:parameter/${var.name}/secrets",
      "arn:aws:ssm:${local.region}:${local.account}:parameter/${var.name}"],
    )
  }

  # Schedules are written only by the Lambda: when one fires, the Lambda runs the task stored in it
  # (tasks.fired), so a host-written schedule would skip Confirm and root's signature. The host role has no
  # scheduler permissions at all; this keeps it that way.
  statement {
    sid    = "DenyChangingTaskSchedules"
    effect = "Deny"
    actions = ["scheduler:CreateSchedule", "scheduler:UpdateSchedule", "scheduler:DeleteSchedule",
    "scheduler:TagResource", "scheduler:UntagResource"]
    resources = ["arn:aws:scheduler:${local.region}:${local.account}:schedule/${aws_scheduler_schedule_group.tasks.name}/*"]
  }

  # Recurring to-do target inputs carry a private credential for Scheduler's firing timestamp.
  statement {
    sid       = "DenyReadingTaskSchedules"
    effect    = "Deny"
    actions   = ["scheduler:GetSchedule"]
    resources = ["arn:aws:scheduler:${local.region}:${local.account}:schedule/${aws_scheduler_schedule_group.tasks.name}/*"]
  }

  # New-repo requests are written only by the Lambda: a host-written one would skip its checks.
  # (The host role has no parameter writes and the boundary allows none; this keeps it that way.)
  statement {
    sid       = "DenyWritingRepoProposals"
    effect    = "Deny"
    actions   = ["ssm:PutParameter", "ssm:DeleteParameter", "ssm:DeleteParameters", "ssm:LabelParameterVersion"]
    resources = local.repo_proposals_arns
  }
}

locals {
  bot_token_parameter = "/${var.name}/secrets/telegram-bot-token"
  lambda_only_secrets = ["telegram-webhook-secret", "wake-token", "email-approval-key", "github-repo-admin-token",
  "github-webhook-secret"]
}

resource "aws_iam_role_policy" "host_chat" {
  name   = "${var.name}-chat"
  role   = var.host_role_name
  policy = data.aws_iam_policy_document.host_chat.json
}
