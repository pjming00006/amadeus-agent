# Phone-side wake button and Telegram front end: a Lambda with a public Function
# URL that can start, stop and describe one EC2 instance, and queue chat
# messages for the host (chat.tf). Callers authenticate with secrets stored
# in SSM (see src/handler.py), so the URL being public only exposes a 401.
# Costs nothing while idle.

data "archive_file" "bot" {
  type        = "zip"
  output_path = "${path.root}/.build/${var.name}.zip"

  dynamic "source" {
    for_each = merge(
      { for name in fileset("${path.module}/src", "**") : name => "${path.module}/src/${name}"
      if !startswith(name, "__pycache__/") },
      {
        "chat/__init__.py"           = "${path.module}/../../../host/lib/chat/__init__.py"
        "chat/chat_delivery.py"      = "${path.module}/../../../host/lib/chat/chat_delivery.py"
        "chat/telegram_failures.py"  = "${path.module}/../../../host/lib/chat/telegram_failures.py"
        "peer_keyboard.py"           = "${path.module}/../../../host/lib/peer_keyboard.py"
        "task_preferences.py"        = "${path.module}/../../../host/lib/task_preferences.py"
        "ra_common/__init__.py"      = "${path.module}/../../../host/rootlib/ra_common/__init__.py"
        "ra_common/owner_tz.py"      = "${path.module}/../../../host/rootlib/ra_common/owner_tz.py"
        "ra_common/text.py"          = "${path.module}/../../../host/rootlib/ra_common/text.py"
        "ra_common/user_settings.py" = "${path.module}/../../../host/rootlib/ra_common/user_settings.py"
        "destinations.py"            = "${path.module}/../../../host/rootlib/ra_common/destinations.py"
        "grants.py"                  = "${path.module}/../../../host/rootlib/ra_common/grants.py"
      },
    )
    content {
      filename = source.key
      content  = file(source.value)
    }
  }
}

resource "aws_cloudwatch_log_group" "bot" {
  name              = "/aws/lambda/${var.name}"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "bot" {
  function_name    = var.name
  description      = "Wake/status/sleep for the agent host from Telegram or an iOS Shortcut"
  role             = aws_iam_role.bot.arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "handler.handler"
  filename         = data.archive_file.bot.output_path
  source_code_hash = data.archive_file.bot.output_base64sha256
  memory_size      = 128
  # Covers the async follow-up: waits for "running" (up to 3 min) plus boot time.
  timeout = 300
  # The Function URL is public (callers authenticate in src/handler.py), so cap how many copies a flood of
  # requests can run at once: it bounds the bill and keeps the rest of the account's concurrency free.
  # Over the cap, the URL answers 429 (Telegram and GitHub retry), async invokes wait in Lambda's queue.
  # -1 = no reservation (shares the account's unreserved pool).
  reserved_concurrent_executions = var.reserved_concurrency == null ? -1 : var.reserved_concurrency

  environment {
    variables = {
      INSTANCE_ID             = var.instance_id
      SECRETS_PREFIX          = "/${var.name}/secrets"
      ALLOWED_USER_IDS        = join(",", var.telegram_user_ids)
      OPEN_URL                = var.open_url
      HOST_LABEL              = var.host_label
      IDLE_STOP_MINUTES       = tostring(var.idle_stop_minutes)
      CHAT_QUEUE_URL          = aws_sqs_queue.chat.url
      TASK_GROUP              = aws_scheduler_schedule_group.tasks.name
      SCHEDULER_ROLE          = aws_iam_role.scheduler.arn
      TIMEZONE                = var.timezone
      MAX_TASKS               = tostring(var.max_tasks)
      SETTINGS_COUNT_DOCUMENT = aws_ssm_document.settings_count.name
      DEV_JOB_DEFAULTS        = jsonencode(var.dev_job_defaults)
      HOSTED_BUDGET_DEFAULTS  = jsonencode(var.hosted_budget_defaults)
      DEPLOY_PROJECT          = try(var.deploy.project, "")
      DEPLOY_PARAMETERS       = try(var.deploy.parameter_prefix, "")
      DEPLOY_REPO             = try(var.deploy.github_repo, "")
      # Read by the Lambda itself (iam.tf) to look up main for the /deploy buttons.
      GITHUB_TOKEN_PARAMETER = try(var.deploy.github_token_parameter, "")
      # Whose provider.sh restarts the agent, for the overview's restart forecast (src/restarts.py).
      AGENT_PROVIDER = var.agent_provider
      # The host's account names, for older task pins (src/task_settings.py ACCOUNTS).
      ACCOUNTS = var.accounts
      # New private repos (src/repo_create.py): whose, and where waiting requests are kept (iam.tf).
      GITHUB_OWNER        = var.github_owner
      REPO_PROPOSALS_PATH = local.repo_proposals_path
      # The owner's activity log (activity.tf, src/activity.py).
      ACTIVITY_BUCKET = aws_s3_bucket.activity.id
      # Repos whose GitHub webhook may queue a PR conflict rescan (src/github_webhook.py).
      GITHUB_WEBHOOK_REPOS = join(",", var.github_webhook_repos)
      # The GPU model box (modules/gpu-model), started/stopped only on ra-gpu's root-signed request (src/gpu.py).
      GPU_INSTANCE_ID               = var.gpu_instance_id == null ? "" : var.gpu_instance_id
      GPU_RUNTIME_DEFAULT_PARAMETER = var.gpu_instance_id == null ? "" : "${var.host_parameter_prefix}/gpu-model/runtime-default"
      GPU_RUNTIME_PARAMETER         = var.gpu_instance_id == null ? "" : "${var.host_parameter_prefix}/gpu-model/runtime-cap"
      GPU_RUNTIME_DEFAULT           = tostring(var.gpu_runtime_default)
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.bot.name
  }

  depends_on = [aws_iam_role_policy.bot]
}

# The follow-up message is best-effort; don't retry it.
resource "aws_lambda_function_event_invoke_config" "bot" {
  function_name          = aws_lambda_function.bot.function_name
  maximum_retry_attempts = 0
}

resource "aws_lambda_function_url" "bot" {
  function_name      = aws_lambda_function.bot.function_name
  authorization_type = "NONE"
}

# Public Function URLs need both permissions.
resource "aws_lambda_permission" "url" {
  statement_id           = "PublicFunctionUrl"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.bot.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "url_invoke" {
  statement_id             = "PublicFunctionUrlInvoke"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.bot.function_name
  principal                = "*"
  invoked_via_function_url = true
}
