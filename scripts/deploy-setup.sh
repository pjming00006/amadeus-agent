#!/usr/bin/env bash
# Laptop-side setup for Telegram /deploy (terraform/modules/deployer).
#   key [--rotate]      read-only GitHub deploy key for CodeBuild: created here,
#                       registered with your `gh`, private half stored in SSM only
#   sync [--if-enabled [file]] copy prod terraform.tfvars to SSM so
#                       Telegram deploys use the same settings as the laptop
#   allow [<sha>...]    let these commits through Telegram /deploy's merged-on-GitHub check
#                       (deployer/check-commits.sh); replaces the list, no SHA clears it
#   mark <sha>          record <sha> as the last deploy, after you deployed a rewritten main from the
#                       laptop: Telegram /deploy then checks from there (it refuses while main lacks last-sha)
# Usage: deploy-setup.sh <aws-cli> <region> <ssm-prefix> key|sync|allow|mark [flag|sha...]
set -euo pipefail
python=$("$(dirname "$0")/dev-python.sh")

aws=$1 region=$2 prefix=$3 cmd=${4:-} flag=${5:-}
export AWS_PAGER=""   # AWS CLI v2 pages terminal output by default; these calls must not wait for less
if [[ ! "$prefix" =~ ^/[A-Za-z0-9_.-]+$ ]]; then
  # sync --if-enabled runs on every prod `make apply`: stay quiet until the deployer exists.
  [ "${5:-}" = --if-enabled ] && exit 0
  echo "error: no deployer SSM path (apply envs/deployer first: make init ENV=deployer && make apply ENV=deployer)" >&2
  exit 1
fi
prod_tfvars=terraform/envs/prod/terraform.tfvars
deployer_tfvars=terraform/envs/deployer/terraform.tfvars

# Value arrives on stdin and goes to SSM through a 0600 temp file (never argv).
put_secure() {
  local name=$1 tmp rc=0
  tmp=$(umask 077; mktemp)
  "$python" -c 'import json,sys; print(json.dumps({"Name": sys.argv[1], "Type": "SecureString", "Overwrite": True, "Value": sys.stdin.read()}))' \
    "$prefix/$name" >"$tmp"
  "$aws" --region "$region" ssm put-parameter --cli-input-json "file://$tmp" >/dev/null || rc=$?
  rm -f "$tmp"
  [ "$rc" -eq 0 ] || { echo "error: could not store $prefix/$name" >&2; exit 1; }
  echo "stored $prefix/$name"
}

tfvar() { sed -nE "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*\"?([^\"#]*)\"?.*/\\1/p" "$2" 2>/dev/null | head -1 | tr -d '[:space:]'; }

setup_key() {
  local repo dir
  repo=$(tfvar github_repo "$deployer_tfvars")
  [[ "$repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || { echo "error: set github_repo in $deployer_tfvars" >&2; exit 1; }
  command -v gh >/dev/null || { echo "gh CLI not found (brew install gh && gh auth login)" >&2; exit 1; }
  if [ "$flag" != --rotate ] && "$aws" --region "$region" ssm get-parameter --name "$prefix/secrets/github-deploy-key" >/dev/null 2>&1; then
    echo "deploy key already in SSM (pass --rotate to replace it; then delete the old key on GitHub)"
    return
  fi
  dir=$(umask 077; mktemp -d)
  trap 'rm -rf "$dir"' RETURN
  ssh-keygen -q -t ed25519 -N '' -C "remote-agent deployer (codebuild)" -f "$dir/key"
  gh repo deploy-key add "$dir/key.pub" --title "remote-agent deployer (codebuild, read-only)" -R "$repo"
  put_secure secrets/github-deploy-key <"$dir/key"
}

sync_tfvars() {
  local prod_tfvars=${1:-$prod_tfvars}
  if [ "$flag" = --if-enabled ] && [ "$(tfvar telegram_deploy "$prod_tfvars")" != true ]; then
    return
  fi
  [ -f "$prod_tfvars" ] || { echo "error: $prod_tfvars not found" >&2; exit 1; }
  put_secure prod-tfvars <"$prod_tfvars"
}

# Only from the laptop: no role the agent, the Lambda or the deployer runs as may write this parameter.
allow_commits() {
  local sha full shas=()
  if [ "$#" -eq 0 ]; then
    "$aws" --region "$region" ssm delete-parameter --name "$prefix/allow-unsigned" 2>/dev/null || true
    echo "cleared: Telegram /deploy takes only commits merged on GitHub"
    return
  fi
  git fetch --quiet origin main
  for sha in "$@"; do
    [[ "$sha" =~ ^[0-9a-fA-F]{7,40}$ ]] || { echo "error: not a commit hash: $sha" >&2; exit 1; }
    full=$(git rev-parse --verify --quiet "$sha^{commit}") || { echo "error: $sha not found (or ambiguous) after git fetch" >&2; exit 1; }
    git merge-base --is-ancestor "$full" origin/main || { echo "error: $sha is not on origin/main" >&2; exit 1; }
    git log -1 --format='allow: %h %an: %s' "$full"
    shas+=("$full")
  done
  "$aws" --region "$region" ssm put-parameter --name "$prefix/allow-unsigned" --type String --overwrite \
    --value "${shas[*]}" >/dev/null
  echo "stored $prefix/allow-unsigned (${#shas[@]} commit(s)); this replaces any earlier list"
}

# Only from the laptop: the deployer is the only role that may write last-sha otherwise.
mark_deployed() {
  local sha=${1:-} full
  [[ "$sha" =~ ^[0-9a-fA-F]{7,40}$ ]] || { echo "error: usage: make deploy-mark SHA=<commit on main>" >&2; exit 1; }
  git fetch --quiet origin main
  full=$(git rev-parse --verify --quiet "$sha^{commit}") || { echo "error: $sha not found (or ambiguous) after git fetch" >&2; exit 1; }
  git merge-base --is-ancestor "$full" origin/main || { echo "error: $sha is not on origin/main" >&2; exit 1; }
  git log -1 --format='last deploy: %h %s' "$full"
  "$aws" --region "$region" ssm put-parameter --name "$prefix/last-sha" --type String --overwrite \
    --value "$full" >/dev/null
  echo "stored $prefix/last-sha: Telegram /deploy checks commits from here"
}

case "$cmd" in
  key) setup_key ;;
  sync) sync_tfvars "${6:-}" ;;
  allow) shift 4; allow_commits "$@" ;;
  mark) mark_deployed "$flag" ;;
  *) echo "usage: deploy-setup.sh <aws> <region> <prefix> key [--rotate] | sync [--if-enabled] | allow [<sha>...] | mark <sha>" >&2; exit 2 ;;
esac
