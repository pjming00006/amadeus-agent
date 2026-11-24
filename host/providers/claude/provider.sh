# shellcheck shell=bash
# Claude Code provider: subscription login + Remote Control server mode,
# so sessions can be started and driven from the Claude mobile app.
#
# Settings (agent_settings in Terraform):
#   spawn            same-dir | worktree | session   (default same-dir)
#   capacity         max concurrent sessions          (default 4)
#   name             name shown in the Claude app     (default remote-agent)
#   permission_mode  passed to --permission-mode      (default: Claude's own default)
#   chat_permission_mode  permission mode for Telegram chats (default auto: nobody
#                         is there to approve tool use, so Claude's classifier decides)
#
# Docs: https://code.claude.com/docs/en/remote-control

provider_install() {
  if ! command -v claude >/dev/null 2>&1; then
    curl -fsSL https://claude.ai/install.sh | bash
  fi
  claude --version
  # Remote Control refuses API-key auth; make sure none leaks in.
  if grep -qE 'ANTHROPIC_(API_KEY|AUTH_TOKEN)' ~/.bashrc ~/.profile 2>/dev/null; then
    echo "warning: ANTHROPIC_API_KEY/AUTH_TOKEN set in shell profile; Remote Control needs subscription login" >&2
  fi
}

provider_login() {
  echo "== Step 1/2: sign in with your Claude subscription."
  echo "   Copy the URL into your laptop browser, then paste the code back here."
  claude auth login
  echo
  echo "== Step 2/2: one-time Remote Control prompts."
  echo "   Answer 'y' to 'Enable Remote Control?' and to trusting $(workdir)."
  echo "   When it shows the session URL / QR code, press Ctrl-C. The service takes over from there."
  cd "$(workdir)" || return
  claude remote-control --name "$(setting name remote-agent)" --spawn "$(setting spawn same-dir)" || true
}

provider_status() {
  [ -f "$HOME/.claude/.credentials.json" ] || { echo "claude: not logged in"; return 1; }
  claude auth status --text 2>/dev/null || echo "claude: credentials present"
}

provider_serve() {
  cd "$(workdir)" || return
  local args=(
    remote-control
    --name "$(setting name remote-agent)"
    --spawn "$(setting spawn same-dir)"
    --capacity "$(setting capacity 4)"
  )
  local pm; pm=$(setting permission_mode "")
  [ -n "$pm" ] && args+=(--permission-mode "$pm")
  unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL
  claude "${args[@]}"
}

# Newest write to any session transcript, i.e. the last time a session did anything.
provider_last_activity() {
  find "$HOME/.claude/projects" -name '*.jsonl' -printf '%T@\n' 2>/dev/null | sort -n | tail -1 | cut -d. -f1
}

# One Telegram chat turn (host/lib/telegram_bridge.py): message on stdin,
# optional conversation ID to continue; prints {"session_id","text","error"}.
provider_chat() {
  cd "$(workdir)" || return
  local msg; msg=$(cat)
  local args=(-p "$msg" --output-format json --permission-mode "$(setting chat_permission_mode auto)")
  [ -n "${1:-}" ] && args+=(--resume "$1")
  [ -n "${RA_INSTRUCTIONS:-}" ] && args+=(--append-system-prompt "$RA_INSTRUCTIONS")
  unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL
  claude "${args[@]}" | jq -c '{session_id, text: .result, error: (if .is_error then (.result // .subtype) else null end)}'
}
