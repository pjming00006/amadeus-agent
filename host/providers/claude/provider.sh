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
#   review_model     model for the dev-job reviewer (defaults to claude-opus-5-5).
#                    Set "default" to use Claude's own default model.
#   tool_trace       on | off (default on): the tool trace hooks (tool_hook.py) in settings.json
#
# Docs: https://code.claude.com/docs/en/remote-control

# Accounts (lib/accounts.py): CLAUDE_CONFIG_DIR moves everything Claude Code keeps per user:
# .credentials.json, settings.json, CLAUDE.md, projects/ (session transcripts), history, and
# also the ~/.claude.json state file (onboarding, trust, oauthAccount), which then lives
# inside the dir. That's why the default account runs with the variable unset.
# shellcheck disable=SC2034 # read by lib/accounts.py
ACCOUNT_ENV=CLAUDE_CONFIG_DIR
# shellcheck disable=SC2034 # routing and accounts read this capability
ACCOUNT_BINDINGS=multi
# shellcheck disable=SC2034 # read by lib/accounts.py
ACCOUNT_DIR=.claude
ACCOUNT_CREDENTIALS=.credentials.json
# Repo skills (host/skills/<name>/) go into <account dir>/skills/<name> (lib/skills.py, agentctl install).
# shellcheck disable=SC2034 # read by lib/skills.py
SKILLS_DIR=skills

CLAUDE_RELEASES=https://downloads.claude.ai/claude-code-releases
CLAUDE_PIN="$(dirname "${BASH_SOURCE[0]}")/cli-pin.json"

provider_install() {
  if ! command -v claude >/dev/null 2>&1; then
    claude_install_pinned
  fi
  claude --version
  # Remote Control refuses API-key auth; make sure none leaks in.
  if grep -qE 'ANTHROPIC_(API_KEY|AUTH_TOKEN)' ~/.bashrc ~/.profile 2>/dev/null; then
    echo "warning: ANTHROPIC_API_KEY/AUTH_TOKEN set in shell profile; Remote Control needs subscription login" >&2
  fi
  claude_tool_hooks || echo "warning: couldn't set up the tool trace hooks (non-fatal)" >&2
}

# First install (or a reinstall after ~/.local/bin/claude is removed): the version pinned in cli-pin.json,
# its sha256 checked before it runs (scripts/cli-pin.py; README "Agent CLI versions"). As in Anthropic's
# install.sh, the verified binary then runs `claude install`, which sets up ~/.local/bin/claude. After
# that Claude Code's own auto-updater keeps it current (it checks its release manifest itself), as
# Claude Code expects: the pin fixes what a new or rebuilt host starts from, not the running version.
claude_install_pinned() {
  local platform version sha tmp rc=0
  case "$(uname -m)" in
    aarch64 | arm64) platform=linux-arm64 ;;
    x86_64 | amd64) platform=linux-x64 ;;
    *) echo "claude: no pinned build for $(uname -m)" >&2; return 1 ;;
  esac
  version=$(cli_pin "$CLAUDE_PIN" version) && sha=$(cli_pin "$CLAUDE_PIN" "$platform") || return 1
  echo "installing claude $version (pinned, sha256 checked)"
  tmp=$(mktemp -d)
  if pinned_download "$CLAUDE_RELEASES/$version/$platform/claude" "$sha" "$tmp/claude"; then
    chmod 755 "$tmp/claude"
    (cd "$tmp" && ./claude install "$version") || rc=1
  else
    rc=1
  fi
  rm -rf "$tmp"
  return $rc
}

# Tool trace events (lib/tracing/tracing.py, docs/ARCHITECTURE.md "Tracing"): tool_hook.py on PreToolUse/PostToolUse/
# PostToolUseFailure plus PermissionRequest/PermissionDenied/Stop/SubagentStop/SessionEnd (denied and
# unfinished calls), added to the account's settings.json with every
# other key kept (idempotent). install runs on the default account; another account's settings.json
# is a symlink to it (provider_account_setup), so every account and Remote Control get them.
# agent_settings.tool_trace = "off" takes them out again.
claude_tool_hooks() {
  local dir action=install
  dir=$(account_dir) || return 1
  [ "$(setting tool_trace on)" = off ] && action=uninstall
  python3 -I "$(dirname "${BASH_SOURCE[0]}")/tool_hook.py" "$action" "$dir/settings.json"
}

provider_login() {
  echo "== Step 1/2: sign in with your Claude subscription (account: ${RA_ACCOUNT:-default})."
  echo "   Copy the URL into your laptop browser, then paste the code back here."
  echo "   Use a private browser window if your browser is signed in to another Claude account."
  unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL
  claude auth login
  echo
  # Remote Control only runs on one account (agentctl: agent_settings.remote_control_account).
  if [ "${RA_LOGIN_SERVE:-}" != 1 ]; then
    echo "== Done. Remote Control stays on its own account; this one serves chats, tasks and jobs."
    return 0
  fi
  echo "== Step 2/2: one-time Remote Control prompts."
  echo "   Answer 'y' to 'Enable Remote Control?' and to trusting $(workdir)."
  echo "   When it shows the session URL / QR code, press Ctrl-C. The service takes over from there."
  cd "$(workdir)" || return
  claude remote-control --name "$(setting name remote-agent)" --spawn "$(setting spawn same-dir)" || true
}

provider_status() {
  local dir; dir=$(account_dir) || return 1
  [ -f "$dir/$ACCOUNT_CREDENTIALS" ] || { echo "claude (${RA_ACCOUNT:-default}): not logged in"; return 1; }
  claude auth status --text 2>/dev/null || echo "claude (${RA_ACCOUNT:-default}): credentials present"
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

# What this provider supports (vocabulary: host/lib/chat/chat_files.py FEATURES). Images and
# documents: the bridge names the saved file's path in the message and Claude's Read tool opens
# images and PDFs (text files too) from a local path. usage: providers/claude/usage.py.
provider_features() { echo "images documents usage"; }

# A new non-default account dir gets the default account's non-secret setup as symlinks (lib/common.sh
# share_into): global CLAUDE.md (-> ~/agent-memory/INSTRUCTIONS.md), settings.json (permissions,
# autoMemoryDirectory = the shared ~/agent-memory, the tool trace hooks), skills, agents, commands. Never the login
# (.credentials.json) or the .claude.json state (it holds the signed-in account).
provider_account_setup() {
  share_into CLAUDE.md settings.json skills agents commands
}

# Claude Code has its own auto-memory; agentctl install points its autoMemoryDirectory
# at the shared ~/agent-memory, so the bridge doesn't add lib/prompts/agent-memory.md for it.
provider_native_memory() { :; }

# Newest write to any session transcript, i.e. the last time a session did anything.
provider_last_activity() {
  local dir; dir=$(account_dir) || return 1
  find "$dir/projects" -name '*.jsonl' -printf '%T@\n' 2>/dev/null | sort -n | tail -1 | cut -d. -f1
}

# One headless turn for the Telegram bridge and dev jobs (host/lib/): message on
# stdin, optional conversation ID to continue; prints {"session_id","text","error","metrics"}
# (+ "limited"/"resets" on a usage limit, see claude_chat_json). RA_TRACE_ID (the bridge's or
# job runner's trace id) is inherited by claude and its Bash tool, so `sudo ra-*` can log it.
# RA_WORKDIR overrides the directory (a dev job's worktree); RA_READONLY=1 takes
# away the file-editing tools (the job reviewer). The message goes to claude on stdin, not in argv, whose
# single-argument limit (128 KiB on Linux) a long message exceeds (a Switch model ▸ handoff carries up to ~400K
# chars of history: lib/chat/chat_handoff.py).

CLAUDE_MODEL_REFUSAL="^(There.s|There is) an issue with the selected model|^Model .+ (is not (available|supported)|is not allowed)|^API Error: (400|403|404) .*([Mm]odel not found|do not have access to (the |this )?model|model_not_found|not_found_error.*model:)"
CLAUDE_MAIN_MODELS_JQ='def main_models:
  [.[] | objects | select(.type == "assistant" and .parent_tool_use_id == null and .agent_id == null and .error == null)
   | .message? | objects | .model | select(type == "string" and length > 0 and . != "<synthetic>")] | unique;'

claude_probe_is_unmanaged() {
  # Non-interactive safe mode and disableAllHooks both leave managed hooks active.
  # On Linux, refuse the system policy directory and any saved remote policy.
  # Only a recognized individual subscription can rule out newly fetched policy.
  # https://code.claude.com/docs/en/server-managed-settings#platform-availability
  python3 -I - "$1" "$2" <<'PY'
import json
import sys
import time
from pathlib import Path

config, system_policy = map(Path, sys.argv[1:])
for path in (system_policy, config / "remote-settings.json", Path.home() / ".config/anthropic"):
    try:
        path.lstat()
    except FileNotFoundError:
        continue
    except OSError:
        sys.exit(1)
    sys.exit(1)

try:
    oauth = json.loads((config / ".credentials.json").read_text())["claudeAiOauth"]
    scopes = oauth["scopes"]
    # Avoid changing credentials during the check by entering the CLI's refresh window.
    eligible = (oauth["subscriptionType"] in ("pro", "max")
                and isinstance(oauth["accessToken"], str) and bool(oauth["accessToken"])
                and oauth["expiresAt"] > (time.time() + 300) * 1000
                and isinstance(scopes, list) and "user:inference" in scopes)
except (OSError, ValueError, KeyError, TypeError):
    sys.exit(1)
sys.exit(0 if eligible else 1)
PY
}

CLAUDE_NO_TOOL_ARGS=(--safe-mode --tools "" --permission-mode dontAsk --strict-mcp-config --setting-sources ""
  --settings '{"disableAllHooks":true,"disableClaudeAiConnectors":true,"fallbackModel":[]}')

provider_chat_no_tools() {
  local dir CLAUDE_NO_TOOLS=1 CLAUDE_SUB_RESUME=${1:-}
  dir=$(account_dir) || return 1
  # Managed hooks can still run in safe mode. Fail closed as for model probes.
  if ! claude_probe_is_unmanaged "$dir" /etc/claude-code; then
    provider_start_failed "this login couldn't be checked for managed hooks"
    return
  fi
  provider_chat "$@"
}

provider_probe_model() {
  local model=$1 dir out err rc=0 observed
  local binding=(env -u CLAUDE_CONFIG_DIR)
  local substitution="restricted by your organization.s settings|not in your organization.s allowed models"
  dir=$(account_dir) || return 1
  if [ -n "${CLAUDE_CONFIG_DIR:-}" ]; then
    [ "$CLAUDE_CONFIG_DIR" = "$dir" ] || return 4
    binding=(env "CLAUDE_CONFIG_DIR=$dir")
  else
    # The default account uses Claude's default layout, including ~/.claude.json.
    [ "$dir" = "$HOME/$ACCOUNT_DIR" ] || return 4
  fi
  # 4 = skipped: managed policy (Team/Enterprise) or an unrecognized login. No pinned-CLI flag turns off
  # managed hooks, so the CLI doesn't start; the launch-failure path reports a refused model later.
  claude_probe_is_unmanaged "$dir" /etc/claude-code || return 4
  err=$(mktemp .model-probe.XXXXXX) || return 1
  unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL
  # Use the config directory checked above even for the default binding. Claude can still reread
  # its credentials and discover managed settings at startup.
  out=$("${binding[@]}" claude "${CLAUDE_NO_TOOL_ARGS[@]}" -p "Reply with OK." --model "$model" \
    --output-format stream-json --verbose --max-turns 1 --no-session-persistence 2>"$err") || rc=$?
  if grep -Eiq "$CLAUDE_MODEL_REFUSAL|$substitution" "$err" ||
      jq -es --arg refusal "$CLAUDE_MODEL_REFUSAL" --arg substitution "$substitution" '
        any(.[]; (.type == "result" and .is_error == true and
            any(.result, .errors[]?; type == "string" and test($refusal; "i"))) or
          (.type == "system" and any(.. | strings; test($substitution; "i"))))' >/dev/null 2>&1 <<<"$out"; then
    rm -f "$err"
    return 3
  fi
  rm -f "$err"
  [ "$rc" = 0 ] || return 1
  observed=$(jq -esr "$CLAUDE_MAIN_MODELS_JQ"'
    select(.[-1].type == "result" and .[-1].subtype == "success" and .[-1].is_error == false)
    | main_models | select(length == 1) | .[0]' 2>/dev/null <<<"$out") || return 1
  # Family aliases resolve to versioned IDs. Refuse documented substitutions even within a family.
  case "$model" in
    best) model=opus ;;
    opusplan) model=sonnet ;; # This probe runs outside plan mode.
  esac
  case "$model" in
    default) return 0 ;; # Explicitly selects the account's runtime default.
    sonnet|opus|haiku|fable)
      [[ "$observed" =~ ^claude-([0-9]+(-[0-9]+)*-)?${model}-[0-9] ]] && return 0 ;;
    *-latest)
      [ "$observed" = "$model" ] && return 0
      if [[ "${observed%-*}" = "${model%-latest}" && "${observed##*-}" =~ ^[0-9]{8}$ ]]; then
        return 0
      fi ;;
    *) [ "$observed" = "$model" ] && return 0 ;;
  esac
  return 3
}

provider_chat() {
  cd "${RA_WORKDIR:-$(workdir)}" || { provider_start_failed "the working directory couldn't be opened"; return; }
  local msg; msg=$(cat)
  local args=(-p --output-format json)
  # RA_REPLY_TEXTS=1 (dev jobs, lib/devjobs/dev_jobs.py): the line also gets "texts", every assistant message of the
  # turn; only the event stream has the earlier ones (claude_chat_json reads both formats).
  if [ "${RA_REPLY_TEXTS:-}" = 1 ] || [ "${RA_ORDERED_ROUTE:-}" = 1 ]; then
    args=(-p --output-format stream-json --verbose)
    # Only the interactive bridge opens a preview writer, once per attempt.
    if [ -n "${RA_PROGRESS_FD:-}" ] && [ "${RA_REPLY_TEXTS:-}" = 1 ] &&
      [ "${RA_ORDERED_ROUTE:-}" = 1 ] && [ "${RA_UNATTENDED_ROUTE:-}" != 1 ]; then
      args+=(--include-partial-messages)
    fi
  fi
  if [ "${CLAUDE_NO_TOOLS:-}" = 1 ]; then
    args+=("${CLAUDE_NO_TOOL_ARGS[@]}")
    [ -z "${RA_MODEL:-}" ] || args+=(--model "$RA_MODEL")
  elif [ "${RA_READONLY:-}" = 1 ]; then
    # Read-only reviewer: only these tools exist, and dontAsk refuses every Bash command
    # that isn't on the allowlist (no editing via the shell, no commit, no push).
    # --strict-mcp-config without --mcp-config: no MCP servers at all (the shared ones are
    # auto-approved in settings.json; an unattended reviewer of untrusted diffs gets none).
    args+=(--tools "Read,Grep,Glob,Bash" --permission-mode dontAsk --strict-mcp-config
      --allowedTools Read Grep Glob "Bash(git diff:*)" "Bash(git log:*)" "Bash(git show:*)"
      "Bash(git status:*)" "Bash(make validate)")
    local -x RA_MODEL
    RA_MODEL=${RA_REVIEW_MODEL:-$(setting review_model claude-opus-5-5)}
    if [ -z "${RA_REVIEW_MODEL:-}" ] && [ "$RA_MODEL" = default ]; then
      RA_MODEL=""
    fi
    [ -z "$RA_MODEL" ] || args+=(--model "$RA_MODEL")
  else
    args+=(--permission-mode "$(setting chat_permission_mode auto)")
    if [ -n "${RA_MODEL:-}" ]; then
      args+=(--model "$RA_MODEL")
    fi
    # Chat files, e.g. from Telegram (lib/chat/chat_files.py): read what the owner sent, delete on request.
    local files; files=$(files_dir)
    [ -d "$files" ] && args+=(--add-dir "$files")
  fi
  case "${RA_REASONING_EFFORT:-}" in
    low|medium|high|xhigh|max) args+=(--effort "$RA_REASONING_EFFORT") ;;
  esac
  unset RA_REASONING_EFFORT
  local deny=()
  mapfile -t deny < <(claude_guard_rules)
  [ ${#deny[@]} -gt 0 ] && args+=(--disallowedTools "${deny[@]}")
  [ -n "${1:-}" ] && args+=(--resume "$1")
  [ -n "${RA_INSTRUCTIONS:-}" ] && args+=(--append-system-prompt "$RA_INSTRUCTIONS")
  unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL
  # Our own CLI resolved before the dev-job guard stubs (RA_CLI_GUARD) go first on PATH.
  local bin
  if ! bin=$(command -v claude); then
    if [ "${RA_UNATTENDED_ROUTE:-}" = 1 ]; then
      provider_start_failed "the agent CLI isn't installed"
      return
    fi
    bin=claude
  fi
  # Chat turns: auto-compaction at the profile's compaction point, as a percent of the window this profile's
  # last chat turn reported (capabilities.py chat_launch; none before a window is known: the CLI's default).
  local compact=() item
  chat_compaction_launch claude "${RA_MODEL:-}"
  for item in "${CHAT_COMPACT_ITEMS[@]}"; do
    if [[ "$item" =~ ^CLAUDE_[A-Z_]+=[0-9]+$ ]]; then compact+=("$item"); fi
  done
  if [ -z "$CHAT_COMPACT_AT" ]; then
    claude_chat_run "$bin" -- "${args[@]}"
    return
  fi
  local out rc=0
  out=$(claude_chat_run "$bin" "${compact[@]}" -- "${args[@]}") || rc=$?
  chat_compaction_finish claude "${RA_MODEL:-}" "$CHAT_COMPACT_AT" "$CHAT_CACHED_WINDOW" <<<"$out"
  return "$rc"
}

# claude_chat_run BIN [VAR=value...] -- ARG...: the CLI with the dev-job guard PATH and any extra environment,
# message from $msg -> the provider_chat JSON line.
claude_chat_run() {
  local bin=$1 vars=()
  shift
  while [ "$#" -gt 0 ] && [[ "$1" =~ ^[A-Z_]+= ]]; do
    vars+=("$1")
    shift
  done
  [ "${1:-}" = -- ] && shift
  if [ "${RA_ORDERED_ROUTE:-}" = 1 ]; then
    claude_chat_json claude_chat_command env "PATH=$(cli_guard_path)" "${vars[@]}" "$bin" "$@" < <(printf '%s' "$msg")
  else
    claude_chat_command env "PATH=$(cli_guard_path)" "${vars[@]}" "$bin" "$@" < <(printf '%s' "$msg") | claude_chat_json
  fi
}

# A rejected model or missing session can exit before emitting a result.
claude_chat_command() {
  if [ -z "${RA_MODEL:-}" ] && [ -z "${CLAUDE_SUB_RESUME:-}" ]; then
    provider_live "$@"
    return
  fi
  local err out rc=0
  err=$(mktemp) || return 1
  out=$(provider_live "$@" 2>"$err") || rc=$?
  [ -z "$out" ] || printf '%s\n' "$out"
  if [ "$rc" != 0 ] && [ -n "${CLAUDE_SUB_RESUME:-}" ] && [ -z "$out" ] && [ -s "$err" ]; then
    jq -nc --arg err "$(tail -c 800 "$err")" '{type:"result", is_error:true, result:$err}'
  elif [ "$rc" = 1 ] && grep -Eiq "$CLAUDE_MODEL_REFUSAL" "$err" &&
    { [ -z "$out" ] || { [ "${RA_READONLY:-}" = 1 ] &&
      jq -Rne 'all(inputs | (try fromjson catch null) | objects; .type != "result" and has("type"))' \
        <<<"$out" >/dev/null; }; }; then
    jq -nc '{type:"result", is_error:true, raw_model_refusal:true, result:"There is an issue with the selected model"}'
  else
    cat "$err" >&2
  fi
  rm -f "$err"
  return "$rc"
}

# Dev jobs (RA_CLI_GUARD, lib/devjobs/dev_jobs.py): Bash deny rules, one per line, that keep the session
# from running the other agent CLIs (each stub name: codex, claude, agent-dev, agentctl). Deny rules
# hold in every permission mode (auto, dontAsk), and Claude Code checks each subcommand of
# `cd x && codex …`, pipes, `;` and $(…), and matches past `VAR=… ` and timeout/nohup/nice/time.
# Added here: `env … codex`, `bash|sh -c '… codex …'`, absolute and ~/ paths. Not a sandbox (Claude
# Code's own docs say so): a script that runs it or "$HOME/.local/bin/codex" gets past the rules;
# the PATH stubs then still catch a bare `codex` inside scripts. The Agent tool (subagents) is untouched.
claude_guard_rules() {
  local name
  while IFS= read -r name; do
    [ -n "$name" ] || continue
    printf '%s\n' "Bash($name)" "Bash($name *)" "Bash(/*/$name)" "Bash(/*/$name *)" \
      "Bash(~/*/$name)" "Bash(~/*/$name *)" "Bash(env *$name)" "Bash(env *$name *)" \
      "Bash(bash -*c *$name*)" "Bash(sh -*c *$name*)"
  done < <(cli_guard_names)
}

# claude -p --output-format json -> the provider_chat JSON line. Adds "limited": true and
# "resets" when the subscription's usage limit is hit, e.g. "You've hit your 5-hour limit ·
# resets 9pm (UTC)" or the weekly one ("You've hit your weekly limit · resets Mon 9pm (UTC)").
# "metrics" (turn trace event, lib/tracing/tracing.py): the result's cost, duration, turns and token usage;
# Ordered chat identifies the main model from its assistant events. Unordered turns retain the cost estimate.
# Input: the one result object (--output-format json) or the event stream (stream-json, RA_REPLY_TEXTS=1),
# whose last "result" event is that same object; no result at all prints nothing (the caller's error).
# "texts" (RA_REPLY_TEXTS=1 only): the text of every assistant message of the turn, in order; subagents'
# messages (parent_tool_use_id set) are left out.
claude_chat_json() {
  if [ "${RA_ORDERED_ROUTE:-}" = 1 ]; then
    local parsed status=0 helper
    helper="$(dirname "${BASH_SOURCE[0]}")/route_trace.py"
    if [ "$#" = 0 ]; then set -- cat; fi
    # Keep the pipeline exit status, including when only the CLI was killed.
    parsed=$(set -o pipefail
      "$@" | provider_event_lines | claude_parse
    ) || status=$?
    python3 -I "$helper" "$status" <<< "$parsed"
    return "$status"
  else
    claude_parse
  fi
}

claude_parse() {
  jq -nc --arg model_refusal "$CLAUDE_MODEL_REFUSAL" --arg resume "${CLAUDE_SUB_RESUME:-}" "$CLAUDE_MAIN_MODELS_JQ"'
    # Match known quota wording for classification.
    def quota_label:
      if type == "string" then
        (["(?:(?:org|organization|channel)[\u0027\u2019]s )?monthly (?:spend|usage)",
          "individual (?:spend|usage)|5-hour|weekly|session|fast|Opus|Sonnet|Fable|usage|usage credit"] | join("|")) as $windows
        | [capture("\\A(?<label>You[\u0027\u2019]ve hit your (?:(?:(?:\($windows)) )?limit|team[\u0027\u2019]s pooled group budget)|You[\u0027\u2019]re out of usage credits|Your org is out of usage|Usage is paused for your organization|Usage limit reached)(?=\\z|[. ·])"; "i").label]
        | first // null
      else null end;
    def model_rejected:
      ($ENV.RA_MODEL // "") != "" and test($model_refusal; "i");
    def rejection:
      if type != "string" then null
      elif quota_label != null then "quota"
      elif test("\\A(?:Please run /login · )?API Error: 401 (?:Unauthorized\\b|\\{[^\\n]*\"authentication_error\")")
        or . == "Failed to authenticate: OAuth session expired and could not be refreshed" then "auth"
      elif test("\\AAPI Error: 429 \\{[^\\n]*\"rate_limit_error\"") then "quota"
      elif test("\\AAPI Error: 529 \\{[^\\n]*\"overloaded_error\"") then "capacity"
      elif model_rejected then "model_refused"
      else null end;
    def terminal_text:
      if (.result | type == "string" and length > 0) then .result
      elif .subtype == "error_during_execution" and (.errors | type == "array" and length == 1)
        and (.errors[0] | type == "string") then .errors[0]
      else null end;
    def zero_count: . == null or . == 0;
    def zero_server_tool_counts: . == null or (type == "object" and all(.[]; zero_count));
    def no_server_tools:
      (.usage.server_tool_use | zero_server_tool_counts) and
      (.modelUsage == null or (.modelUsage | type == "object" and all(.[];
        type == "object" and (.webSearchRequests | zero_count))));
    def zero_output:
      . == null or (type == "object" and (.output_tokens | zero_count));
    # Synthetic Claude API error messages can report stop_sequence with an empty sequence.
    def rejection_stop:
      . == null or . == "end_turn" or . == "stop_sequence";
    def matching_quota_error($terminal; $rate_rejected):
      .type == "assistant" and .is_api_error_message == true and
      (.api_error == "usage_limit_reached" or ($rate_rejected and .error == "rate_limit")) and
      ($terminal | type == "string" and length > 0 and (rejection == null or rejection == "quota")) and
      (.message.content | type == "array" and length == 1 and .[0].type == "text" and .[0].text == $terminal);
    def assistant_rejection($terminal; $rate_rejected):
      .type == "assistant" and .parent_tool_use_id == null and .agent_id == null and .aborted != true
      and (.message.usage | zero_output and (.server_tool_use | zero_server_tool_counts))
      and (.message.stop_reason | rejection_stop)
      and (.message.stop_sequence == null or .message.stop_sequence == "")
      and (matching_quota_error($terminal; $rate_rejected) or
        (.error as $tag | .is_api_error_message as $api | .message.content | type == "array" and length > 0 and all(.[];
        type == "object" and .type == "text" and (.text | type == "string") and
        ((.text | rejection) as $reason |
          ($tag == "rate_limit" and $reason == "quota") or
          ($tag == "authentication_failed" and $reason == "auth") or
          (($tag == "overloaded" or $tag == "server_error") and $reason == "capacity") or
          ($reason == "model_refused" and $api == true and .text == $terminal)))));
    def status_token:
      type == "string" and test("\\A[A-Za-z0-9_-]{1,64}\\z");
    def envelope:
      del(.type, .subtype, .uuid, .session_id);
    def session_state:
      .type == "system" and .subtype == "session_state_changed" and
      ([.uuid, .session_id] | all(.[]; . == null or status_token)) and
      (envelope | del(.state) == {});
    def status_only:
      # A keepalive can precede a refusal. Other stream events may be the only
      # evidence of interrupted output or tools, even without a completed block.
      if .type == "stream_event" then
        ($ENV.RA_PROGRESS_FD // "") != "" and $ENV.RA_REPLY_TEXTS == "1" and $ENV.RA_UNATTENDED_ROUTE != "1" and
        .event == {type:"ping"} and has("parent_tool_use_id") and .parent_tool_use_id == null and
        ([.uuid, .session_id] | all(.[]; status_token)) and
        (del(.type, .uuid, .session_id, .event, .parent_tool_use_id) == {})
      elif .type == "rate_limit_event" then
        (.rate_limit_info | type == "object" and (.status | type == "string"))
        and (envelope | del(.rate_limit_info) == {})
      elif .type == "auth_status" then
        (.isAuthenticating | type == "boolean") and (.output == null or .output == [])
        and (envelope | del(.isAuthenticating, .output) == {})
      elif .type == "system" and .subtype == "api_retry" then
        ([.attempt, .max_retries, .retry_delay_ms] | all(.[]; type == "number" and . >= 0))
        and (.error_status == null or (.error_status | type == "number"))
        and (.error | status_token)
        and (envelope | del(.attempt, .max_retries, .retry_delay_ms, .error_status, .error) == {})
      elif .type == "system" and .subtype == "session_state_changed" then
        session_state and (.state == "idle" or .state == "running")
      elif .type == "system" and .subtype == "init" then
        # Init is the CLI configuration snapshot. Work and message events have
        # their own types and must never pass through the generic status case.
        (has("message") or has("content") or has("text") or has("event") or has("output") or
          has("tool_use_id") or has("parent_tool_use_id") or has("result") | not)
      else
        (.type | status_token) and
        (.type == "system" or (.type | test("(^|_)status($|_)")) or .status != null or .state != null) and
        ([.type, .subtype] | all(.[]; . == null or
          (status_token and
            (test("tool|hook|task|agent|command|file|thinking|stream|output|compact|assistant|user|result"; "i") | not)))) and
        ([.status, .state, .permissionMode, .uuid, .session_id] | all(.[]; . == null or status_token)) and
        .status != "compacting" and (envelope | del(.status, .state, .permissionMode) == {})
      end;
    def terminal_rejection:
      type == "object" and .type == "result" and .is_error == true and
      .raw_model_refusal != true and
      (.subtype == null or .subtype == "success" or .subtype == "error_during_execution") and
      (.terminal_reason | . == null or . == "completed" or . == "api_error") and
      .interrupted_by_shutdown != true and .stopped_by_permission_check != true and
      (.stop_reason | rejection_stop) and
      (.result == null or (.result | type == "string")) and
      (.errors == null or .errors == [] or .errors == [terminal_text]) and
      (.usage | zero_output) and no_server_tools and
      (.modelUsage == null or (.modelUsage | all(.[]; .outputTokens | zero_count))) and
      (.num_turns == null or .num_turns == 0 or .num_turns == 1) and
      (.permission_denials == null or .permission_denials == []) and
      .structured_output == null and .deferred_tool_use == null and .local_command == null and
      .message == null and .content == null;
    def retry_reason($stream):
      [$stream | to_entries[] | select(.value | type == "object" and .type == "result")] as $results
      | $results[0].value as $end
      | if ($results | length == 1) and ($end | terminal_rejection) and
           (any($stream[] | .. | objects; .type == "tool_use" or .type == "tool_result" or
             .type == "server_tool_use") | not) then
          $results[0].key as $index
          | $stream[:$index] as $before
          | ($end | terminal_text) as $text
          | ([$before[] | objects | select(.type == "rate_limit_event") |
              .rate_limit_info | objects | .status] | last == "rejected") as $rate_rejected
          | if all($before[]; type == "object" and (status_only or assistant_rejection($text; $rate_rejected))) and
               all($stream[$index + 1:][]; type == "object" and session_state and .state == "idle") then
              ($text | rejection) //
              (if $end.api_error == "usage_limit_reached" or ($rate_rejected and $text == null) or
                  any($before[]; matching_quota_error($text; $rate_rejected))
               then "quota" else null end)
            else null end
        else null end;
    def event_label($allowed):
      . as $label
      | if type != "string" then null
        elif ($allowed | index($label)) != null then $label
        else "unknown" end;
    def summary:
      if type != "object" then {type: "invalid"} else
        {type: (.type | event_label(["system", "assistant", "user", "result", "rate_limit_event",
           "auth_status", "stream_event", "tool_progress", "tool_use_summary"])),
         subtype: (.subtype | event_label(["init", "api_retry", "session_state_changed", "status",
           "task_started", "task_progress", "task_notification", "hook_started", "hook_progress", "hook_response",
           "success", "error_during_execution", "error_max_turns", "error_max_budget_usd",
           "error_max_structured_output_retries"])),
         is_error: (.is_error | if type == "boolean" then . else null end),
         api_error: (.api_error | event_label(["usage_limit_reached"])),
         terminal_reason: (.terminal_reason | event_label(["completed", "api_error", "aborted_tools",
           "hook_stopped", "stop_hook_prevented", "aborted_streaming"])),
         tool_use_blocks: ([.. | objects | select(.type == "tool_use")] | length),
         assistant_text_blocks: (if .type == "assistant" then
           ([.message? | objects | .content? | arrays | .[] | objects | select(.type == "text")] | length)
           else 0 end)}
        + (if .type == "rate_limit_event" then
             {rate_limit_info: ((.rate_limit_info | objects // {}) |
               {status: (.status | event_label(["allowed", "allowed_warning", "rejected"])),
                resetsAt: (.resetsAt | numbers // null)}
               | with_entries(select(.value != null)))}
           elif .type == "result" then {rejection: (terminal_text | rejection),
             server_tool_activity: (try (no_server_tools | not) catch null)}
           else {} end)
        | with_entries(select(.value != null))
      end;
    def reply($stream; $ordered; $public):
    [$stream[] | objects] as $ev
    | ($ev | main_models | if length == 1 then .[0] else null end) as $main_model
    | ($public.texts // [$ev[] | select(.type == "assistant" and .parent_tool_use_id == null)
        | .message? | objects | .content? | arrays | .[] | objects | select(.type == "text") | .text | select(. != "")]) as $texts
    | ([$ev[] | select(.type == "result" or (has("type") | not))] | last) as $result
    | if $result == null then null else
      $result
    | {session_id, text: .result, error: (if .is_error then (terminal_text // .subtype // "Provider error") else null end),
      metrics: {
        model: ((if $ordered then $main_model
                 elif (.modelUsage | type) == "object" then
                   (.modelUsage | to_entries | max_by(.value.costUSD // 0) | .key?) else null end)
                // (if $ENV.RA_READONLY == "1" and ($ENV.RA_MODEL // "") != "" then $ENV.RA_MODEL else null end)),
        duration_ms, num_turns, total_cost_usd,
        # The window the CLI used, the main model one (chat compaction, lib/model_capabilities.py).
        context_window: ((if $main_model != null then
                            .modelUsage | objects | .[$main_model] | objects | .contextWindow | numbers | floor
                          else null end) // null),
        usage: ((.usage // {}) as $u | {input_tokens: $u.input_tokens, output_tokens: $u.output_tokens,
          cache_read_input_tokens: $u.cache_read_input_tokens,
          cache_creation_input_tokens: $u.cache_creation_input_tokens})}}
    | if $ENV.RA_REPLY_TEXTS == "1" then . + {texts: $texts} else . end
    # Verify the ordered copy spans every event for this ID, even after the
    # progress budget ran out. Never treat an isolated suffix as the answer.
    | if $public.recovery and (.error == null) and ((.text // "") | test("^\\s*$|�"))
         and ([$ev[] | select(.type == "assistant" and .message.id? == $public.last_id)] | length) == $public.blocks
      then . + {recovery: $public.recovery} else . end
    | if $resume != "" and (.error // "" | test("^(?:Error: )?No conversation found with session ID\\b"; "i")) then
        . + {session_gone: true, error: "The saved session was not found.", text: "", session_id: null}
      else . end
    | if (.error // "" | (rejection == "quota" or test("hit your .*limit|usage limit reached"; "i"))) then
        . + {limited: true, resets: ([.error | capture("resets? (?<r>[^·]+?)\\.? *(?:·|$)"; "i") | .r] | first)}
      else . end
    | if (.error // "" | model_rejected) then
        del(.limited, .resets)
        | . + {model_refused: true, error: (if $ENV.RA_READONLY == "1" then
                   "This account can\u0027t use review model \($ENV.RA_MODEL)."
                 else "This account can\u0027t use model \($ENV.RA_MODEL). Change or retire the profile." end),
               session_id: null}
      else . end
    | if $ordered then
        (try retry_reason($stream) catch null) as $reason
        | if $reason == "quota" then . + {safe_retry: "quota", limited: true, error: (.error // "Usage limit reached")}
          elif $reason == "model_refused" and .model_refused and $ENV.RA_READONLY != "1" then
            . + {safe_retry: "model_refused", unavailable: .error}
          elif $ENV.RA_UNATTENDED_ROUTE != "1" then .
          elif $reason == "auth" then
            . + {safe_retry: "auth", unavailable: "provider authentication was rejected"}
          elif $reason == "capacity" then
            . + {safe_retry: "capacity", unavailable: "the model is at capacity"}
          else . end
      else . end
    end;
    if $ENV.RA_ORDERED_ROUTE == "1" then
      [inputs] as $lines
      | [$lines[] | strings | select(test("\\S")) | (try fromjson catch null)] as $stream
      | {reply: reply($stream; true; ($lines[-1] | objects // null)), events: [$stream[] | summary]}
    else reply([inputs]; false; null) | objects end'
}
