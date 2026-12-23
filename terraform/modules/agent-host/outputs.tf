output "instance_id" {
  description = "EC2 instance ID (used by make start/stop/ssh)."
  value       = aws_instance.host.id
}

output "role_name" {
  description = "IAM role of the host instance."
  value       = aws_iam_role.host.name
}

output "data_volume_id" {
  value = aws_ebs_volume.data.id
}

output "artifacts_bucket" {
  value = aws_s3_bucket.artifacts.id
}

output "host_artifact" {
  description = "S3 URI of the current host/ bundle."
  value       = "s3://${aws_s3_bucket.artifacts.id}/${aws_s3_object.host.key}"
}

output "host_tools" {
  description = "Tool bundles listed in the host configuration."
  value       = try(jsondecode(aws_ssm_parameter.config.value).settings.host_tools, [])
  sensitive   = true
}

output "data_snapshot_policy_id" {
  description = "DLM policy that snapshots the data volume daily (null when data_snapshot_keep = 0)."
  value       = one(aws_dlm_lifecycle_policy.data[*].id)
}

# Network, for other machines in the same VPC (modules/gpu-model).
output "vpc_id" {
  value = aws_vpc.this.id
}

output "vpc_cidr" {
  value = aws_vpc.this.cidr_block
}

output "public_subnet_id" {
  value = aws_subnet.public.id
}

output "public_subnet_az" {
  value = aws_subnet.public.availability_zone
}

output "public_route_table_id" {
  value = aws_route_table.public.id
}

output "security_group_id" {
  description = "The host's security group (sources of inbound rules on other machines)."
  value       = aws_security_group.host.id
}
