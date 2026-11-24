output "instance_id" {
  value = module.agent_host.instance_id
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

output "wake_function_name" {
  value = module.wake_bot.function_name
}
