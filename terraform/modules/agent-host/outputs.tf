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

output "data_snapshot_policy_id" {
  description = "DLM policy that snapshots the data volume daily (null when data_snapshot_keep = 0)."
  value       = one(aws_dlm_lifecycle_policy.data[*].id)
}
