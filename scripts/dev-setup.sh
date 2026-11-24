#!/usr/bin/env bash
# Builds a self-contained dev environment in .venv/:
#   - Python packages from requirements-dev.txt (AWS CLI, shellcheck, pip-tools)
#   - Terraform (version from .terraform-version, checksum-verified) -> .venv/bin
#   - AWS Session Manager plugin (needed for make login/attach/shell) -> .venv/bin
# Nothing is installed system-wide. Re-run any time; it's idempotent.
set -euo pipefail

cd "$(dirname "$0")/.."
VENV=.venv
BIN=$VENV/bin

python3 -m venv "$VENV"
"$BIN/python" -m pip install --quiet --upgrade pip
"$BIN/pip" install --quiet -r requirements-dev.txt

os=$(uname -s | tr '[:upper:]' '[:lower:]')
arch=$(uname -m); [ "$arch" = x86_64 ] && arch=amd64; [ "$arch" = aarch64 ] && arch=arm64

# --- Terraform ---------------------------------------------------------------
tf_version=$(tr -d '[:space:]' <.terraform-version)
if [ "$("$BIN/terraform" version -json 2>/dev/null | "$BIN/python" -c 'import sys,json;print(json.load(sys.stdin)["terraform_version"])' 2>/dev/null)" != "$tf_version" ]; then
  echo "installing terraform $tf_version"
  tmp=$(mktemp -d)
  zip="terraform_${tf_version}_${os}_${arch}.zip"
  base="https://releases.hashicorp.com/terraform/$tf_version"
  curl -fsSL -o "$tmp/$zip" "$base/$zip"
  curl -fsSL -o "$tmp/SHA256SUMS" "$base/terraform_${tf_version}_SHA256SUMS"
  (cd "$tmp" && grep " $zip\$" SHA256SUMS | shasum -a 256 -c -)
  unzip -oq "$tmp/$zip" terraform -d "$BIN"
  rm -rf "$tmp"
fi

# --- Session Manager plugin --------------------------------------------------
if [ ! -x "$BIN/session-manager-plugin" ]; then
  echo "installing session-manager-plugin"
  case "$os" in
    darwin) plat=mac; [ "$arch" = arm64 ] && plat=mac_arm64 ;;
    *) echo "install session-manager-plugin manually for $os" >&2; plat="" ;;
  esac
  if [ -n "$plat" ]; then
    tmp=$(mktemp -d)
    curl -fsSL -o "$tmp/bundle.zip" \
      "https://s3.amazonaws.com/session-manager-downloads/plugin/latest/$plat/sessionmanager-bundle.zip"
    unzip -q "$tmp/bundle.zip" -d "$tmp"
    install -m 755 "$tmp/sessionmanager-bundle/bin/session-manager-plugin" "$BIN/session-manager-plugin"
    rm -rf "$tmp"
  fi
fi

echo
"$BIN/terraform" version | head -1
"$BIN/aws" --version
"$BIN/shellcheck" --version | sed -n 2p
"$BIN/session-manager-plugin" --version 2>/dev/null | sed 's/^/session-manager-plugin /' || true
echo
echo "Dev env ready. Activate with: source .venv/bin/activate  (make targets use it automatically)"
