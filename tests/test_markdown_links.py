"""Relative links in the repo's Markdown resolve: the file exists, and a #anchor names a heading of that file
(GitHub's anchor rules). Pure file reads. Keeps docs splits (docs/architecture/, docs/setup/) from silently
breaking links: README.md and docs/ARCHITECTURE.md are indexes into those folders.
"""

import re
import subprocess
import unittest
import urllib.parse

from support import ROOT

FENCE = re.compile(r"^\s*(```|~~~)")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
# [text](target) or ![alt](target); target without spaces, optional "title". Not inside inline code (stripped first).
LINK = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
INLINE_CODE = re.compile(r"(`+).*?\1")
EXPLICIT_ANCHOR = re.compile(r"<a\s+(?:name|id)=\"([^\"]+)\"")
SKIP_DIRS = (".venv/", ".terraform/", "node_modules/", ".build/")


def markdown_files():
    """Tracked (and new, not ignored) .md files, from git; a directory walk when git can't tell."""
    try:
        out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "*.md"], cwd=ROOT,
                             check=True, capture_output=True, text=True).stdout
        paths = [ROOT / p for p in out.splitlines() if p]
    except (OSError, subprocess.CalledProcessError):
        paths = sorted(ROOT.rglob("*.md"))
    return [p for p in paths if p.is_file() and not any(d in p.relative_to(ROOT).as_posix() + "/" for d in SKIP_DIRS)]


def prose_lines(text):
    """(line number, line) outside fenced code blocks."""
    fenced = False
    for n, line in enumerate(text.splitlines(), 1):
        if FENCE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            yield n, line


def slug(heading):
    """GitHub's anchor for a heading's text: markup dropped, lowercased, punctuation removed, spaces -> '-'."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)  # links -> their text
    text = re.sub(r"<[^>]+>", "", text)  # inline HTML
    text = text.replace("`", "").lower()
    text = re.sub(r"[^\w\- ]", "", text)  # \w keeps letters, digits, _ (also non-ASCII letters)
    return text.replace(" ", "-")


def anchors(text):
    """Every anchor a file's headings make (repeats get -1, -2, ... as on GitHub), plus explicit <a name/id>."""
    seen, out = {}, set()
    for _, line in prose_lines(text):
        m = HEADING.match(line)
        if m:
            base = slug(m.group(2))
            n = seen.get(base, 0)
            seen[base] = n + 1
            out.add(base if n == 0 else f"{base}-{n}")
        out.update(EXPLICIT_ANCHOR.findall(line))
    return out


def broken_links(path, cache):
    """[(line, target, why)] for one Markdown file. cache: path -> anchors."""
    def anchors_of(p):
        if p not in cache:
            cache[p] = anchors(p.read_text(errors="replace"))
        return cache[p]

    out = []
    for n, line in prose_lines(path.read_text(errors="replace")):
        for target in LINK.findall(INLINE_CODE.sub("", line)):
            if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith("//"):
                continue  # http:, https:, mailto: ...: not checked offline
            file_part, _, anchor = target.partition("#")
            file_part = urllib.parse.unquote(file_part)
            dest = path if not file_part else (ROOT / file_part.lstrip("/") if file_part.startswith("/")
                                                else path.parent / file_part)
            if not dest.exists():
                out.append((n, target, "no such file"))
                continue
            if anchor and dest.is_file() and dest.suffix == ".md":
                if urllib.parse.unquote(anchor).lower() not in anchors_of(dest.resolve()):
                    out.append((n, target, "no such heading"))
    return out


class MarkdownLinksTest(unittest.TestCase):
    def test_slug_matches_github(self):
        for heading, want in [("6. Shipping changes", "6-shipping-changes"),
                              ("Root tools' shared code (ra_common)", "root-tools-shared-code-ra_common"),
                              ("Dev jobs (background dev ⇄ review loop)", "dev-jobs-background-dev--review-loop"),
                              ("Archive and owner's notes (`ra-mail archive`)", "archive-and-owners-notes-ra-mail-archive"),
                              ("seats.aero (hosted)", "seatsaero-hosted"),
                              ("server.json reference", "serverjson-reference")]:
            self.assertEqual(slug(heading), want)

    def test_repeated_headings_are_numbered(self):
        text = "# A\n## Setup\n```\n# not a heading\n```\n## Setup\n"
        self.assertEqual(anchors(text), {"a", "setup", "setup-1"})

    def test_relative_links_resolve(self):
        files = markdown_files()
        self.assertIn(ROOT / "README.md", files)
        cache, problems = {}, []
        for path in files:
            for n, target, why in broken_links(path, cache):
                problems.append(f"{path.relative_to(ROOT)}:{n}: {target} ({why})")
        self.assertEqual(problems, [], "broken Markdown links:\n" + "\n".join(problems))


if __name__ == "__main__":
    unittest.main()
