# The box lives in the host's VPC (modules/agent-host/network.tf): a public subnet with an auto-assigned public
# IPv4 for outbound traffic (packages, model weights), no NAT gateway, no load balancer, no Elastic IP.
# The instance type isn't offered in every zone: availability_zone can put the box in a second public subnet
# in another zone, on the same route table (subnets are free).

locals {
  second_subnet = var.availability_zone != null && var.availability_zone != var.host_subnet_az
  subnet_id     = local.second_subnet ? aws_subnet.box[0].id : var.host_subnet_id
}

resource "aws_subnet" "box" {
  count = local.second_subnet ? 1 : 0

  vpc_id                  = var.vpc_id
  cidr_block              = cidrsubnet(var.vpc_cidr, 8, 1) # the host's subnet is netnum 0
  availability_zone       = var.availability_zone
  map_public_ip_on_launch = true

  tags = { Name = "${local.box_name}-public" }
}

resource "aws_route_table_association" "box" {
  count = local.second_subnet ? 1 : 0

  subnet_id      = aws_subnet.box[0].id
  route_table_id = var.public_route_table_id
}

resource "aws_security_group" "box" {
  name        = local.box_name
  description = "GPU model box: model port from the agent host only, all outbound"
  vpc_id      = var.vpc_id

  tags = { Name = local.box_name }
}

# The only inbound rule: the model port, from instances in the host's security group. No SSH (admin is SSM).
resource "aws_vpc_security_group_ingress_rule" "model_from_host" {
  security_group_id            = aws_security_group.box.id
  description                  = "Model server API from the agent host"
  ip_protocol                  = "tcp"
  from_port                    = var.model_port
  to_port                      = var.model_port
  referenced_security_group_id = var.host_security_group_id
}

resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.box.id
  description       = "All outbound (packages, model weights, SSM)"
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}
