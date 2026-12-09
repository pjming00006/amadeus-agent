"""An older prod plan must stop before either deployment path can change IAM."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import support

ROOT = support.ROOT
DEPLOYER = ROOT / "terraform/modules/deployer"
CONFIG = "module.agent_host.aws_ssm_parameter.config"
POLICY = "module.wake_bot.aws_iam_role_policy.host_chat"


def config(access=None):
    return {"value": json.dumps({} if access is None else {"host_telegram_access": access})}


def policy(enabled):
    statements = [
        {"Sid": sid, "Effect": "Allow" if enabled else "Deny", "Action": actions, "Resource": f"arn:test:{sid}"}
        for sid, actions in (
            ("ConsumeChatQueue", ["sqs:DeleteMessage", "sqs:ReceiveMessage", "sqs:GetQueueAttributes"]),
            ("RequestTasks", "lambda:InvokeFunction"),
            ("DenyHostTelegramParameters", ["ssm:GetParameter", "ssm:GetParameters"]),
            ("DenyRecursiveHostParameterRead", "ssm:GetParametersByPath"),
        )
        if not enabled or not sid.startswith("Deny")
    ]
    return {"policy": json.dumps({"Statement": statements})}


def plan(before, after):
    return {
        "resource_changes": [
            {"address": address, "change": {"actions": ["update"], "before": old, "after": new}}
            for address, old, new in (
                (CONFIG, config(before), config(after)),
                (POLICY, policy(before is not False), policy(after is not False)),
            )
        ],
    }


class DeployTelegramAccessTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.terraform = self.directory / "terraform"
        self.terraform.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$1" = -chdir=* ]]; then shift; fi\n'
            'printf "%s\\n" "$1" >>"$TEST_TF_CALLS"\n'
            'if [ "$1" = show ]; then cat "$TEST_TF_PLAN"; fi\n'
        )
        self.terraform.chmod(0o755)
        self.calls = self.directory / "calls"
        self.plan = self.directory / "plan.json"
        self.env = dict(os.environ, TEST_TF_CALLS=str(self.calls), TEST_TF_PLAN=str(self.plan),
                        ALLOW_HOST_TELEGRAM_ACCESS="0")

    def run_deploy(self, route, data, *, allow=False):
        self.plan.write_text(json.dumps(data))
        self.calls.write_text("")
        if route == "laptop":
            command = [
                "make", "deploy", "ENV=prod", f"VENV={Path(sys.executable).parent.parent}",
                f"TERRAFORM={self.terraform}", f"TF_DIR={self.directory}",
                "INSTANCE_ID=i-test", "REGION=test", "DEPLOY_SETUP=true", "EXEC=true",
                f"ALLOW_HOST_TELEGRAM_ACCESS={int(allow)}",
            ]
        else:
            # Run the real CodeBuild planning and applying stage with fake AWS and Terraform.
            src = (DEPLOYER / "deploy.sh").read_text()
            stage = src.split('stage="planning"\n', 1)[1].split("# --- Host", 1)[0]
            stage = stage.replace("/tmp/src/terraform/envs/prod", str(self.directory))
            stage = stage.replace("/tmp/check_host_telegram.py", str(DEPLOYER / "check_host_telegram.py"))
            stage = stage.replace("/tmp/plan.txt", str(self.directory / "summary"))
            command = [
                "bash", "-euo", "pipefail", "-c",
                'param() { return 0; }; tf=$1; PARAM_PREFIX=/test; STATE_BUCKET=test; AWS_REGION=test\n' + stage,
                "bash", str(self.terraform),
            ]
        return subprocess.run(command, cwd=ROOT, env=self.env, input="yes\n", text=True, capture_output=True)

    def test_old_target_stops_before_apply_on_both_deploy_paths(self):
        for route in ("codebuild", "laptop"):
            with self.subTest(route=route):
                result = self.run_deploy(route, plan(False, None))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("would remove or change the host's Telegram restriction", result.stderr)
                self.assertNotIn("apply", self.calls.read_text().splitlines())

    def test_legacy_and_compatible_deploys_reach_apply(self):
        for route in ("codebuild", "laptop"):
            for access in (None, False):
                with self.subTest(route=route, access=access):
                    result = self.run_deploy(route, plan(access, access))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.calls.read_text().splitlines()[-1], "apply")

    def test_config_claim_alone_does_not_prove_iam_is_safe(self):
        data = plan(False, False)
        data["resource_changes"][1]["change"]["after"] = policy(True)
        result = self.run_deploy("codebuild", data)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("apply", self.calls.read_text().splitlines())

    def test_laptop_requires_explicit_opt_in_to_restore_access(self):
        result = self.run_deploy("laptop", plan(False, True))
        self.assertNotEqual(result.returncode, 0)
        result = self.run_deploy("laptop", plan(False, True), allow=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_deploy("laptop", plan(False, None), allow=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("apply", self.calls.read_text().splitlines())
