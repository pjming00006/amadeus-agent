#!/usr/bin/env bash
# Gives the agent host write access to one GitHub repo and clones it:
#   1. host creates (or reuses) a per-repo SSH key       (agentctl repo-key)
#   2. your local `gh` registers it as a write deploy key on the repo (idempotent)
#   3. host clones into ~/workspace/<name>                (agentctl clone)
# Usage: repo-add.sh "<ssm-exec command>" owner/repo
set -euo pipefail

exec_cmd=$1 repo=$2
read -r -a exec_argv <<<"$exec_cmd"

command -v gh >/dev/null || { echo "gh CLI not found (brew install gh && gh auth login)" >&2; exit 1; }

pubkey=$("${exec_argv[@]}" agentctl repo-key "$repo" | grep '^ssh-ed25519')
key_body=$(cut -d' ' -f1-2 <<<"$pubkey")

if grep -qF "$key_body" <<<"$(gh api "repos/$repo/keys" --jq '.[].key')"; then
  echo "deploy key already registered on $repo"
else
  gh repo deploy-key add - --allow-write --title "remote-agent (aws)" -R "$repo" <<<"$pubkey"
fi

"${exec_argv[@]}" agentctl clone "$repo"
