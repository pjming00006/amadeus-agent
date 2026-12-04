# What the host needs to reach the box, in its own SSM parameter (the host role reads /<name>/*). A separate
# parameter rather than a key in /<name>/config: turning the box on or off doesn't change the agent's config,
# so it doesn't restart the agent service. The wake tool and the model gateway read it in later changes.
resource "aws_ssm_parameter" "host_config" {
  name = "/${var.name}/gpu-model/host"
  type = "String"
  value = jsonencode({
    instance_id = aws_instance.box.id
    private_ip  = aws_instance.box.private_ip
    model_port  = var.model_port
    region      = data.aws_region.current.region
  })
}
