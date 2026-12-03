#!/usr/bin/env bash
# Pins the browser MCP's Chromium (Chrome Headless Shell) to a Chrome for Testing version (docs/MCP.md,
# "Upgrade Playwright and Chromium"):
#   scripts/chromium-pin.sh VERSION      e.g. 159.0.8154.12
# Downloads the linux-arm64 zip from Google's Chrome for Testing bucket and from Playwright's CDN, checks
# both have the same sha256, and writes the URL and sha256 into host/mcp/servers/browser/server.json (the one
# place the version is pinned). Then update the date and version in its "source.verified" note and in
# docs/MCP.md ("Browser"), run `make validate`, merge and /deploy. Nothing on the host changes until then.
# Runs on the laptop or the agent host (needs curl and python3, no AWS).
set -euo pipefail

cd "$(dirname "$0")/.."
version=${1:-}
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "usage: scripts/chromium-pin.sh VERSION (like 159.0.8154.12)" >&2; exit 2; }
json=host/mcp/servers/browser/server.json
path="$version/linux-arm64/chrome-headless-shell-linux-arm64.zip"
google="https://storage.googleapis.com/chrome-for-testing-public/$path"
playwright="https://cdn.playwright.dev/builds/cft/$path"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

curl -fsSL --proto '=https' -o "$tmp/google.zip" "$google" || { echo "can't download $google" >&2; exit 1; }
sha=$(sha256sum "$tmp/google.zip" | cut -d' ' -f1)
echo "Chrome for Testing: $sha"
if curl -fsSL --proto '=https' -o "$tmp/playwright.zip" "$playwright"; then
  other=$(sha256sum "$tmp/playwright.zip" | cut -d' ' -f1)
  echo "Playwright's CDN:   $other"
  [ "$sha" = "$other" ] || { echo "The two copies differ: not pinned." >&2; exit 1; }
else
  echo "Playwright's CDN has no copy of $version (only the Chrome for Testing one is checked)."
fi

python3 -I - "$json" "$google" "$sha" <<'EOF'
import json, sys
path, url, sha = sys.argv[1:]
text = open(path).read()
old = json.loads(text)["downloads"]["chromium"]["arm64"]
# Replace the two values in place, so the rest of the file keeps its layout.
for key, value in (("url", url), ("sha256", sha)):
    before = f'"{key}": "{old[key]}"'
    if text.count(before) != 1:
        sys.exit(f"{path}: {before} is not there exactly once; edit it by hand")
    text = text.replace(before, f'"{key}": "{value}"')
open(path, "w").write(text)
EOF
echo "Pinned $version in $json. Next: update its source.verified note and docs/MCP.md, then make validate."
