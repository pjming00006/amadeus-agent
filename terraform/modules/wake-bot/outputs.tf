output "url" {
  description = "Function URL base (append telegram, shortcut or github)."
  value       = aws_lambda_function_url.bot.function_url
}

output "secrets_prefix" {
  description = "SSM path holding the bot's secrets."
  value       = "/${var.name}/secrets"
}

output "bot_token_parameter" {
  description = "SSM name of the Telegram bot token, the one wake-bot secret the host reads (agent-host extra_readable_parameters)."
  value       = local.bot_token_parameter
}

output "host_telegram_access" {
  description = "Telegram access applied to the host instance role."
  value       = var.host_telegram_access
  depends_on  = [aws_iam_role_policy.host_chat]
}

output "activity_bucket" {
  description = "S3 bucket of the owner's activity log (Lambda half; the host reads it with `activity`)."
  value       = aws_s3_bucket.activity.id
}

output "function_name" {
  value = aws_lambda_function.bot.function_name
}

output "github_webhook_repos" {
  description = "Repos whose GitHub webhook the bot accepts (comma-separated; make github-webhook checks REPO against it)."
  value       = join(",", var.github_webhook_repos)
}
