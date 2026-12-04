output "instance_id" {
  description = "The GPU box's instance id."
  value       = aws_instance.box.id
}

output "instance_arn" {
  value = aws_instance.box.arn
}

output "private_ip" {
  description = "Private IPv4 (kept across stop/start); the host reaches the model server here."
  value       = aws_instance.box.private_ip
}

output "model_port" {
  value = var.model_port
}

output "availability_zone" {
  value = aws_instance.box.availability_zone
}

output "host_config_parameter" {
  description = "SSM parameter with instance_id, private_ip, model_port and region for the host."
  value       = aws_ssm_parameter.host_config.name
}

output "budget_name" {
  value = aws_budgets_budget.box.name
}
