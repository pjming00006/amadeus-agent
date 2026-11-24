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

  # agent-tasks asks the bot to create/list/cancel tasks. The bot only ever
  # creates them disabled; enabling needs a Confirm tap in Telegram.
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
}

resource "aws_iam_role_policy" "host_chat" {
  name   = "${var.name}-chat"
  role   = var.host_role_name
  policy = data.aws_iam_policy_document.host_chat.json
}
