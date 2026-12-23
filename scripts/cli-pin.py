#!/bin/sh
# Direct execution checks .venv first. Python reads this shell block as a string.
""":"
exec "$(dirname "$0")/dev-python.sh" --run "$0" "$@"
":"""
__doc__ = """Pins of the agent CLIs the host installs (host/providers/<name>/cli-pin.json), and their weekly check.

    scripts/cli-pin.py pin claude [VERSION]   default: Claude Code's "stable" channel
    scripts/cli-pin.py pin codex [VERSION]    default: the latest Codex release on GitHub
    scripts/cli-pin.py check [--github-output FILE] [--issue-body FILE]

pin downloads the release files the host installs, checks them against the publisher's own checksums
(Claude Code's release manifest, GitHub's asset digests) and writes the version and sha256s into
cli-pin.json (the one place each version is pinned; provider.sh installs only a file with that sha256).
Then `make validate`, merge and /deploy. (`make cli-pin CLI=claude [VERSION=x.y.z]` runs it.)

check compares each pin with the newest version (Claude: the stable channel; Codex: the latest release)
and prints one line per CLI. With --github-output it appends behind=true|false and summary= for a GitHub
Actions step; with --issue-body it writes the issue text when a pin is behind. Exit 0 either way (1 only when
a pin or a version source can't be read). Run weekly by .github/workflows/cli-pin.yml.

Stdlib only, no credentials. Runs on the laptop, the agent host or CI.
"""

import argparse
import hashlib
import json
import pathlib
import re
import sys
import tempfile
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
PIN = {name: ROOT / f"host/providers/{name}/cli-pin.json" for name in ("claude", "codex")}

CLAUDE_BASE = "https://downloads.claude.ai/claude-code-releases"
CLAUDE_PLATFORMS = ("linux-arm64", "linux-x64")  # t4g (Graviton) host; x64 in case of a non-Graviton instance
CODEX_API = "https://api.github.com/repos/openai/codex/releases"
CODEX_TARGET = "aarch64-unknown-linux-musl"  # host/providers/codex/provider.sh CODEX_TARGET
CODEX_ASSETS = (f"codex-{CODEX_TARGET}.tar.gz", f"codex-code-mode-host-{CODEX_TARGET}.tar.gz")
VERSION_RE = re.compile(r"\d+\.\d+\.\d+")
SHA_RE = re.compile(r"[0-9a-f]{64}")


def version_tuple(text):
    if not VERSION_RE.fullmatch(text or ""):
        raise ValueError(f"not a version: {text!r}")
    return tuple(int(p) for p in text.split("."))


def is_behind(pin, latest):
    return version_tuple(pin) < version_tuple(latest)


def fetch(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "remote-agent-cli-pin",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def sha256_of(url):
    """sha256 of a download, streamed through a temp file (the binaries are ~100-200 MB)."""
    h = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": "remote-agent-cli-pin"})
    with tempfile.TemporaryFile() as tmp, urllib.request.urlopen(req, timeout=600) as resp:
        while chunk := resp.read(1 << 20):
            h.update(chunk)
            tmp.write(chunk)
    return h.hexdigest()


def read_pin(name):
    pin = json.loads(PIN[name].read_text())
    version_tuple(pin["version"])
    for asset, sha in pin["sha256"].items():
        if not SHA_RE.fullmatch(sha):
            raise ValueError(f"{PIN[name]}: bad sha256 for {asset}")
    return pin


def write_pin(name, pin):
    PIN[name].write_text(json.dumps(pin, indent=2) + "\n")


# --- newest versions ---------------------------------------------------------

def claude_stable():
    version = fetch(f"{CLAUDE_BASE}/stable").decode().strip()
    version_tuple(version)
    return version


def codex_release(version=None):
    """The GitHub release (dict) for rust-v<version>, or the latest one."""
    url = f"{CODEX_API}/tags/rust-v{version}" if version else f"{CODEX_API}/latest"
    return json.loads(fetch(url))


def codex_version(release):
    tag = release.get("tag_name") or ""
    if not tag.startswith("rust-v"):
        raise ValueError(f"unexpected Codex release tag: {tag!r}")
    version = tag.removeprefix("rust-v")
    version_tuple(version)
    return version


# --- pin ---------------------------------------------------------------------

def pin_claude(version=None):
    version = version or claude_stable()
    version_tuple(version)
    manifest = json.loads(fetch(f"{CLAUDE_BASE}/{version}/manifest.json"))
    shas = {}
    for platform in CLAUDE_PLATFORMS:
        want = manifest["platforms"][platform]["checksum"]
        got = sha256_of(f"{CLAUDE_BASE}/{version}/{platform}/claude")
        if got != want:
            raise ValueError(f"claude {version} {platform}: download {got} != manifest {want}")
        shas[platform] = got
        print(f"claude {version} {platform}: {got}")
    return {"version": version, "sha256": shas}


def pin_codex(version=None):
    release = codex_release(version)
    version = codex_version(release)
    digests = {a["name"]: (a.get("digest") or "").removeprefix("sha256:") for a in release.get("assets", [])}
    shas = {}
    for asset in CODEX_ASSETS:
        if asset not in digests:
            raise ValueError(f"codex {version}: no release asset {asset}")
        got = sha256_of(f"https://github.com/openai/codex/releases/download/rust-v{version}/{asset}")
        if digests[asset] and got != digests[asset]:
            raise ValueError(f"codex {version} {asset}: download {got} != GitHub digest {digests[asset]}")
        shas[asset] = got
        print(f"codex {version} {asset}: {got}")
    return {"version": version, "sha256": shas}


# --- check -------------------------------------------------------------------

def issue_body(behind):
    lines = "\n".join(f"- **{name}**: pinned {pin}, newest {latest}" for name, pin, latest in behind)
    return f"""The host installs these agent CLIs at a pinned version (host/providers/<name>/cli-pin.json), and newer ones are out:

{lines}

To update (README "Agent CLI versions"):
1. `make cli-pin CLI=<name>` (downloads the release, checks its checksum, writes the pin).
2. `make validate`, merge, `/deploy <sha>`.

Claude Code also updates itself on the host (its own auto-updater), so its pin only sets the version a new or
rebuilt host starts from. Codex doesn't: the host runs exactly the pinned version until the pin is bumped.

Opened by .github/workflows/cli-pin.yml (weekly). Close this issue after the bump; the check opens a new one only while none is open.
"""


def check(args):
    try:
        latest = {"claude": claude_stable(), "codex": codex_version(codex_release())}
        pins = {name: read_pin(name)["version"] for name in PIN}
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    behind = []
    for name in PIN:
        late = is_behind(pins[name], latest[name])
        print(f"{name} pin {pins[name]}, newest {latest[name]}: {'behind' if late else 'up to date'}")
        if late:
            behind.append((name, pins[name], latest[name]))
    if args.github_output:
        summary = ", ".join(f"{n} {p} -> {v}" for n, p, v in behind)
        with args.github_output.open("a") as f:
            f.write(f"behind={'true' if behind else 'false'}\nsummary={summary}\n")
    if behind and args.issue_body:
        args.issue_body.write_text(issue_body(behind))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pin")
    p.add_argument("cli", choices=sorted(PIN))
    p.add_argument("version", nargs="?")
    c = sub.add_parser("check")
    c.add_argument("--github-output", type=pathlib.Path)
    c.add_argument("--issue-body", type=pathlib.Path)
    args = ap.parse_args(argv)
    if args.cmd == "check":
        return check(args)
    try:
        pin = (pin_claude if args.cli == "claude" else pin_codex)(args.version)
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    write_pin(args.cli, pin)
    print(f"Pinned {args.cli} {pin['version']} in {PIN[args.cli].relative_to(ROOT)}. Next: make validate, merge, /deploy.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
