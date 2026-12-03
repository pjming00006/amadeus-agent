"""The host role's SSM boundary (shared AWS account): it reads and decrypts only this project's
parameters (/<name>/* plus the wake bot's bot token), and every parameter the host code reads is
inside that set. Pure file reads, no Terraform or host code runs.
"""

import re
import unittest

from support import ROOT

IAM = ROOT / "terraform/modules/agent-host/iam.tf"
PROD = ROOT / "terraform/envs/prod/main.tf"


def statement(text, sid):
    """The body of the policy statement with this sid (up to the next statement or block end)."""
    m = re.search(rf'sid\s*=\s*"{sid}"(.*?)(?=\n  (?:statement|dynamic|# )|\n}})', text, re.S)
    assert m, f"no statement {sid}"
    return m.group(1)


class HostSsmBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.iam = IAM.read_text()

    def test_deny_every_other_parameter(self):
        deny = statement(self.iam, "DenyOtherParameters")
        self.assertIn('effect        = "Deny"', deny)
        for action in ("GetParameter", "GetParameters", "GetParametersByPath", "GetParameterHistory"):
            self.assertIn(f'"ssm:{action}"', deny)
        self.assertIn("not_resources = local.readable_parameter_arns", deny)
        readable = re.search(r"readable_parameter_arns = concat\((.*?)\n  \)", self.iam, re.S).group(1)
        self.assertIn('["${local.parameter_arn_prefix}/${var.name}/*"]', readable)
        self.assertIn("var.extra_readable_parameters", readable)
        self.assertNotRegex(readable, r'"\*"|/\*"\]\s*$|parameter/\*')

    def test_decrypt_only_readable_parameters(self):
        kms = statement(self.iam, "DecryptOwnSecureStrings")
        self.assertIn('"kms:Decrypt"', kms)
        self.assertIn('variable = "kms:ViaService"', kms)
        self.assertRegex(kms, r'variable = "kms:EncryptionContext:PARAMETER_ARN"\s*\n\s*values   = '
                              r'local\.readable_parameter_arns')

    def test_ssm_agent_policy_kept(self):
        # Session Manager (make shell/attach) and Run Command (make deploy) need it; the Deny caps its reads.
        self.assertIn("AmazonSSMManagedInstanceCore", self.iam)

    def test_prod_allows_only_the_bot_token_outside_the_prefix(self):
        prod = PROD.read_text()
        self.assertIn("extra_readable_parameters = [module.wake_bot.bot_token_parameter]", prod)
        outputs = (ROOT / "terraform/modules/wake-bot/outputs.tf").read_text()
        self.assertRegex(outputs, r'output "bot_token_parameter" \{[^}]*value\s*=\s*local\.bot_token_parameter')

    def test_host_reads_only_its_own_parameters(self):
        """Every SSM read in host/ names /<RA_NAME>/..., or goes through host_config.secure_parameter
        (callers: the bot token from the chat config, github_auth's /<RA_NAME>/secrets/ constants)."""
        seen = 0
        for path in sorted((ROOT / "host").rglob("*")):
            if not path.is_file() or path.suffix in (".pyc", ".md", ".json", ".lock"):
                continue
            text = path.read_text(errors="replace")
            rel = str(path.relative_to(ROOT))
            for name in re.findall(r"""get_parameter\(Name=(f"[^"]*"|\w+)""", text):
                seen += 1
                with self.subTest(file=rel, name=name):
                    ok = re.match(r"""f["']/\{(ra_name\(\)|name|env\.get\('RA_NAME', 'remote-agent'\))\}/""", name)
                    self.assertTrue(ok or (rel == "host/lib/host_config.py" and name == "name"), name)
            for name in re.findall(r"aws ssm get-parameter[^\n]*?--name \"([^\"]+)\"", text):
                seen += 1
                with self.subTest(file=rel, name=name):
                    self.assertTrue(name.startswith("/$RA_NAME/"), name)
        self.assertGreaterEqual(seen, 5)  # the regexes still find the reads (one per tool before ra_common)
        callers = [p for p in (ROOT / "host").rglob("*.py") if "secure_parameter(" in p.read_text()]
        self.assertEqual(sorted(p.name for p in callers), ["github_auth.py", "host_config.py"])
        gh = (ROOT / "host/lib/devjobs/github_auth.py").read_text()
        for const in re.findall(r'^[A-Z_]+_PARAM = (.*)$', gh, re.M):
            self.assertTrue(const.startswith('f"/{RA_NAME}/secrets/'), const)
        # The bot token's name comes from the chat config, which Terraform fills from the same local.
        chat = (ROOT / "terraform/modules/wake-bot/chat.tf").read_text()
        self.assertIn("bot_token_parameter = local.bot_token_parameter", chat)


if __name__ == "__main__":
    unittest.main()
