#!/usr/bin/env bash
# Laptop-side: create (or rotate) the HMAC key that signs Telegram approvals for emails to people off
# the ra-email allowlist. The key is generated on the host by root (`ra-email --new-approval-key`, refused
# for the agent user), written to /srv/agent/secrets/approval.key (root 0600) and printed once; this
# script captures it and stores it as a SecureString that only the wake-bot Lambda may read (the host
# role is denied it, terraform/modules/wake-bot/chat.tf). It's never shown or written to disk here.
# Generating it on the host keeps it out of the SSM command's parameters, which reach the instance
# through a channel the instance role (and so the agent) could poll.
#
# Usage: email-approval-key.sh <aws-cli> <region> <instance-id> <wake-secrets-prefix>
set -euo pipefail

aws=$1 region=$2 id=$3 prefix=$4
[ -n "$prefix" ] || { echo "error: wake bot not deployed yet (run make apply)" >&2; exit 1; }

key=$("$(dirname "$0")/ssm-exec.sh" "$aws" "$region" "$id" "/usr/local/bin/ra-email --new-approval-key") || {
  echo "error: the host couldn't make a key. Is the host running with this version deployed (/deploy)?" >&2
  exit 1
}
key=$(printf '%s' "$key" | tr -d '[:space:]')
[[ "$key" =~ ^[0-9a-f]{64}$ ]] || { echo "error: the host didn't return a key; deploy this version first" >&2; exit 1; }

tmp=$(umask 077; mktemp)
trap 'rm -f "$tmp"' EXIT
python3 -c 'import json,sys; print(json.dumps({"Name": sys.argv[1], "Type": "SecureString", "Overwrite": True, "Value": sys.stdin.read().strip()}))' \
  "$prefix/email-approval-key" <<<"$key" >"$tmp"
unset key
"$aws" --region "$region" ssm put-parameter --cli-input-json "file://$tmp" >/dev/null ||
  { echo "error: could not store $prefix/email-approval-key; run this again (the host has a new key now)" >&2; exit 1; }
echo "stored $prefix/email-approval-key (Lambda-only) and /srv/agent/secrets/approval.key on the host (root only)"
echo "Approvals tapped before this no longer work; ask the agent to propose those emails again."
