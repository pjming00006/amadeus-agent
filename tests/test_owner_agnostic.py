"""Keep per-install identity and the legacy zone out of the public host bundle and docs."""

import subprocess
import unittest

from support import ROOT


# Add known personal identifiers here when checking a new install's public export.
OWNER_TOKENS = (
    "pjming", "kurisu", "牧濑红莉栖", "makise", "shuangning",
    "personalaccounting", "reading-companion", "muse.ai",
)
LEGACY_ZONE = "America/Los_Angeles"
ZONE_EXAMPLES = (
    "terraform/envs/prod/terraform.tfvars.example",
    "terraform/envs/prod/variables.tf",
    "terraform/modules/wake-bot/variables.tf",
)


class OwnerAgnosticTest(unittest.TestCase):
    def assert_no_literals(self, literals, *paths):
        cmd = ["git", "grep", "-I", "-n", "-i", "-F"]
        for literal in literals:
            cmd.extend(("-e", literal))
        result = subprocess.run([*cmd, "--", *paths], cwd=ROOT, text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_no_owner_identity(self):
        self.assert_no_literals(OWNER_TOKENS, "docs", "host", ":!host/apps")

    def test_one_production_fallback_zone(self):
        self.assert_no_literals((LEGACY_ZONE,), ":!tests", ":!host/rootlib/ra_common/owner_tz.py",
                                *(f":!{path}" for path in ZONE_EXAMPLES))
        source = (ROOT / "host/rootlib/ra_common/owner_tz.py").read_text()
        self.assertIn(f'DEFAULT_TZ = "{LEGACY_ZONE}"', source)
        self.assertEqual(source.count(LEGACY_ZONE), 1)
