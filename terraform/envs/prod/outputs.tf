output "instance_id" {
  value = module.agent_host.instance_id
}

output "data_snapshot_policy_id" {
  description = "DLM policy for the daily data volume snapshots (README: Data volume snapshots)."
  value       = module.agent_host.data_snapshot_policy_id
}

output "region" {
  value = var.region
}

output "host_artifact" {
  value = module.agent_host.host_artifact
}

output "wake_url" {
  description = "Wake bot Function URL base."
  value       = module.wake_bot.url
}

output "wake_secrets_prefix" {
  value = module.wake_bot.secrets_prefix
}

output "wake_github_webhook_repos" {
  description = "Repos whose GitHub webhook the wake bot accepts (make github-webhook)."
  value       = module.wake_bot.github_webhook_repos
}

output "wake_function_name" {
  value = module.wake_bot.function_name
}

output "deploy_parameter_prefix" {
  description = "SSM path of the Telegram deployer (envs/deployer): GitHub key, tfvars copy, last deployed commit."
  value       = "/${var.name}-deploy"
}

output "host_secrets_prefix" {
  description = "SSM path for secrets the host reads itself (e.g. the dev jobs' GitHub PR token)."
  value       = "/${var.name}/secrets"
}
