#!/usr/bin/env bash
# One Telegram /deploy, run by CodeBuild. Lives in the deployer stack (applied
# from the laptop only), never in the commit being deployed.
#   per build:   SHA (7-40 hex), NOW (1 = restart right away if needed), CHAT_ID
#   per project: REPO, STATE_BUCKET, PARAM_PREFIX, BOT_TOKEN_PARAM, ACTIVITY_BUCKET
set -euo pipefail

GITHUB_HOST_KEY="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
stage="starting" detail="" short=${SHA:0:7} full="" last="" mode="" status="" woke=0
build_url="https://${AWS_REGION}.console.aws.amazon.com/codesuite/codebuild/projects/${CODEBUILD_BUILD_ID%%:*}/build/${CODEBUILD_BUILD_ID/:/%3A}/?region=${AWS_REGION}"

param() { aws ssm get-parameter --name "$1" --with-decryption --query Parameter.Value --output text; }

# The last Telegram deploy into $last. Empty only on ParameterNotFound (no deploy yet): any other SSM error
# fails, because an empty last-sha makes check-commits.sh check only the target.
read_last() {
  local err rc=0
  err=$(mktemp)
  last=$(param "$PARAM_PREFIX/last-sha" 2>"$err") || rc=$?
  if [ "$rc" -ne 0 ]; then
    last=""
    if grep -q '(ParameterNotFound)' "$err"; then rc=0; else cat "$err" >&2; fi
  fi
  rm -f "$err"
  return "$rc"
}

# Sends a sendMessage JSON payload to Telegram; the bot token stays out of argv.
send_payload() {
  local token
  token=$(param "$BOT_TOKEN_PARAM") || return 0
  curl -fsS -o /dev/null -K <(printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$token") \
    -H 'Content-Type: application/json' --data @- <<<"$1" || echo "telegram notify failed" >&2
}

# The result message: done|failed. deploy_notice.py (embedded like check-commits.sh) builds it for a phone
# (where it stopped, why, what state that leaves; what restarted or restarts later). If it can't, a short
# plain fallback still says the outcome.
notify_result() {
  local payload sha="${full:-$SHA}" title="❌ Deploy failed: $short"
  if [ "$1" = "done" ]; then title="✅ Deployed $short"; fi
  [[ "$sha" =~ ^[0-9a-f]{7,40}$ ]] || sha=""  # don't echo a bad value: it may not be what the bot sent
  payload=$(python3 /tmp/deploy_notice.py "$1" --chat "$CHAT_ID" --sha="$sha" --last="$last" \
    --mode="$mode" --stage="$stage" --detail="$detail" --status="$status" --commits /tmp/commits.txt \
    --plan /tmp/plan.txt --host /tmp/host_out.txt --seconds "$SECONDS" --log "$build_url" --woke "$woke") ||
    payload=$(python3 -c 'import json,sys; t=sys.argv[2]; n=len(t.split("\n")[0].encode("utf-16-le"))//2; print(json.dumps({"chat_id": sys.argv[1], "text": t, "disable_web_page_preview": True, "entities": [{"type": "bold", "offset": 0, "length": n}]}))' \
      "$CHAT_ID" "$title
Log: $build_url") || return 0
  send_payload "$payload"
}

# One event in the owner's activity log (modules/wake-bot/activity.tf), so the agent on the host can see what
# became of a deploy: record OUTCOME SUBJECT [STAGE]. The event comes from activity_event.make() in the
# embedded copy of the schema (/tmp/activity/activity_event.py, the wake bot's src/ copy; ACTIVITY_LIB in
# tests/test_activity.py), its request id the full SHA (the Lambda resolves /deploy <short> to it too).
# Never fails the deploy.
record() {
  [ -n "${ACTIVITY_BUCKET:-}" ] || return 0
  local sha="${full:-$SHA}" out
  [[ "$sha" =~ ^[0-9a-f]{7,40}$ ]] || sha=""
  out=$(python3 -I -c '
import json, os, secrets, sys
sys.path.insert(0, os.environ.get("ACTIVITY_LIB") or "/tmp/activity")
import activity_event
outcome, sha, subject, stage, now = sys.argv[1:6]
ev = activity_event.make("deploy", "result", outcome, sha or None, "system", subject,
                         {"now": now == "1", "stage": stage or None})
print(activity_event.object_key(ev, secrets.token_hex(4)))
print(json.dumps(ev, ensure_ascii=True, separators=(",", ":")))
' "$1" "$sha" "$2" "${3:-}" "${NOW:-0}") || return 0
  tail -n +2 <<<"$out" >/tmp/activity.json
  aws s3api put-object --bucket "$ACTIVITY_BUCKET" --key "$(head -1 <<<"$out")" --content-type application/json \
    --body /tmp/activity.json >/dev/null 2>&1 || echo "activity record failed" >&2
}

finish() {
  local rc=$?
  [ "$rc" -eq 0 ] && return
  record failed "${short} failed while ${stage}" "$stage"
  notify_result failed
}
trap finish EXIT
# Say in the log which command stopped the build (set -e otherwise exits silently).
trap 'echo "deploy.sh: line $LINENO: \"$BASH_COMMAND\" exited with $? (stage: $stage)" >&2' ERR

# --- Commit --------------------------------------------------------------------
stage="checking the commit"
[[ "$CHAT_ID" =~ ^-?[0-9]+$ ]] || { echo "bad CHAT_ID" >&2; exit 1; }
# Don't echo a bad value: it may not be what the bot sent.
[[ "$SHA" =~ ^[0-9a-f]{7,40}$ ]] || { short="?"; detail="Not a commit hash."; exit 1; }
[ "$NOW" = 1 ] || NOW=0

mkdir -p ~/.ssh && chmod 700 ~/.ssh
(umask 077; param "$PARAM_PREFIX/secrets/github-deploy-key" >~/.ssh/deploy_key)
echo "github.com $GITHUB_HOST_KEY" >~/.ssh/known_hosts
export GIT_SSH_COMMAND="ssh -i $HOME/.ssh/deploy_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$HOME/.ssh/known_hosts"

git clone --quiet "git@github.com:$REPO.git" /tmp/src
cd /tmp/src
# An ambiguous short hash fails here instead of picking one of the matches.
full=$(git rev-parse --verify --quiet "$SHA^{commit}") || { detail="Commit $SHA not found (or ambiguous)."; exit 1; }
short=${full:0:7}
git merge-base --is-ancestor "$full" origin/main || { detail="$short is not on main."; exit 1; }
git checkout --quiet --detach "$full"
subject=$(git log -1 --format=%s)

read_last || { detail="Can't read the last deploy from SSM, so the commits can't be checked.
Try again, or deploy from the laptop (make deploy)."; exit 1; }
# What ships, for the result message: the first-parent commits since the last deploy (merge commits carry
# the PR title), else the target itself. mode: same (redeploy) or older (rollback).
log_format='--format=%H%x1f%s%x1f%b%x1e'
if [ -n "$last" ] && git cat-file -e "$last^{commit}" 2>/dev/null && [ "$(git rev-list --count "$last..$full")" -gt 0 ]; then
  git log --first-parent "$log_format" "$last..$full" >/tmp/commits.txt
else
  git log -1 "$log_format" "$full" >/tmp/commits.txt
  if [ "$last" = "$full" ]; then
    mode=same
  elif [ -n "$last" ] && git merge-base --is-ancestor "$full" "$last" 2>/dev/null; then
    mode=older
  fi
fi

# Only commits you merged on GitHub (check-commits.sh says which and why). ALLOWED: the full SHAs you let
# through from the laptop (make deploy-allow); Telegram and the Lambda can't set it.
stage="checking it was merged on GitHub"
ALLOWED=$(param "$PARAM_PREFIX/allow-unsigned" 2>/dev/null) || ALLOWED=""
rc=0
check=$(ALLOWED="$ALLOWED" bash /tmp/check-commits.sh /tmp/web-flow.gpg "$full" "$last" origin/main) || rc=$?
echo "$check"
if [ "$rc" -eq 1 ]; then
  n=$(wc -l <<<"$check")
  detail="Not merged on GitHub (pushed straight to main):
$(head -5 <<<"$check")$([ "$n" -le 5 ] || echo "
…and $((n - 5)) more")
Review them, then from the laptop: make deploy-allow SHA=\"$(cut -d' ' -f1 <<<"$check" | paste -sd' ')\""
  exit 1
elif [ "$rc" -eq 3 ]; then
  detail=$check  # main was rewritten, or not on the first-parent line: the reason, then the laptop steps
  exit 1
elif [ "$rc" -ne 0 ]; then
  detail="Can't check the commits: ${check:-see the log}"
  exit 1
fi

# --- Terraform -----------------------------------------------------------------
stage="installing terraform"
v=$(tr -d '[:space:]' <.terraform-version)
[[ "$v" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { detail="Bad .terraform-version: $v"; exit 1; }
zip="terraform_${v}_linux_arm64.zip"
mkdir -p /tmp/tf && cd /tmp/tf
curl -fsSLO "https://releases.hashicorp.com/terraform/$v/$zip"
curl -fsSL -o SHA256SUMS "https://releases.hashicorp.com/terraform/$v/terraform_${v}_SHA256SUMS"
grep " $zip\$" SHA256SUMS | sha256sum -c -
python3 -c 'import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extract("terraform", ".")' "$zip"
chmod +x terraform
tf=/tmp/tf/terraform

stage="planning"
cd /tmp/src/terraform/envs/prod
(umask 077; param "$PARAM_PREFIX/prod-tfvars" >terraform.tfvars)
$tf init -input=false -no-color -backend-config="bucket=$STATE_BUCKET" -backend-config="region=$AWS_REGION" >/dev/null
$tf plan -input=false -no-color -out=tfplan
if ! detail=$($tf show -json tfplan | python3 -I /tmp/check_host_telegram.py 2>&1); then
  echo "$detail" >&2
  exit 1
fi
summary=$($tf show -json tfplan | python3 -c '
import json, sys
# The host bundle is content-addressed (its S3 key holds the hash), so every
# host/ change replaces this object. Replacing it is how host code ships.
REPLACEABLE = {"module.agent_host.aws_s3_object.host"}
plan = json.load(sys.stdin)
add = change = bundle = 0; gone = []
for rc in plan.get("resource_changes", []):
    a = rc["change"]["actions"]
    if "delete" in a and "create" in a and rc["address"] in REPLACEABLE: change += 1; bundle += 1
    elif "delete" in a: gone.append(rc["address"] + (" (replace)" if "create" in a else ""))
    elif "create" in a: add += 1
    elif "update" in a: change += 1
print(f"{add} to add, {change} to change, {len(gone)} to destroy")
for g in gone: print("  - " + g)
# For the result message (deploy_notice.py), which counts infra changes without the host bundle.
with open("/tmp/plan.txt", "w") as f:
    f.write(f"{add} to add, {change} to change, {len(gone)} to destroy\nbundle={bundle}\n")
')
echo "$summary"
if [[ "$summary" != *", 0 to destroy"* ]]; then
  detail="Plan: $summary
Destroying or replacing resources isn't allowed from Telegram. Deploy this from the laptop (make deploy)."
  exit 1
fi

stage="applying"
$tf apply -input=false -no-color tfplan

# --- Host ----------------------------------------------------------------------
stage="updating the host"
id=$($tf output -raw instance_id)
state=$(aws ec2 describe-instances --instance-ids "$id" --query 'Reservations[0].Instances[0].State.Name' --output text)
if [ "$state" = stopping ]; then
  aws ec2 wait instance-stopped --instance-ids "$id"
  state=stopped
fi
if [ "$state" = stopped ]; then
  aws ec2 start-instances --instance-ids "$id" >/dev/null
  woke=1
fi
aws ec2 wait instance-running --instance-ids "$id"

# Not `cmd="...$([ "$NOW" = 1 ] && echo ...)"`: under set -e that assignment
# exits the script silently when NOW=0.
# RA_DEPLOY_SHA: the host's deploy update / rollback events get the same request id (the full SHA).
cmd="RA_DEPLOY_SHA=$full agentctl update"
if [ "$NOW" = 1 ]; then cmd+=" --now"; fi
params=$(python3 -c 'import json,sys; print(json.dumps({"commands": [sys.argv[1]]}))' "$cmd")
# A just-started host is refused with InvalidInstanceId until its SSM agent is online (nothing was sent then):
# retry only that, every 10 s for about 5 min. `|| rc=$?` keeps a failed attempt away from set -e and the ERR trap.
send_err=$(mktemp)
for try in $(seq 0 30); do
  rc=0
  cid=$(aws ssm send-command --instance-ids "$id" --document-name AWS-RunShellScript --timeout-seconds 600 \
    --comment "telegram deploy $short" --parameters "$params" --query Command.CommandId --output text 2>"$send_err") || rc=$?
  cat "$send_err" >&2
  if [ "$rc" -eq 0 ]; then break; fi
  grep -q '(InvalidInstanceId)' "$send_err" || exit "$rc"
  if [ "$try" -eq 30 ]; then detail="The host didn't come online in SSM within 5 min."; exit "$rc"; fi
  sleep 10
done
status=Pending
for _ in $(seq 1 120); do
  sleep 10
  status=$(aws ssm get-command-invocation --command-id "$cid" --instance-id "$id" --query Status --output text 2>/dev/null) || status=Pending
  case "$status" in Pending | InProgress | Delayed) ;; *) break ;; esac
done
host_out() { aws ssm get-command-invocation --command-id "$cid" --instance-id "$id" --query "$1" --output text 2>/dev/null || true; }
host_out=$(host_out StandardOutputContent; host_out StandardErrorContent)
echo "$host_out"
# agentctl's log lines and its "RA_DEPLOY <what> <unit>" restart summary, for deploy_notice.py.
printf '%s\n' "$host_out" >/tmp/host_out.txt
if [ "$status" != Success ]; then
  exit 1
fi

aws ssm put-parameter --name "$PARAM_PREFIX/last-sha" --type String --overwrite --value "$full" >/dev/null
stage="done"
record "done" "${short} ${subject}"
notify_result "done"
