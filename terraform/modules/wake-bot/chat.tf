# Telegram chat: the Lambda queues non-command messages here; the chat bridge on
# the host (host/lib/telegram_bridge.py) long-polls the queue, runs the agent and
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
    bot_token_parameter = "/${var.name}/secrets/telegram-bot-token"
    telegram_user_ids   = var.telegram_user_ids
    function_name       = var.name
    timezone            = var.timezone
  })
}

data "aws_iam_policy_document" "host_chat" {
  statement {
    sid       = "ConsumeChatQueue"
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
    resources = [aws_sqs_queue.chat.arn]
  }

  # agent-tasks asks the bot to create/list/cancel tasks. The bot creates them
  # disabled; enabling needs a Confirm tap in Telegram. Exception: bounded one-time
  # follow-ups (5 waiting, 10/day, <= 7 days), enabled at once with an FYI + Cancel.
  statement {
    sid       = "RequestTasks"
    actions   = ["lambda:InvokeFunction"]
    resources = [local.function_arn]
  }

  # Only the bot token; the webhook and Shortcut secrets stay Lambda-only.
  statement {
    sid       = "ReadBotToken"
    actions   = ["ssm:GetParameter"]
    resources = ["arn:aws:ssm:${local.region}:${local.account}:parameter/${var.name}/secrets/telegram-bot-token"]
  }

  # AmazonSSMManagedInstanceCore (on the host role for SSM) allows ssm:GetParameter(s) on every
  # parameter in the account, so "Lambda-only" needs an explicit Deny. With the webhook secret the
  # host could forge the owner's Telegram taps; with the approval key it could approve its own
  # emails to anyone (ra-email). Add any new Lambda-only secret here.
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
}

locals {
  lambda_only_secrets = ["telegram-webhook-secret", "wake-token", "email-approval-key"]
}

resource "aws_iam_role_policy" "host_chat" {
  name   = "${var.name}-chat"
  role   = var.host_role_name
  policy = data.aws_iam_policy_document.host_chat.json
}
