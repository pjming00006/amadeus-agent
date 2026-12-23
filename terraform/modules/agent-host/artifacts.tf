# The host/ directory is zipped and uploaded to S3. Its S3 URI and the agent
# config go into SSM parameters; the instance reads both on boot and on
# `agentctl update`. Changing host code or config therefore never replaces
# the instance.

resource "aws_s3_bucket" "artifacts" {
  bucket_prefix = "${var.name}-artifacts-"
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

data "archive_file" "host" {
  type        = "zip"
  source_dir  = var.host_source_dir
  output_path = "${path.root}/.build/host.zip"
}

resource "aws_s3_object" "host" {
  bucket = aws_s3_bucket.artifacts.id
  key    = "host/host-${data.archive_file.host.output_md5}.zip"
  source = data.archive_file.host.output_path
  etag   = data.archive_file.host.output_md5
}

resource "aws_ssm_parameter" "host_artifact" {
  name  = "/${var.name}/host/artifact"
  type  = "String"
  value = "s3://${aws_s3_bucket.artifacts.id}/${aws_s3_object.host.key}"
}

resource "aws_ssm_parameter" "config" {
  name = "/${var.name}/config"
  type = "String"
  value = jsonencode({
    provider               = var.agent_provider
    settings               = merge(var.agent_settings, length(var.host_tools) > 0 ? { host_tools = var.host_tools } : {})
    github_owner           = var.github_owner
    github_webhook_repos   = var.github_webhook_repos
    host_telegram_access   = var.host_telegram_access
    idle_stop_minutes      = var.idle_stop_minutes
    task_idle_stop_minutes = var.task_idle_stop_minutes
  })
}
