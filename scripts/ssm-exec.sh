#!/usr/bin/env bash
# Runs a shell command on the host (as root) through SSM Run Command, waits,
# prints its stdout/stderr, and exits non-zero if it failed.
# Usage: ssm-exec.sh <aws-cli> <region> <instance-id> <command...>
set -euo pipefail

aws=$1 region=$2 id=$3; shift 3
export AWS_PAGER=""   # AWS CLI v2 pages terminal output by default; these calls must not wait for less
cmd="$*"
params=$(python3 -c 'import json,sys; print(json.dumps({"commands": [sys.argv[1]]}))' "$cmd")

cid=$("$aws" --region "$region" ssm send-command --instance-ids "$id" \
  --document-name AWS-RunShellScript --parameters "$params" \
  --query Command.CommandId --output text)

"$aws" --region "$region" ssm wait command-executed --command-id "$cid" --instance-id "$id" 2>/dev/null || true
read -r status <<<"$("$aws" --region "$region" ssm get-command-invocation --command-id "$cid" --instance-id "$id" --query Status --output text)"
"$aws" --region "$region" ssm get-command-invocation --command-id "$cid" --instance-id "$id" \
  --query StandardOutputContent --output text
err=$("$aws" --region "$region" ssm get-command-invocation --command-id "$cid" --instance-id "$id" \
  --query StandardErrorContent --output text)
[ -n "$err" ] && [ "$err" != "None" ] && printf '%s\n' "$err" >&2
[ "$status" = Success ] || { echo "ssm command $status: $cmd" >&2; exit 1; }
