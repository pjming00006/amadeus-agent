#!/usr/bin/env bash
# Builds a self-contained dev environment in .venv/:
#   - Python packages from requirements-dev.txt (shellcheck, ruff, pip-tools)
#   - Terraform (version from .terraform-version, checksum-verified) -> .venv/bin
#   - AWS CLI v2 (pinned, checksum-verified) -> .venv/aws-cli, linked as .venv/bin/aws
#   - AWS Session Manager plugin (pinned, checksum-verified; for make login/attach/shell) -> .venv/bin
# Nothing is installed system-wide. Re-run any time; it's idempotent.
#
# --code-only (make dev-code): the Python packages only, enough for make validate-code. Doesn't upgrade pip,
# downloads no Terraform, AWS CLI or Session Manager plugin, and leaves any already in .venv/ as they are.
#
# Updating a pin: set the version, download each artifact (URLs in the install blocks below) and put its
# `shasum -a 256` here. AWS publishes no checksum files for these, only signatures (.sig for the
# Linux CLI zips, Apple's for the pkg), so check one of those once when you bump the version.
set -euo pipefail

code_only=0
case "${1:-}" in
  "") ;;
  --code-only) code_only=1 ;;
  *) echo "usage: $0 [--code-only]" >&2; exit 2 ;;
esac

AWSCLI_VERSION=2.43.0
AWSCLI_SHA256_MAC=458855d5a11dd0fd0d431b5a290dbbac9433d09b71f75be704035978b4ae0c0b         # AWSCLIV2-<v>.pkg (arm64 + x86_64)
AWSCLI_SHA256_LINUX_X86_64=91b692b02a6af590e5690a969703f5eac42cacd68b982b939570b9d91841247b # awscli-exe-linux-x86_64-<v>.zip
AWSCLI_SHA256_LINUX_ARM64=a1528f2305d1e5ba35705f3d20759a249ffdf1fdff5054cd636f28fab439d465  # awscli-exe-linux-aarch64-<v>.zip
SSM_PLUGIN_VERSION=1.2.889.0
SSM_PLUGIN_SHA256_MAC=182b188bc399b89357f2dcc587b7582923c4a1dd2782c4311668d3f572ed396f          # mac/sessionmanager-bundle.zip
SSM_PLUGIN_SHA256_MAC_ARM64=54c42fb484e9145396ef5c8b1a75295d622de73d1641066f61d1f193383c2c0a    # mac_arm64/sessionmanager-bundle.zip
SSM_PLUGIN_SHA256_LINUX_X86_64=1cfd7edd0f4ce676d68967976de177bd8ee59719b90867f7f718e89652634b0b # ubuntu_64bit/session-manager-plugin.deb
SSM_PLUGIN_SHA256_LINUX_ARM64=dfb0a6ee31fd50ffd5b6a3a576dd5735253e8dfb59fce2c6ef778ae41f7c68c6  # ubuntu_arm64/session-manager-plugin.deb

cd "$(dirname "$0")/.."
VENV=.venv
BIN=$VENV/bin

if ! scripts/dev-python.sh >/dev/null 2>&1; then
  bootstrap=$(scripts/dev-python.sh --find)
  # A worktree can link to another checkout's environment. Never clear its contents.
  if [ -L "$VENV" ]; then
    rm "$VENV"
  elif [ -d "$VENV" ]; then
    # Remove the old interpreter, packages and generated entry points. Keep the
    # standalone tools and the links into aws-cli/ even on a code-only rebuild.
    rm -rf "${VENV:?}"/{lib,lib64,include,pyvenv.cfg}
    if [ -L "$BIN" ]; then rm "$BIN"; fi
    for entry in "$BIN"/*; do
      case ${entry##*/} in
        terraform|session-manager-plugin|aws|aws_completer) continue ;;
      esac
      rm -rf "$entry"
    done
  fi
  "$bootstrap" -I -m venv "$VENV"
fi
python=$(scripts/dev-python.sh)
# --code-only keeps the pip that venv bootstrapped: only the pinned requirements are fetched.
"$python" -m pip --version >/dev/null 2>&1 || "$python" -m ensurepip
[ "$code_only" = 1 ] || "$python" -m pip install --quiet --upgrade pip
"$python" -m pip install --quiet -r requirements-dev.txt

if [ "$code_only" = 1 ]; then
  echo
  "$BIN/shellcheck" --version | sed -n 2p
  "$BIN/ruff" --version
  echo
  echo "Python dev tools ready (make dev installs Terraform and the AWS tools). make targets use .venv automatically."
  exit 0
fi

# AWS CLI v1 came from pip before v2; remove it so its bin/aws doesn't shadow (or later delete) v2's link.
if "$python" -m pip show --quiet awscli >/dev/null 2>&1; then
  echo "removing pip AWS CLI v1"
  "$python" -m pip uninstall --quiet -y awscli
fi

os=$(uname -s | tr '[:upper:]' '[:lower:]')
arch=$(uname -m); [ "$arch" = x86_64 ] && arch=amd64; [ "$arch" = aarch64 ] && arch=arm64

# fetch <url> <sha256> <file>: download and check the pinned checksum (exits on mismatch).
fetch() {
  curl -fsSL -o "$3" "$1"
  echo "$2  $3" | shasum -a 256 -c --status - || { echo "error: sha256 mismatch for $1" >&2; exit 1; }
}

# --- Terraform ---------------------------------------------------------------
# Setup only runs "terraform version". Make creates the provider cache on first use.
unset TF_PLUGIN_CACHE_DIR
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

# --- AWS CLI v2 ----------------------------------------------------------------
# Unpacked into .venv/aws-cli/ (no installer, no sudo, nothing outside .venv), linked as .venv/bin/aws.
if [[ "$("$BIN/aws" --version 2>/dev/null)" != "aws-cli/$AWSCLI_VERSION "* ]]; then
  echo "installing aws-cli $AWSCLI_VERSION"
  tmp=$(mktemp -d)
  rm -rf "$VENV/aws-cli" "$BIN/aws" "$BIN/aws_completer"
  case "$os/$arch" in
    darwin/*)
      # One universal pkg for arm64 and x86_64. Its payload is the self-contained aws-cli/ directory.
      fetch "https://awscli.amazonaws.com/AWSCLIV2-$AWSCLI_VERSION.pkg" "$AWSCLI_SHA256_MAC" "$tmp/awscli.pkg"
      pkgutil --expand-full "$tmp/awscli.pkg" "$tmp/pkg"
      mv "$tmp/pkg/aws-cli.pkg/Payload/aws-cli" "$VENV/aws-cli"
      ;;
    linux/amd64 | linux/arm64)
      if [ "$arch" = amd64 ]; then zarch=x86_64 sum=$AWSCLI_SHA256_LINUX_X86_64; else zarch=aarch64 sum=$AWSCLI_SHA256_LINUX_ARM64; fi
      fetch "https://awscli.amazonaws.com/awscli-exe-linux-$zarch-$AWSCLI_VERSION.zip" "$sum" "$tmp/awscli.zip"
      unzip -q "$tmp/awscli.zip" -d "$tmp"
      mv "$tmp/aws/dist" "$VENV/aws-cli"
      ;;
    *) echo "error: no AWS CLI v2 build for $os/$arch; install it yourself and link it as $BIN/aws" >&2; exit 1 ;;
  esac
  ln -s ../aws-cli/aws "$BIN/aws"
  ln -s ../aws-cli/aws_completer "$BIN/aws_completer"
  rm -rf "$tmp"
fi

# --- Session Manager plugin --------------------------------------------------
if [ "$("$BIN/session-manager-plugin" --version 2>/dev/null)" != "$SSM_PLUGIN_VERSION" ]; then
  base="https://s3.amazonaws.com/session-manager-downloads/plugin/$SSM_PLUGIN_VERSION"
  tmp=$(mktemp -d)
  case "$os/$arch" in
    darwin/arm64) plat=mac_arm64 sum=$SSM_PLUGIN_SHA256_MAC_ARM64 ;;
    darwin/amd64) plat=mac sum=$SSM_PLUGIN_SHA256_MAC ;;
    linux/amd64) plat=ubuntu_64bit sum=$SSM_PLUGIN_SHA256_LINUX_X86_64 ;;
    linux/arm64) plat=ubuntu_arm64 sum=$SSM_PLUGIN_SHA256_LINUX_ARM64 ;;
    *) plat="" ;;
  esac
  [ "$os" = linux ] && ! command -v ar >/dev/null && plat=""   # the .deb needs ar (binutils)
  if [ -z "$plat" ]; then
    echo "install session-manager-plugin manually for $os/$arch" >&2
  else
    echo "installing session-manager-plugin $SSM_PLUGIN_VERSION"
    if [ "$os" = darwin ]; then
      fetch "$base/$plat/sessionmanager-bundle.zip" "$sum" "$tmp/bundle.zip"
      unzip -q "$tmp/bundle.zip" -d "$tmp"
      install -m 755 "$tmp/sessionmanager-bundle/bin/session-manager-plugin" "$BIN/session-manager-plugin"
    else
      # The .deb is an ar archive; take the binary out of data.tar.gz without dpkg or root.
      fetch "$base/$plat/session-manager-plugin.deb" "$sum" "$tmp/plugin.deb"
      (cd "$tmp" && ar x plugin.deb data.tar.gz && tar -xzf data.tar.gz)
      install -m 755 "$tmp/usr/local/sessionmanagerplugin/bin/session-manager-plugin" "$BIN/session-manager-plugin"
    fi
  fi
  rm -rf "$tmp"
fi

echo
"$BIN/terraform" version | head -1
"$BIN/aws" --version
"$BIN/shellcheck" --version | sed -n 2p
"$BIN/session-manager-plugin" --version 2>/dev/null | sed 's/^/session-manager-plugin /' || true
echo
echo "Dev env ready. Activate with: source .venv/bin/activate  (make targets use it automatically)"
