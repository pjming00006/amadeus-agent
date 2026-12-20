"""Keep per-install identity and the legacy zone out of the public host bundle and docs."""

import re
import subprocess
import unittest

from support import ROOT


# Add known personal identifiers here when checking a new install's public export.
OWNER_TOKENS = (
    "pjming", "kurisu", "牧濑红莉栖", "makise",
    "remote-agent-memory",
)
LEGACY_ZONE = "America/Los_Angeles"
ZONE_EXAMPLES = (
    "terraform/envs/prod/terraform.tfvars.example",
    "terraform/envs/prod/variables.tf",
    "terraform/modules/wake-bot/variables.tf",
)


class OwnerAgnosticTest(unittest.TestCase):
    def grep_literals(self, literals, *paths):
        cmd = ["git", "grep", "-I", "-n", "-i", "-F"]
        for literal in literals:
            cmd.extend(("-e", literal))
        result = subprocess.run([*cmd, "--", *paths], cwd=ROOT, text=True, capture_output=True, check=False)
        self.assertIn(result.returncode, (0, 1), result.stderr)
        return result.stdout.splitlines()

    def test_no_owner_identity(self):
        # The private module, like the old manifest, is removed from every public commit.
        matches = self.grep_literals(OWNER_TOKENS, "docs", "host", ":!host/apps", ":!host/modules/accounting")
        # The pre-existing local checkout and unit names are distinct from a GitHub repo name.
        exceptions = r"workspace/remote-agent-memory\b|\bremote-agent-memory-backup\b"
        forbidden = []
        for line in matches:
            content = re.sub(exceptions, "", line.split(":", 2)[2], flags=re.IGNORECASE).lower()
            if any(token in content for token in OWNER_TOKENS):
                forbidden.append(line)
        self.assertFalse(forbidden, "\n".join(forbidden))

    def test_one_production_fallback_zone(self):
        matches = self.grep_literals((LEGACY_ZONE,), ":!tests", ":!host/rootlib/ra_common/owner_tz.py",
                                     *(f":!{path}" for path in ZONE_EXAMPLES))
        self.assertFalse(matches, "\n".join(matches))
        source = (ROOT / "host/rootlib/ra_common/owner_tz.py").read_text()
        self.assertIn(f'DEFAULT_TZ = "{LEGACY_ZONE}"', source)
        self.assertEqual(source.count(LEGACY_ZONE), 1)
