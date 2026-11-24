output "project_name" {
  description = "CodeBuild project the wake bot starts for /deploy."
  value       = aws_codebuild_project.deploy.name
}

output "parameter_prefix" {
  description = "SSM path of the deployer: secrets/github-deploy-key, prod-tfvars, last-sha."
  value       = "/${var.name}"
}

output "permissions_boundary_arn" {
  description = "Boundary every prod IAM role must carry (set telegram_deploy = true in envs/prod)."
  value       = aws_iam_policy.boundary.arn
}
