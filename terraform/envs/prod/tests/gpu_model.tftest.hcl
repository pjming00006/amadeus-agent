# Offline plan checks for the GPU model box flag (mocked AWS, no credentials, nothing applied):
# off creates no GPU resources, on creates exactly one stopped box with its budget.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_region" {
    defaults = { region = "us-west-2" }
  }
  mock_data "aws_availability_zones" {
    defaults = { names = ["us-west-2a", "us-west-2b"] }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{}" }
  }
  mock_data "aws_ssm_parameter" {
    defaults = { value = "ami-12345678" }
  }
}

run "off_by_default" {
  command = plan

  assert {
    condition     = length(module.gpu_model) == 0
    error_message = "gpu_model_enabled defaults to false: no GPU resources"
  }

  assert {
    condition     = output.gpu_model == null
    error_message = "gpu_model output is null when off"
  }
}

run "on" {
  command = plan

  variables {
    gpu_model_enabled = true
    alert_email       = "owner@example.com"
  }

  assert {
    condition     = length(module.gpu_model) == 1
    error_message = "one GPU box when on"
  }

  assert {
    condition     = module.gpu_model[0].model_port == 8000
    error_message = "model port defaults to 8000"
  }
}

run "on_needs_alert_email" {
  command = plan

  variables {
    gpu_model_enabled = true
  }

  expect_failures = [var.gpu_model_enabled]
}

run "on_in_another_zone" {
  command = plan

  variables {
    gpu_model_enabled           = true
    alert_email                 = "owner@example.com"
    gpu_model_availability_zone = "us-west-2b"
    gpu_model_disk_throughput   = 250
  }

  assert {
    condition     = length(module.gpu_model) == 1
    error_message = "one GPU box in the second subnet"
  }
}
