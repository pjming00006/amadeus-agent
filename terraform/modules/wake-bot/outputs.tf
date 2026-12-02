output "url" {
  description = "Function URL base (append telegram or shortcut)."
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

output "activity_bucket" {
  description = "S3 bucket of the owner's activity log (Lambda half; the host reads it with `activity`)."
  value       = aws_s3_bucket.activity.id
}

output "function_name" {
  value = aws_lambda_function.bot.function_name
}
