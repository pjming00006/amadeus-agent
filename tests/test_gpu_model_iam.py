"""The GPU model box's power rights (docs/architecture/gpu-model.md "Who can start it"): the agent user can use
the host role, so EC2 start/stop stays off it; only the wake bot Lambda gets the box, and the box ships off.
Pure file reads, no Terraform runs (envs/prod/tests/gpu_model.tftest.hcl plans it with mocked AWS)."""

import re
import unittest

from support import ROOT

TF = ROOT / "terraform"


class GpuModelPowerTest(unittest.TestCase):
    def test_host_role_has_no_power_rights(self):
        for path in (TF / "modules/agent-host").glob("*.tf"):
            with self.subTest(file=path.name):
                text = path.read_text()
                self.assertNotIn("ec2:StartInstances", text)
                self.assertNotIn("ec2:StopInstances", text)

    def test_gpu_module_grants_no_power_and_no_host_role(self):
        for path in (TF / "modules/gpu-model").glob("*.tf"):
            with self.subTest(file=path.name):
                text = path.read_text()
                self.assertNotRegex(text, r'"ec2:(Start|Stop)Instances"')
                self.assertNotIn("host_role", text)

    def test_wake_bot_powers_only_host_and_box(self):
        iam = (TF / "modules/wake-bot/iam.tf").read_text()
        stmt = re.search(r'sid\s*=\s*"PowerThisInstanceOnly"(.*?)\n  }', iam, re.S).group(1)
        self.assertIn("compact([var.instance_id, var.gpu_instance_id])", stmt)
        self.assertIn(":instance/${id}", stmt)
        prod = (TF / "envs/prod/main.tf").read_text()
        self.assertIn("gpu_instance_id   = one(module.gpu_model[*].instance_id)", prod)

    def test_off_by_default_and_created_stopped(self):
        prod = (TF / "envs/prod/main.tf").read_text()
        self.assertIn("count  = var.gpu_model_enabled ? 1 : 0", prod)
        variables = (TF / "envs/prod/variables.tf").read_text()
        flag = re.search(r'variable "gpu_model_enabled" \{(.*?)\n}', variables, re.S).group(1)
        self.assertRegex(flag, r"default\s*=\s*false")
        main = (TF / "modules/gpu-model/main.tf").read_text()
        self.assertRegex(main, r'instance_initiated_shutdown_behavior = "stop"')
        state = re.search(r'resource "aws_ec2_instance_state" "box" \{(.*?)\n}', main, re.S).group(1)
        self.assertIn('state       = "stopped"', state)
        self.assertIn("ignore_changes = [state]", state)

    def test_only_inbound_is_model_port_from_host(self):
        net = (TF / "modules/gpu-model/network.tf").read_text()
        self.assertEqual(len(re.findall(r'resource "aws_vpc_security_group_ingress_rule"', net)), 1)
        self.assertNotIn("ingress {", net)
        self.assertIn("referenced_security_group_id = var.host_security_group_id", net)
        self.assertNotIn("aws_nat_gateway", net)
        self.assertNotIn("aws_eip", net)


if __name__ == "__main__":
    unittest.main()
