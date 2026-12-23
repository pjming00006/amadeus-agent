#!/usr/bin/env bash
# Pins the browser MCP's two Chromium builds to a Chrome for Testing version (docs/MCP.md,
# "Upgrade Playwright and Chromium"): Chrome Headless Shell (downloads.chromium, the headless browser) and full
# Chrome (downloads.chrome, the full-browser level), always the same version.
#   scripts/chromium-pin.sh VERSION      e.g. 159.0.8154.12
# Downloads each linux-arm64 zip from Google's Chrome for Testing bucket and from Playwright's CDN, checks
# both copies have the same sha256, and writes the URLs and sha256s into host/mcp/servers/browser/server.json (the
# one place the version is pinned). Then update the date and version in its "source.verified" note and in
# docs/MCP.md ("Browser"), run `make validate`, merge and /deploy. Nothing on the host changes until then.
# Runs on the laptop or the agent host (needs curl and make dev-code, no AWS).
set -euo pipefail
python=$("$(dirname "$0")/dev-python.sh")

cd "$(dirname "$0")/.."
version=${1:-}
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "usage: scripts/chromium-pin.sh VERSION (like 159.0.8154.12)" >&2; exit 2; }
json=host/mcp/servers/browser/server.json
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

pin() { # pin DOWNLOAD_NAME ZIP_NAME
  local name=$1 zip=$2 path google playwright sha other
  path="$version/linux-arm64/$zip"
  google="https://storage.googleapis.com/chrome-for-testing-public/$path"
  playwright="https://cdn.playwright.dev/builds/cft/$path"
  curl -fsSL --proto '=https' -o "$tmp/google.zip" "$google" || { echo "can't download $google" >&2; exit 1; }
  sha=$(sha256sum "$tmp/google.zip" | cut -d' ' -f1)
  echo "$zip, Chrome for Testing: $sha"
  if curl -fsSL --proto '=https' -o "$tmp/playwright.zip" "$playwright"; then
    other=$(sha256sum "$tmp/playwright.zip" | cut -d' ' -f1)
    echo "$zip, Playwright's CDN:   $other"
    [ "$sha" = "$other" ] || { echo "The two copies of $zip differ: not pinned." >&2; exit 1; }
  else
    echo "Playwright's CDN has no copy of $zip $version (only the Chrome for Testing one is checked)."
  fi
  rm -f "$tmp/google.zip" "$tmp/playwright.zip"
  "$python" -I - "$json" "$name" "$google" "$sha" <<'EOF'
import json, sys
path, name, url, sha = sys.argv[1:]
text = open(path).read()
old = json.loads(text)["downloads"][name]["arm64"]
# Replace the two values in place, so the rest of the file keeps its layout.
for key, value in (("url", url), ("sha256", sha)):
    before = f'"{key}": "{old[key]}"'
    if text.count(before) != 1:
        sys.exit(f"{path}: {before} is not there exactly once; edit it by hand")
    text = text.replace(before, f'"{key}": "{value}"')
open(path, "w").write(text)
EOF
}

pin chromium chrome-headless-shell-linux-arm64.zip
pin chrome chrome-linux-arm64.zip
echo "Pinned $version in $json. Next: update its source.verified note and docs/MCP.md, then make validate."
