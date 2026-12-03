"""docs/STYLE.md is the one style guide for owner-facing text: it exists and every agent rules file
points to it (AGENTS.md for anyone in the repo, dev/review job rules, the chat/scheduled-task instructions)."""

import unittest

from support import ROOT

STYLE = ROOT / "docs/STYLE.md"
POINTERS = ["AGENTS.md", "host/lib/prompts/dev-job-rules.md", "host/lib/prompts/review-rules.md", "host/lib/prompts/agent-tasks.md"]


class StyleGuideTest(unittest.TestCase):
    def test_style_guide_exists(self):
        text = STYLE.read_text()
        self.assertIn("## How to change the style", text)

    def test_rules_files_point_to_it(self):
        for name in POINTERS:
            with self.subTest(file=name):
                self.assertIn("docs/STYLE.md", (ROOT / name).read_text())


if __name__ == "__main__":
    unittest.main()
