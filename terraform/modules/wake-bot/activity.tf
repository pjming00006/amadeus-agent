# The owner's activity log, Lambda half (src/activity.py; docs/ARCHITECTURE.md "Activity log"): one small
# JSON object per button tap or Telegram command under events/YYYY/MM/DD/. Only this function and the
# deployer's build write it; the host role may only list and read it (an explicit Deny on writes here, and the
# permissions boundary allows writes only to the bot), so the agent sees what the owner did but can't forge
# or erase it. Pennies: a few PUTs a day, tiny objects, expired after activity_retention_days.

resource "aws_s3_bucket" "activity" {
  bucket = local.activity_bucket

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_public_access_block" "activity" {
  bucket = aws_s3_bucket.activity.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "activity" {
  bucket = aws_s3_bucket.activity.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "activity" {
  bucket = aws_s3_bucket.activity.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "activity" {
  bucket = aws_s3_bucket.activity.id

  rule {
    id     = "expire-events"
    status = "Enabled"

    filter {
      prefix = "events/"
    }

    expiration {
      days = var.activity_retention_days
    }
  }

  rule {
    id     = "expire-ci-completions"
    status = "Enabled"

    filter {
      prefix = "ci-completions/"
    }

    expiration {
      days = 30
    }
  }
}

# The host: list and read events and CI completions. Writes are denied explicitly (the boundary denies them too).
data "aws_iam_policy_document" "host_activity" {
  statement {
    sid       = "ListActivity"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.activity.arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["events/*", "ci-completions/*", "user-settings/*"]
    }
  }

  statement {
    sid     = "ReadActivity"
    actions = ["s3:GetObject"]
    resources = [
      "${aws_s3_bucket.activity.arn}/events/*",
      "${aws_s3_bucket.activity.arn}/ci-completions/*",
      "${aws_s3_bucket.activity.arn}/user-settings/*",
    ]
  }

  statement {
    sid    = "DenyWritingActivity"
    effect = "Deny"
    actions = [
      "s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion", "s3:PutObjectAcl", "s3:PutObjectTagging",
      "s3:PutObjectRetention", "s3:PutObjectLegalHold", "s3:RestoreObject", "s3:PutLifecycleConfiguration",
      "s3:PutBucketPolicy", "s3:DeleteBucketPolicy", "s3:DeleteBucket",
    ]
    resources = [aws_s3_bucket.activity.arn, "${aws_s3_bucket.activity.arn}/*"]
  }
}

resource "aws_iam_role_policy" "host_activity" {
  name   = "${var.name}-activity"
  role   = var.host_role_name
  policy = data.aws_iam_policy_document.host_activity.json
}

# The host reads the same owner settings as the wake bot, regardless of its chat adapter.
resource "aws_ssm_parameter" "user_settings" {
  name = "${var.host_parameter_prefix}/user-settings"
  type = "String"
  value = jsonencode(merge({
    bucket                        = aws_s3_bucket.activity.id
    timezone                      = var.timezone
    tasks_max                     = var.max_tasks
    gpu_runtime_hours             = var.gpu_runtime_default
    gpu_runtime_default_parameter = var.gpu_instance_id == null ? "" : "${var.host_parameter_prefix}/gpu-model/runtime-default"
  }, var.hosted_budget_defaults, var.dev_job_defaults))
}
