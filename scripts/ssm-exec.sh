#!/usr/bin/env bash
# Runs a shell command on the host (as root) through SSM Run Command, waits,
# prints its stdout/stderr, and exits non-zero if it failed or is still running after an hour.
# Usage: ssm-exec.sh <aws-cli> <region> <instance-id> <command...>
set -euo pipefail
python=$("$(dirname "$0")/dev-python.sh")

aws=$1 region=$2 id=$3; shift 3
export AWS_PAGER=""   # AWS CLI v2 pages terminal output by default; these calls must not wait for less
cmd="$*"
params=$("$python" -c 'import json,sys; print(json.dumps({"commands": [sys.argv[1]]}))' "$cmd")

cid=$("$aws" --region "$region" ssm send-command --instance-ids "$id" \
  --document-name AWS-RunShellScript --parameters "$params" \
  --query Command.CommandId --output text)

# Poll until the command ends. `aws ssm wait command-executed` gives up after ~100 s, so a longer
# `agentctl update` was reported as failed while it was still running. Cap: SSM's own 1 h default timeout.
status=Pending
for _ in $(seq 720); do
  # Right after send-command the invocation may not exist yet: treat that as still pending.
  status=$("$aws" --region "$region" ssm get-command-invocation --command-id "$cid" --instance-id "$id" \
    --query Status --output text 2>/dev/null) || status=Pending
  case "$status" in Pending|InProgress|Delayed|Cancelling) sleep 5 ;; *) break ;; esac
done
"$aws" --region "$region" ssm get-command-invocation --command-id "$cid" --instance-id "$id" \
  --query StandardOutputContent --output text
err=$("$aws" --region "$region" ssm get-command-invocation --command-id "$cid" --instance-id "$id" \
  --query StandardErrorContent --output text)
[ -n "$err" ] && [ "$err" != "None" ] && printf '%s\n' "$err" >&2
[ "$status" = Success ] || { echo "ssm command $status: $cmd" >&2; exit 1; }
