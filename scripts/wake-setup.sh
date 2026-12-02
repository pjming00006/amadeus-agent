#!/usr/bin/env bash
# Laptop-side setup for the wake bot (terraform/modules/wake-bot).
# Secrets go straight into SSM SecureString parameters; nothing is written to
# disk or printed. Safe to re-run: existing secrets are reused.
#
# Usage: wake-setup.sh <aws-cli> <region> <function-url> <secrets-prefix> telegram [--new-token]
#        wake-setup.sh <aws-cli> <region> <function-url> <secrets-prefix> shortcut [--rotate]
#        wake-setup.sh <aws-cli> <region> <function-url> <secrets-prefix> github-pr-token
#        wake-setup.sh <aws-cli> <region> <function-url> <secrets-prefix> github-app
#        wake-setup.sh <aws-cli> <region> <function-url> <wake-secrets-prefix> github-repo-admin-token
set -euo pipefail

aws=$1 region=$2 url=${3%/} prefix=$4 cmd=${5:-} flag=${6:-}
export AWS_PAGER=""   # AWS CLI v2 pages terminal output by default; these calls must not wait for less
[ -n "$url" ] && [ -n "$prefix" ] || { echo "error: wake bot not deployed yet (run make apply)" >&2; exit 1; }

get_secret() {
  "$aws" --region "$region" ssm get-parameter --name "$prefix/$1" --with-decryption \
    --query Parameter.Value --output text 2>/dev/null || true
}

# Value arrives on stdin and goes to SSM through a 0600 temp file, so it never
# appears in a process list or shell history.
put_secret() {
  local name=$1 tmp rc=0
  tmp=$(umask 077; mktemp)
  python3 -c 'import json,sys; print(json.dumps({"Name": sys.argv[1], "Type": "SecureString", "Overwrite": True, "Value": sys.stdin.read().rstrip("\n")}))' \
    "$prefix/$name" >"$tmp"
  "$aws" --region "$region" ssm put-parameter --cli-input-json "file://$tmp" >/dev/null || rc=$?
  rm -f "$tmp"
  [ "$rc" -eq 0 ] || { echo "error: could not store $prefix/$name" >&2; exit 1; }
  echo "stored $prefix/$name"
}

random_secret() { python3 -c 'import secrets; print(secrets.token_urlsafe(32))'; }

# telegram_api METHOD JSON: calls the Bot API with the token from SSM, keeping
# the token out of argv (curl reads the URL from a process-substitution config).
telegram_api() {
  local token=$1 method=$2 body=$3
  curl -fsS -K <(printf 'url = "https://api.telegram.org/bot%s/%s"\n' "$token" "$method") \
    -H 'Content-Type: application/json' --data @- <<<"$body"
}

setup_telegram() {
  local token webhook_secret
  token=$(get_secret telegram-bot-token)
  if [ -z "$token" ] || [ "$flag" = --new-token ]; then
    echo "Paste the bot token from @BotFather (input hidden):"
    read -rs token
    echo
    [[ "$token" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || { echo "error: that doesn't look like a bot token" >&2; exit 1; }
    put_secret telegram-bot-token <<<"$token"
  else
    echo "using the bot token already in SSM (pass --new-token to replace it)"
  fi

  webhook_secret=$(get_secret telegram-webhook-secret)
  if [ -z "$webhook_secret" ] || [ "$flag" = --new-webhook-secret ]; then
    webhook_secret=$(random_secret)
    put_secret telegram-webhook-secret <<<"$webhook_secret"
  fi

  local me
  me=$(telegram_api "$token" getMe '{}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["result"]["username"])')

  # allowed_updates: keep in step with ALLOWED_UPDATES in the Lambda's handler.py (a test checks).
  telegram_api "$token" setWebhook "$(printf '{"url":"%s/telegram","secret_token":"%s","allowed_updates":["message","callback_query","message_reaction"],"drop_pending_updates":true}' \
    "$url" "$webhook_secret")" >/dev/null
  # The menu comes from MENU in the Lambda's commands.py (stdlib only, so -I is safe).
  telegram_api "$token" setMyCommands "$(python3 -I "$(dirname "$0")/../terraform/modules/wake-bot/src/commands.py")" >/dev/null
  echo "webhook registered for @$me -> $url/telegram"

  # The allowlist steps are only needed the first time (no user IDs yet).
  local tfvars=terraform/envs/prod/terraform.tfvars
  if grep -Eq '^[[:space:]]*telegram_user_ids[[:space:]]*=[[:space:]]*\[[[:space:]]*"' "$tfvars" 2>/dev/null; then
    echo "allowlist already set in $tfvars: nothing else to do (send /status to @$me to check)."
    return
  fi
  cat <<EOF

First-time setup (only until your Telegram user ID is on the allowlist):
  1. In Telegram, open https://t.me/$me and send /status.
  2. The bot replies with your user ID.
  3. Add it to $tfvars:  telegram_user_ids = ["<id>"]
  4. make apply, then send /status again.
EOF
}

setup_shortcut() {
  local token
  token=$(get_secret wake-token)
  if [ -z "$token" ] || [ "$flag" = --rotate ]; then
    token=$(random_secret)
    put_secret wake-token <<<"$token"
  fi
  if command -v pbcopy >/dev/null; then
    printf '%s' "$token" | pbcopy
    echo "wake token copied to the clipboard (not printed)."
  else
    echo "no pbcopy here; read it with: aws ssm get-parameter --with-decryption --name $prefix/wake-token" >&2
  fi
  cat <<EOF

iOS Shortcut "Wake agent" (README: "Waking from your phone"):
  URL:     $url/shortcut?action=wake      (also: status, sleep)
  Method:  GET
  Header:  X-Wake-Token = <paste from clipboard>
EOF
}

# Fine-grained GitHub token the host's dev jobs use to open PRs and post reviews
# (host/lib/dev_jobs.py). Pushes still go through each repo's deploy key.
setup_github_pr_token() {
  echo "Create a fine-grained token at https://github.com/settings/personal-access-tokens/new"
  echo "  Repository access: only the repos the agent works on (e.g. remote-agent)"
  echo "  Permissions: Pull requests = Read and write, Contents = Read-only (opening a PR needs it;"
  echo "  Metadata = Read-only is added). Nothing else."
  echo "  Expiration: keep it short (e.g. 30-90 days); re-run this target with a new token when it expires."
  echo "Note: every agent on the host can read this token, and PRs and reviews it posts show you as the"
  echo "author. With only this permission it can't push code or merge PRs."
  printf 'Paste the token (input hidden): '
  local token
  read -rs token
  echo
  [[ "$token" =~ ^github_pat_[A-Za-z0-9_]+$ ]] || { echo "error: that doesn't look like a fine-grained token (github_pat_...)" >&2; exit 1; }
  put_secret github-pr-token <<<"$token"
}

# GitHub App the host's dev jobs authenticate as, so PRs, reviews and commits show up as
# "<app-slug>[bot]" instead of you (host/lib/dev_jobs.py). Takes precedence over github-pr-token.
setup_github_app() {
  echo "Create the App first (README: \"Dev jobs\"): GitHub Settings -> Developer settings -> GitHub Apps -> New."
  echo "  Webhook: off. Repository permissions: Pull requests = Read and write, Contents = Read-only,"
  echo "  Metadata = Read-only. Nothing else. Then generate a private key (.pem) on the App's page."
  local app_id pem
  printf "App ID (the number on the App's General page): "
  read -r app_id
  [[ "$app_id" =~ ^[0-9]+$ ]] || { echo "error: the App ID is a number" >&2; exit 1; }
  printf 'Path to the downloaded private key (.pem): '
  read -r pem
  pem=${pem/#\~/$HOME}
  [ -f "$pem" ] && [ -r "$pem" ] || { echo "error: can't read that file" >&2; exit 1; }
  grep -q -- '-----BEGIN .*PRIVATE KEY-----' "$pem" || { echo "error: that doesn't look like a PEM private key" >&2; exit 1; }
  put_secret github-app-id <<<"$app_id"
  put_secret github-app-private-key <"$pem"
  cat <<EOF

Next: on the App's page -> Install App -> your account -> "Only select repositories", and pick only
the repos the agent works on. Any agent on the host can read this key, so keep the App's permissions
minimal. You can delete the downloaded .pem now. Optionally drop the PAT fallback:
  aws ssm delete-parameter --name $prefix/github-pr-token   (then revoke the token on GitHub)
EOF
}

# Admin token the wake-bot Lambda uses to create a new private repo after the owner taps Create under an
# ra-repo request (terraform/modules/wake-bot/src/repo_create.py). It can delete repos if leaked, so it lives
# only in the Lambda's prefix, which the host role is denied (wake-bot chat.tf lambda_only_secrets).
setup_github_repo_admin_token() {
  case "$prefix" in */secrets) ;; *) echo "error: expected the wake bot's secrets prefix, got $prefix" >&2; exit 1 ;; esac
  echo "Create a fine-grained token at https://github.com/settings/personal-access-tokens/new"
  echo "  Resource owner: your GitHub user account. Repository access: All repositories."
  echo "  Repository permissions: Administration = Read and write (Metadata = Read-only is added). Nothing else."
  echo "  Expiration: set one (e.g. 90 days); re-run this target with a new token before it expires."
  echo "It could delete or change any of your repos if it leaked, so it's stored only where the wake-bot"
  echo "Lambda can read it, never on the host. The Lambda uses it for exactly: GET /user, GET /repos/<you>/<name>"
  echo "(must not exist), POST /user/repos (private), POST /repos/<you>/<name>/keys (the host's deploy key)."
  printf 'Paste the token (input hidden): '
  local token
  read -rs token
  echo
  [[ "$token" =~ ^github_pat_[A-Za-z0-9_]+$ ]] || { echo "error: that doesn't look like a fine-grained token (github_pat_...)" >&2; exit 1; }
  put_secret github-repo-admin-token <<<"$token"
}

case "$cmd" in
  telegram) setup_telegram ;;
  shortcut) setup_shortcut ;;
  github-pr-token) setup_github_pr_token ;;
  github-app) setup_github_app ;;
  github-repo-admin-token) setup_github_repo_admin_token ;;
  *) echo "usage: $0 <aws> <region> <url> <prefix> {telegram [--new-token]|shortcut [--rotate]|github-pr-token|github-app|github-repo-admin-token}" >&2; exit 2 ;;
esac
