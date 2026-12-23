# Plan only. No real host, SSM parameter or package install.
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
mock_provider "archive" {}

run "mixed_settings" {
  command = plan
  variables {
    agent_settings = { name = "test", capacity = 4, host_tools = ["latex", "pdf"] }
  }
  assert {
    condition     = module.agent_host.host_tools == ["latex", "pdf"]
    error_message = "Both bundles from agent_settings.host_tools must reach the host configuration."
  }
}

run "unknown_bundle" {
  command = plan
  variables {
    agent_settings = { host_tools = ["poppler-utils"] }
  }
  expect_failures = [var.agent_settings]
}

run "host_config" {
  command = plan
  module {
    source = "../../modules/agent-host"
  }
  variables {
    name                 = "test"
    host_source_dir      = "../../../host"
    github_owner         = "test"
    host_telegram_access = true
    agent_settings       = { capacity = 4 }
    host_tools           = ["latex", "pdf"]
  }
  assert {
    condition = jsondecode(aws_ssm_parameter.config.value).settings == {
      capacity   = "4"
      host_tools = ["latex", "pdf"]
    }
    error_message = "Only host_tools should be a list in the host settings."
  }
}
