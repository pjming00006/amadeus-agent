#!/bin/sh
# Direct execution checks .venv first. Python reads this shell block as a string.
""":"
exec "$(dirname "$0")/dev-python.sh" --run "$0" "$@"
":"""
__doc__ = """Is the browser MCP server's Chrome Headless Shell pin behind the latest stable Chrome for Testing?

    scripts/chrome-pin-check.py [--github-output FILE] [--issue-body FILE]

Prints one line (pinned vs stable). With --github-output it appends behind=, pinned=, stable= for a
GitHub Actions step; with --issue-body it writes the issue text when the pin is behind. Exit 0 either
way (1 only when the pin or Google's version list can't be read). Run weekly by
.github/workflows/chrome-pin.yml; Dependabot can't see this pin (it's a download URL in server.json).
Stdlib only, reads one public JSON file, no credentials.
"""

import argparse
import json
import pathlib
import re
import sys
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
SERVER_JSON = ROOT / "host/mcp/servers/browser/server.json"
VERSIONS_URL = "https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions.json"
PIN_RE = re.compile(r"/chrome-for-testing-public/(\d+(?:\.\d+){3})/")


def version_tuple(text):
    if not re.fullmatch(r"\d+(?:\.\d+){3}", text or ""):
        raise ValueError(f"not a Chrome version: {text!r}")
    return tuple(int(p) for p in text.split("."))


def pinned(server):
    """(chrome version, playwright version) from the browser's server.json (a dict)."""
    url = server["downloads"]["chromium"]["arm64"]["url"]
    m = PIN_RE.search(url)
    if not m:
        raise ValueError(f"no Chrome for Testing version in {url}")
    return m.group(1), server.get("version", "?")


def stable(versions):
    """The Stable channel's version from last-known-good-versions.json (a dict)."""
    version = versions["channels"]["Stable"]["version"]
    version_tuple(version)
    return version


def is_behind(pin, latest):
    return version_tuple(pin) < version_tuple(latest)


def issue_body(pin, latest, playwright):
    return f"""The browser MCP server runs Chrome Headless Shell **{pin}** (with Playwright {playwright}); the latest stable Chrome for Testing is **{latest}**, so the pin is missing stable's fixes.

To update, follow docs/MCP.md "Upgrade Playwright and Chromium":
1. Same major as {pin}: `scripts/chromium-pin.sh {latest}` and update the version notes it names.
2. Newer major: wait for a Playwright release newer than {playwright} that pins it (https://pypi.org/project/playwright/), then bump Playwright and Chrome together. If there's none yet, leave this issue open.
3. `make validate`, merge, `/deploy <sha>`.

Opened by .github/workflows/chrome-pin.yml (weekly). Close this issue after the bump; the check opens a new one only while none is open.
"""


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--github-output", type=pathlib.Path)
    ap.add_argument("--issue-body", type=pathlib.Path)
    args = ap.parse_args(argv)
    try:
        pin, playwright = pinned(json.loads(SERVER_JSON.read_text()))
        with urllib.request.urlopen(VERSIONS_URL, timeout=30) as resp:
            latest = stable(json.load(resp))
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    behind = is_behind(pin, latest)
    print(f"Chrome Headless Shell pin {pin}, stable {latest}: {'behind' if behind else 'up to date'}")
    if args.github_output:
        with args.github_output.open("a") as f:
            f.write(f"behind={'true' if behind else 'false'}\npinned={pin}\nstable={latest}\n")
    if behind and args.issue_body:
        args.issue_body.write_text(issue_body(pin, latest, playwright))
    return 0


if __name__ == "__main__":
    sys.exit(main())
