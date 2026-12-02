output "url" {
  description = "Function URL base (append telegram or shortcut)."
  value       = aws_lambda_function_url.bot.function_url
}

output "secrets_prefix" {
  description = "SSM path holding the bot's secrets."
  value       = "/${var.name}/secrets"
}

output "activity_bucket" {
  description = "S3 bucket of the owner's activity log (Lambda half; the host reads it with `activity`)."
  value       = aws_s3_bucket.activity.id
}

output "function_name" {
  value = aws_lambda_function.bot.function_name
}
