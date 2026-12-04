variable "name" {
  description = "Name prefix of the agent host (SSM path /<name>/); the box's resources are named <name>-gpu-model."
  type        = string
}

variable "tags" {
  description = "Project tags, for the inline root volume (default_tags don't reach it)."
  type        = map(string)
  default     = {}
}

variable "vpc_id" {
  description = "The agent host's VPC (modules/agent-host)."
  type        = string
}

variable "vpc_cidr" {
  description = "CIDR of that VPC, to carve the optional second subnet from."
  type        = string
}

variable "host_subnet_id" {
  description = "The host's public subnet; the box goes there unless availability_zone names another zone."
  type        = string
}

variable "host_subnet_az" {
  description = "Availability zone of host_subnet_id."
  type        = string
}

variable "public_route_table_id" {
  description = "The host's public route table (internet gateway, no NAT); the optional second subnet uses it too."
  type        = string
}

variable "host_security_group_id" {
  description = "The host's security group: the only source allowed to reach the model port."
  type        = string
}

variable "availability_zone" {
  description = "Zone for the box. null = the host's subnet. Another zone (where the instance type is offered) adds a second public subnet there (free)."
  type        = string
  default     = null
}

variable "instance_type" {
  description = "GPU instance type. g6.xlarge = 1 x NVIDIA L4 24 GB, 4 vCPU, 16 GiB ($0.805/h in us-west-2)."
  type        = string
  default     = "g6.xlarge"
}

variable "ami_id" {
  description = "AMI for the box. \"\" = the latest one in ami_ssm_parameter at first apply (later AMI changes are ignored)."
  type        = string
  default     = ""
}

variable "ami_ssm_parameter" {
  description = "Public SSM parameter with the AMI id, used when ami_id is \"\". Default: Canonical Ubuntu 24.04 x86_64 (the model server setup installs the NVIDIA driver)."
  type        = string
  default     = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
}

variable "disk_gb" {
  description = "Root volume size (gp3, $0.08/GB-month while the box exists, running or stopped). Holds the OS, driver, vLLM and weights."
  type        = number
  default     = 80

  validation {
    condition     = var.disk_gb >= 30 && var.disk_gb <= 1000
    error_message = "disk_gb must be 30 to 1000."
  }
}

variable "disk_throughput" {
  description = "gp3 throughput in MB/s. 125 is included; each MB/s above costs $0.04/month (250 = +$5/month, faster weight loading)."
  type        = number
  default     = 125

  validation {
    condition     = var.disk_throughput >= 125 && var.disk_throughput <= 1000
    error_message = "disk_throughput must be 125 to 1000 MB/s."
  }
}

variable "model_port" {
  description = "TCP port of the model server (vLLM's OpenAI-compatible API). The only inbound port, and only from the host."
  type        = number
  default     = 8000

  validation {
    condition     = var.model_port >= 1024 && var.model_port <= 65535
    error_message = "model_port must be 1024 to 65535."
  }
}

variable "permissions_boundary" {
  description = "IAM permissions boundary for the box's role (set when Telegram deploys are on). null = none."
  type        = string
  default     = null
}

variable "budget_usd" {
  description = "Monthly AWS Budgets limit (USD) for this instance type's hours in this region. Emails at 50% and 100% actual, and 100% forecast."
  type        = number
  default     = 60

  validation {
    condition     = var.budget_usd > 0
    error_message = "budget_usd must be more than 0."
  }
}

variable "budget_email" {
  description = "Email that gets the budget alerts."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.budget_email))
    error_message = "budget_email must be an email address (set alert_email in envs/prod terraform.tfvars)."
  }
}
