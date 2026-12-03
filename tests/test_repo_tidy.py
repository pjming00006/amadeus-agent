"""Repo tidiness checks: settings are documented, host/bin tools are listed in AGENTS.md,
and host/lib modules stay small enough to read. Pure file reads, no host code runs.
"""

import re
import unittest

from support import LIB, ROOT

MAX_LIB_LINES = 800
# Already over the limit when the check was added: capped at that size, so they can only shrink.
# Drop the entry once the file is split below MAX_LIB_LINES.
GRANDFATHERED = {"chat/telegram_bridge.py": 904}


class RepoTidyTest(unittest.TestCase):
    def test_provider_settings_are_documented(self):
        example = (ROOT / "terraform/envs/prod/terraform.tfvars.example").read_text()
        scripts = sorted(ROOT.glob("host/providers/*/provider.sh")) + [LIB / "common.sh"]
        self.assertGreater(len(scripts), 1)
        for script in scripts:
            for key in sorted(set(re.findall(r"\$\(setting ([A-Za-z0-9_]+)", script.read_text()))):
                with self.subTest(script=str(script.relative_to(ROOT)), key=key):
                    self.assertRegex(example, rf"\b{key}\b",
                                     f"document agent_settings key {key!r} in terraform.tfvars.example")

    def test_host_bin_tools_listed_in_agents_md(self):
        text = (ROOT / "AGENTS.md").read_text()
        layout = re.search(r"^## Layout\n(.*?)(?=^## )", text, re.S | re.M)
        self.assertIsNotNone(layout, "AGENTS.md has no '## Layout' section")
        tools = sorted(p.name for p in (ROOT / "host/bin").iterdir() if p.is_file())
        self.assertIn("agentctl", tools)
        for tool in tools:
            with self.subTest(tool=tool):
                self.assertRegex(layout.group(1), rf"host/bin/{re.escape(tool)}\b",
                                 f"add host/bin/{tool} to the Layout section of AGENTS.md")

    def test_host_lib_modules_are_small(self):
        for path in sorted(LIB.glob("**/*.py")):
            name = path.relative_to(LIB).as_posix()
            limit = GRANDFATHERED.get(name, MAX_LIB_LINES)
            with self.subTest(file=name):
                lines = len(path.read_text().splitlines())
                self.assertLessEqual(lines, limit, f"host/lib/{name} has {lines} lines (limit {limit}): "
                                     "split the file before adding features")

    def test_grandfathered_files_exist(self):
        for name in GRANDFATHERED:
            self.assertTrue((LIB / name).is_file(), f"remove {name} from GRANDFATHERED")


if __name__ == "__main__":
    unittest.main()
