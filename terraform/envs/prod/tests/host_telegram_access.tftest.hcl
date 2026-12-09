# Offline IAM plan checks. The same wake bot stays provisioned in either mode.
mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_region" {
    defaults = { region = "us-west-2" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{}" }
  }
}

variables {
  name                  = "test-wake"
  instance_id           = "i-1234567890abcdef0"
  host_role_name        = "test-host"
  host_parameter_prefix = "/test"
}

run "legacy_role_keeps_telegram_access" {
  command = plan
  module {
    source = "../../modules/wake-bot"
  }

  assert {
    condition     = output.host_telegram_access
    error_message = "Telegram access defaults on for legacy hosts."
  }
  assert {
    condition     = length([for s in data.aws_iam_policy_document.host_chat.statement : s if s.sid == "ReadBotToken"]) == 1
    error_message = "Legacy hosts retain the bot token grant."
  }
}

run "disabled_host_role_denies_telegram" {
  command = plan
  module {
    source = "../../modules/wake-bot"
  }
  variables {
    host_telegram_access = false
  }

  assert {
    condition     = !output.host_telegram_access
    error_message = "The reported setting must match the role policy."
  }
  assert {
    condition = alltrue([
      for sid in ["ConsumeChatQueue", "RequestTasks", "DenyHostTelegramParameters", "DenyRecursiveHostParameterRead"] :
      length([for s in data.aws_iam_policy_document.host_chat.statement : s if s.sid == sid && s.effect == "Deny"]) == 1
    ])
    error_message = "Hosts with Telegram off must lose queue, invocation and parameter access."
  }
  assert {
    condition     = length([for s in data.aws_iam_policy_document.host_chat.statement : s if s.sid == "ReadBotToken"]) == 0
    error_message = "Hosts with Telegram off must lose their bot token grant."
  }
  assert {
    condition     = aws_lambda_function.bot.function_name == "test-wake"
    error_message = "The wake bot remains provisioned when its host loses access."
  }
}
