"""Check settings documentation, code-map coverage for host tools and modules, and module size.

Pure file reads, no host code runs.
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

    def test_host_tools_and_modules_listed_in_code_map(self):
        code_map = "docs/architecture/code-map.md"
        text = (ROOT / code_map).read_text()
        tools = {path for path in (ROOT / "host/bin").iterdir() if path.is_file()}
        self.assertIn(ROOT / "host/bin/agentctl", tools)
        modules = {path for path in LIB.rglob("*.py") if path.is_file()}
        self.assertIn(LIB / "host_config.py", modules)
        for path in sorted(tools | modules):
            name = path.relative_to(ROOT).as_posix()
            with self.subTest(file=name):
                self.assertRegex(text, rf"(?m)^{re.escape(name)}[ \t]", f"add {name} to {code_map}")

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
