#!/usr/bin/env bash
# Gives root's app runner (host/bin/ra-app) its own READ-ONLY deploy key on one app's repo, then asks
# for the first commit to pin:
#   1. host creates (or reuses) /srv/agent/secrets/ra-app/<app>/deploy_key   (ra-app --key, root only)
#   2. your local `gh` registers it as a read-only deploy key on the manifest's repo (idempotent)
#   3. host fetches origin and proposes the newest commit in Telegram        (ra-app <app> update)
# This is not the agent's key from `make repo-add` (write access, in ~/.ssh where the agent could swap it):
# root never uses files the agent can change.
# Usage: app-add.sh "<ssm-exec command>" <app>
set -euo pipefail

exec_cmd=$1 app=$2
read -r -a exec_argv <<<"$exec_cmd"
[[ "$app" =~ ^[A-Za-z][A-Za-z0-9_-]{0,39}$ ]] || { echo "error: APP must be an app name (host/apps/<app>.json)" >&2; exit 1; }
command -v gh >/dev/null || { echo "gh CLI not found (brew install gh && gh auth login)" >&2; exit 1; }

out=$("${exec_argv[@]}" /usr/local/bin/ra-app --key "$app")
repo=$(sed -n 's/^repo: //p' <<<"$out")
pubkey=$(grep '^ssh-ed25519' <<<"$out")
[ -n "$repo" ] && [ -n "$pubkey" ] || { echo "error: unexpected answer from the host: $out" >&2; exit 1; }
key_body=$(cut -d' ' -f1-2 <<<"$pubkey")

if grep -qF "$key_body" <<<"$(gh api "repos/$repo/keys" --jq '.[].key')"; then
  echo "read-only deploy key already registered on $repo"
else
  gh repo deploy-key add - --title "remote-agent ra-app $app (read-only)" -R "$repo" <<<"$pubkey"
fi

"${exec_argv[@]}" /usr/local/bin/ra-app "$app" update
echo "Next: tap Approve in Telegram, then store the secrets: make app-secret APP=$app NAME=<name> FILE=<path>"
"${exec_argv[@]}" /usr/local/bin/ra-app "$app" status
