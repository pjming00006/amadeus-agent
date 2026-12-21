# shellcheck shell=bash
# OpenAI Codex CLI provider. Signs in with a ChatGPT plan via device auth (no API key).
# Mostly used as a Telegram chat agent (provider_chat), e.g. as the fallback when
# Claude hits its usage limit (agent_settings.chat_fallback = "codex").
# Codex has no bridge to the Claude app, so "serving" just keeps an interactive
# codex session alive in tmux; reach it with `make attach`.
#
# Settings (agent_settings in Terraform):
#   codex_chat_sandbox  deprecated default for profiles with no sandbox setting
#                       (default workspace-write, with network access turned on so the agent can
#                       git fetch/push with the repos' deploy keys and install packages; it still
#                       can't write outside the working directory, /tmp, the shared
#                       memory folder ~/agent-memory and the Telegram files in ~/files)
#   codex_model         optional model for chats (codex -m)
#   tool_trace          on | off (default on): tool events from the exec --json stream (tool_trace.py)
#
# sudo: the bubblewrap sandbox sets no_new_privs, so `sudo ra-email` etc. fail inside it.
# codex_ensure_rules writes an exec-policy rule that runs exactly those commands outside the sandbox.

# Accounts (lib/accounts.py): CODEX_HOME moves auth.json, config.toml, AGENTS.md, sessions/,
# the sqlite state/history and logs. The dir must exist: codex refuses to start otherwise.
# shellcheck disable=SC2034 # read by lib/accounts.py
ACCOUNT_ENV=CODEX_HOME
# shellcheck disable=SC2034 # routing and accounts read this capability
ACCOUNT_BINDINGS=multi
# shellcheck disable=SC2034 # read by lib/accounts.py
ACCOUNT_DIR=.codex
ACCOUNT_CREDENTIALS=auth.json
# Repo skills (host/skills/<name>/) go into <account dir>/skills/<name> (lib/skills.py, agentctl install).
# shellcheck disable=SC2034 # read by lib/skills.py
SKILLS_DIR=skills

CODEX_TARGET=aarch64-unknown-linux-musl # t4g (Graviton) host
CODEX_RELEASES=https://github.com/openai/codex/releases
# The one place Codex's version is pinned, with each release file's sha256 (scripts/cli-pin.py; README
# "Agent CLI versions"). Codex doesn't update itself here, so the host runs exactly this version:
# provider_install (re)installs it whenever the installed one differs, i.e. after a pin bump + /deploy.
CODEX_PIN="$(dirname "${BASH_SOURCE[0]}")/cli-pin.json"
# The memory-instructions helper, found from this file: agentctl's as_account doesn't export RA_ROOT to
# the child shell that sources this script (and local/deepseek source it from their own directory).
CODEX_AGENT_MEMORY="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../lib" && pwd)/agent_memory.py"

# The installed codex's version ("" if none).
codex_installed_version() {
  command -v codex >/dev/null 2>&1 || return 0
  codex --version 2>/dev/null | awk '{print $NF}' || true
}

provider_install() {
  local want
  want=$(cli_pin "$CODEX_PIN" version) || { echo "codex: unreadable $CODEX_PIN" >&2; return 1; }
  if [ "$(codex_installed_version)" != "$want" ]; then
    echo "installing codex $want (pinned, sha256 checked)"
    codex_download "$want" codex
  fi
  codex --version
  codex_install_helpers || echo "warning: couldn't install codex helper binaries (non-fatal)" >&2
  codex_ensure_rules || echo "warning: couldn't write the codex exec-policy rule (sudo ra-* won't work)" >&2
}

# Exec-policy rule (<account dir>/rules/remote-agent.rules, one per account): a plain
# `sudo ra-email|ra-mail|ra-drive|ra-calendar|ra-repo|ra-app|ra-github|ra-homeline|ra-gpu|ra-sleep|ra-turn|ra-routes|ra-settings ...` runs outside the sandbox (inside it sudo fails: no_new_privs).
# `ra-sandbox ...` (no sudo) also runs outside it: it is its own bubblewrap sandbox (bwrap can't nest in
# Codex's) and writes ~/sandbox, which isn't a writable root. Not a root tool, so not in ROOT_TOOLS.
# `agent-tasks ...` and `agent-dev ...` (no sudo) also run outside it: they read root's turn records
# (ra_common/turn.py: root-owned files, /proc ancestry and cgroups), which the sandbox's user + PID
# namespaces hide (root shows as uid 65534, pids restart at 1), so every call failed closed as "read-only";
# and they call `sudo ra-turn sign` themselves. Outside it root's checks see the real turn, so a failed-job
# investigation is still refused (here and by `ra-turn sign`). `activity` too: it trusts only root-owned
# host log files, which the sandbox also shows as uid 65534 (it dropped the host half). `recall` too: the transcript
# store is root:agent 0750, and the sandbox drops the agent group. `loops` too: it reads root's turn records (who
# may write the open-loops board) and writes the board in the agent's state dir. `pr-sub` too: it reads root's
# turn records and calls `sudo ra-turn sign sub`, like agent-dev. None of the six
# reaches further than the agent user and sudoers already allow. For all of these, only a single plain
# command matches: pipelines and compound commands (`a | sudo ra-email`, `x && sudo ra-mail`) stay sandboxed and fail,
# hence ra-email --body-file and lib/prompts/agent-tasks.md's "one plain command" rule. It grants nothing beyond
# sudoers (agentctl ensure_sudoers: only these root-owned tools), so chats and dev sessions get what
# Claude chats have; read-only runs (dev-job reviewers, RA_READONLY=1) pass --ignore-rules and get no
# sudo, like Claude reviewers. Keep the list in sync with ROOT_TOOLS in host/bin/agentctl.
# Idempotent and cheap (rewritten only when it differs): provider_install and every provider_chat.
CODEX_RULES='# remote-agent (written by host/providers/codex/provider.sh; changes are overwritten).
# sudo works only for these root helpers (agentctl ROOT_TOOLS + sudoers); run them outside the
# sandbox, whose no_new_privs flag breaks sudo. Pipelines/compound commands do not match.
prefix_rule(pattern=["sudo", ["ra-email", "ra-mail", "ra-drive", "ra-calendar", "ra-repo", "ra-app", "ra-github", "ra-homeline", "ra-gpu", "ra-sleep", "ra-turn", "ra-routes", "ra-settings"]], decision="allow")
# ra-sandbox is its own bubblewrap sandbox for third-party code (bwrap cannot nest in this one).
prefix_rule(pattern=["ra-sandbox"], decision="allow")
# These check root-owned state (turn records, the activity log, the transcript store) and call sudo ra-turn:
# the sandbox hides both. Run each as one plain command.
prefix_rule(pattern=["agent-tasks"], decision="allow")
prefix_rule(pattern=["agent-dev"], decision="allow")
prefix_rule(pattern=["activity"], decision="allow")
prefix_rule(pattern=["recall"], decision="allow")
prefix_rule(pattern=["loops"], decision="allow")
prefix_rule(pattern=["pr-sub"], decision="allow")'
codex_ensure_rules() {
  local dir f tmp rules=$CODEX_RULES
  # Let host turns submit an eval without giving the sandbox write access to the eval state.
  if [ -z "${RA_EVAL_CALLS:-}" ]; then
    rules+=$'\nprefix_rule(pattern=["/usr/bin/python3", "-I", "/opt/remote-agent/llm-eval/run.py", "start-detached"], decision="allow")'
  fi
  dir="$(account_dir)/rules" || return 1 # the account's CODEX_HOME (lib/accounts.py)
  f="$dir/remote-agent.rules"
  [ "$(cat "$f" 2>/dev/null)" = "$rules" ] && return 0
  mkdir -p "$dir" && tmp=$(mktemp "$dir/.remote-agent.XXXXXX") || return 1
  if printf '%s\n' "$rules" >"$tmp" && chmod 644 "$tmp" && mv -f "$tmp" "$f"; then
    return 0
  fi
  rm -f "$tmp"
  return 1
}

# codex_download VERSION NAME: release asset <NAME>-$CODEX_TARGET.tar.gz of rust-v<VERSION>, checked against
# its pinned sha256, into ~/.local/bin/<NAME>.
codex_download() {
  local ver=$1 name=$2 asset tmp sha rc=0
  asset="$name-$CODEX_TARGET.tar.gz"
  sha=$(cli_pin "$CODEX_PIN" "$asset") || { echo "codex: no pinned sha256 for $asset" >&2; return 1; }
  tmp=$(mktemp -d)
  if ! { pinned_download "$CODEX_RELEASES/download/rust-v$ver/$asset" "$sha" "$tmp/a.tar.gz" &&
    tar -xzf "$tmp/a.tar.gz" -C "$tmp" &&
    mkdir -p ~/.local/bin &&
    install -m 755 "$tmp/$name-$CODEX_TARGET" ~/.local/bin/"$name"; }; then
    rc=1
  fi
  rm -rf "$tmp"
  return $rc
}

# Codex looks for codex-code-mode-host next to its own binary; without it every run
# logs a (harmless) "Code Mode is unavailable" error item. Same pinned release as the CLI.
codex_install_helpers() {
  local ver stamp=~/.local/bin/.codex-helpers-version
  ver=$(cli_pin "$CODEX_PIN" version) || return 1
  [ "$(codex_installed_version)" = "$ver" ] || return 1
  [ "$(cat "$stamp" 2>/dev/null)" = "$ver" ] && [ -x ~/.local/bin/codex-code-mode-host ] && return 0
  codex_download "$ver" codex-code-mode-host || return 1
  echo "$ver" >"$stamp"
}

provider_login() {
  echo "Sign in with your ChatGPT account (account: ${RA_ACCOUNT:-default}). Open the link in a"
  echo "PRIVATE browser window: device login tends to fail in a window signed in to another"
  echo "OpenAI account."
  codex login --device-auth
}

provider_status() {
  local dir; dir=$(account_dir) || return 1
  [ -f "$dir/$ACCOUNT_CREDENTIALS" ] || { echo "codex (${RA_ACCOUNT:-default}): not logged in"; return 1; }
  codex login status 2>&1
}

# A new non-default account dir gets the default account's non-secret setup as symlinks (lib/common.sh
# share_into): AGENTS.md (-> ~/agent-memory/INSTRUCTIONS.md), config.toml if there is one, skills.
# Never auth.json.
provider_account_setup() {
  share_into AGENTS.md config.toml skills
}

# Sandbox self-test for `agentctl status`: codex runs every shell command inside
# bubblewrap; without /usr/bin/bwrap (and its AppArmor profile, see agentctl
# ensure_bwrap) every command in a chat fails. Runs as the agent user, no root.
provider_check() {
  local out
  if out=$(cd /tmp && timeout 30 codex sandbox -c 'sandbox_mode="workspace-write"' -- true 2>&1); then
    echo "sandbox (workspace-write): ok"
  else
    echo "sandbox (workspace-write): FAILED: $(printf '%s' "$out" | grep -v -e '^note:' -e '^$' | tail -2 | tr '\n' ' ' | cut -c1-300)"
    return 1
  fi
}

codex_interactive() {
  local agent=$1 instructions
  shift
  instructions=$(python3 -I "$CODEX_AGENT_MEMORY" instructions "$agent") || return 1
  if [ -n "$instructions" ]; then
    set -- -c "developer_instructions=$(jq -Rs . <<<"$instructions")" "$@"
  fi
  codex "$@"
}

provider_serve() {
  cd "$(workdir)" || return
  codex_interactive codex
}

# What this provider supports (vocabulary: host/lib/chat/chat_files.py FEATURES). Images: the
# bridge's RA_IMAGES are attached with --image (provider_chat). Documents: the path is in the
# message and codex reads them with its shell (text-like files directly; PDFs only as far as the
# host's tools allow, e.g. pdftotext). usage: providers/codex/usage.py.
provider_features() { echo "images documents usage"; }

provider_last_activity() {
  local dir; dir=$(account_dir) || return 1
  find "$dir/sessions" -type f -printf '%T@\n' 2>/dev/null | sort -n | tail -1 | cut -d. -f1
}

# One headless turn (Telegram bridge, dev jobs): message on stdin, optional session ID
# to continue; prints one JSON line {"session_id","text","error","metrics"} plus "limited" and
# "resets" when the ChatGPT plan's usage limit is hit. Same contract as claude's. RA_TRACE_ID is
# inherited by codex's shell commands (its default env policy only drops *KEY*/*SECRET*/*TOKEN*),
# including the exec-policy `sudo ra-*` ones that run outside the sandbox.

CODEX_MODEL_REFUSAL="model_not_found|^The .+ model is not supported when using Codex|^The model .+ (does not exist|is not supported|is not available)|^Your (account|organization) does not have access to (the )?model"

# Keep CODEX_HOME for OAuth and session resume. Ignore all user rules and MCP config.
# CODEX_EXEC_SERVER_URL=none also disables execution for tools the catalog may still advertise.
CODEX_NO_TOOL_ARGS=(--ignore-user-config --ignore-rules --sandbox read-only
  -c 'approval_policy="never"' -c 'web_search="disabled"' -c project_doc_max_bytes=0
  -c tools.experimental_request_user_input.enabled=false -c tools.update_plan.enabled=false
  -c features.shell_tool=false -c features.view_image=false -c features.image_generation=false
  -c features.code_mode=false -c features.code_mode_only=false -c features.apps=false -c features.plugins=false
  -c features.multi_agent=false -c features.multi_agent_v2=false -c features.memories=false
  -c features.sleep_tool=false -c features.standalone_web_search=false)

provider_chat_no_tools() {
  local -x CODEX_EXEC_SERVER_URL=none
  local CODEX_NO_TOOLS=1
  provider_chat "$@"
}

provider_probe_model() {
  local model=$1 out err rc=0
  err=$(mktemp .model-probe.XXXXXX) || return 1
  out=$(CODEX_EXEC_SERVER_URL=none codex exec --json --ephemeral --skip-git-repo-check "${CODEX_NO_TOOL_ARGS[@]}" \
    -m "$model" "Reply with OK." 2>"$err") || rc=$?
  local reply
  reply=$(RA_MODEL="$model" codex_parse "" "$rc" "$(tail -c 600 "$err")" "$model" <<<"$out")
  rm -f "$err"
  if [ "$rc" = 0 ] && jq -e '.error == null' >/dev/null <<<"$reply" &&
      jq -es '.[-1].type == "turn.completed" and
        any(.[]; .type == "item.completed" and .item.type == "agent_message") and
        all(.[]; .type == "thread.started" or .type == "turn.started" or .type == "turn.completed" or
          ((.type == "item.started" or .type == "item.updated" or .type == "item.completed") and
           (.item.type == "agent_message" or .item.type == "reasoning")))' >/dev/null <<<"$out"; then
    return 0
  fi
  if jq -e '.model_refused == true' >/dev/null <<<"$reply"; then
    return 3
  fi
  return 1
}

provider_chat() {
  local effort=() model
  model=${RA_MODEL:-$(setting codex_model "")}
  if [ "${RA_READONLY:-}" = 1 ] && [ "${CODEX_NO_TOOLS:-}" != 1 ]; then
    model=${RA_REVIEW_MODEL:-$(setting codex_review_model "$model")}
  fi
  case "${RA_REASONING_EFFORT:-}" in
    low|medium|high|xhigh|max|ultra) effort=(-c "model_reasoning_effort=\"$RA_REASONING_EFFORT\"") ;;
  esac
  unset RA_REASONING_EFFORT
  # Chat turns: auto-compaction at the profile's compaction point (capabilities.py chat_launch). Its window is
  # the one this profile's last chat turn reported (codex_observe); unknown, the point is at most 128K.
  local compact=()
  chat_compaction_launch codex "$model"
  if [ -z "$CHAT_COMPACT_AT" ]; then
    codex_chat "$model" "${1:-}" "${effort[@]}"
    return
  fi
  mapfile -t compact < <(codex_compact_items "${CHAT_COMPACT_ITEMS[@]}")
  codex_chat "$model" "${1:-}" "${effort[@]}" "${compact[@]}" |
    chat_compaction_finish codex "$model" "$CHAT_COMPACT_AT" "$CHAT_CACHED_WINDOW"
}

# codex_compact_items ITEM...: the -c pairs among the chat compaction launch items that set Codex's window or
# auto-compaction limit (anything else is dropped), one per line.
codex_compact_items() {
  while [ "$#" -ge 2 ]; do
    if [ "$1" = -c ] && [[ "$2" =~ ^model_(auto_compact_token_limit|context_window)=[0-9]+$ ]]; then
      printf '%s\n' "$1" "$2"
    fi
    shift 2
  done
}

# codex_observe [model]: the provider_chat JSON line (stdin) with what the session's rollout file says
# (rollout.py): metrics.model when the turn didn't name one (null or "CLI-managed"; a configured model or a
# "model rerouted" notice stays), metrics.cost_usage (the turn's own tokens), and, without "model" (chat
# compaction turns), metrics.context_window and metrics.context_tokens (the last model call's input). A failed
# turn may have exited before writing a rollout event, so leave its metrics alone.
codex_observe() {
  local mode=${1:-full} line sid home obs merged
  line=$(cat)
  [ -n "$line" ] || return 0
  sid=$(jq -r 'select(.error == null) | .session_id | strings' <<<"$line" 2>/dev/null) || sid=""
  if [ -n "$sid" ] && home=$(account_dir 2>/dev/null) &&
    obs=$(python3 -I "$(dirname "${BASH_SOURCE[0]}")/rollout.py" "$home" "$sid" 2>/dev/null) &&
    merged=$(jq -c --argjson o "$obs" --arg mode "$mode" '(($o | objects) // {}) as $o
      | if (.metrics | type) == "object" then
          .metrics += ($o | with_entries(select(.value != null and $mode == "full"
                                                and (.key == "context_window" or .key == "context_tokens"))))
          | if (.metrics.model == null or .metrics.model == "CLI-managed") and ($o.model | type) == "string"
            then .metrics.model = $o.model else . end
          | if ($o.turn_usage | type) == "object" then .metrics.cost_usage = {
              input_tokens: $o.turn_usage.input_tokens, output_tokens: $o.turn_usage.output_tokens,
              cache_read_input_tokens: $o.turn_usage.cached_input_tokens, cache_creation_input_tokens: null}
            else . end
        else . end' <<<"$line" 2>/dev/null); then
    line=$merged
  fi
  printf '%s\n' "$line"
}

# codex_chat MODEL SESSION [EXEC_OPTION...]: the shared Codex turn, with optional extra exec flags for gateways.
# RA_CODEX_SANDBOX is the effective profile level. Direct callers without a route (for example, the eval
# harness) still use the provider's legacy default. RA_READONLY always takes precedence.
# Prints the provider_chat JSON line and leaves codex's exit code in CODEX_RC (call it without $(...) to read
# it). CODEX_TIMEOUT (seconds, optional): codex is stopped after that long (timeout --foreground: it stays in
# provider_chat's process group, so the bridge's /new still kills it); CODEX_RC is then 124 (or 137 after
# the KILL). CODEX_TRACE_PROVIDER: the provider name on the tool trace events (default codex).
codex_chat() {
  local model=$1 session=$2 sandbox
  shift 2
  CODEX_RC=0
  if [ "${CODEX_NO_TOOLS:-}" != 1 ]; then
    codex_ensure_rules || echo "warning: couldn't write the codex exec-policy rule (sudo ra-* won't work)" >&2
  fi
  local dir="${RA_WORKDIR:-$(workdir)}"
  cd "$dir" || { provider_start_failed "the working directory couldn't be opened"; return; }
  local msg; msg=$(cat)
  # Exec options go before `resume` (resume itself accepts only a few of them).
  local args=(exec --json --skip-git-repo-check -C "$dir" "$@")
  if [ "${CODEX_NO_TOOLS:-}" = 1 ]; then
    args+=("${CODEX_NO_TOOL_ARGS[@]}")
  elif [ "${RA_READONLY:-}" = 1 ]; then
    # Dev-job reviewers read untrusted diffs unattended: no rules, so no sudo ra-* outside the sandbox
    # (like the Claude reviewer, whose tool allowlist has no sudo).
    args+=(--sandbox read-only --ignore-rules)
    # ...and no MCP servers (the shared ones are auto-approved in config.toml, providers/codex/mcp.py).
    local mcp
    while IFS= read -r mcp; do
      [ -n "$mcp" ] && args+=(-c "mcp_servers.$mcp.enabled=false")
    done < <(codex_mcp_names)
  else
    sandbox=${RA_CODEX_SANDBOX:-$(setting "${CODEX_TRACE_PROVIDER:-codex}_chat_sandbox" workspace-write)}
    case "$sandbox" in
      read-only|workspace-write|danger-full-access) ;;
      *) sandbox=workspace-write ;;
    esac
    args+=(--sandbox "$sandbox")
    if [ "$sandbox" = workspace-write ]; then
      args+=(-c sandbox_workspace_write.network_access=true)
      # The shared memory folder (lib/prompts/agent-memory.md) must be writable too.
      local mem; mem=$(memory_dir)
      [ -d "$mem" ] && args+=(--add-dir "$mem")
      # Chat files, e.g. from Telegram (lib/chat/chat_files.py): the owner may ask to delete them.
      local files; files=$(files_dir)
      [ -d "$files" ] && args+=(--add-dir "$files")
      # tg-send's trace event (lib/tracing/tracing.py) goes there.
      local turns; turns=$(turns_dir)
      [ -d "$turns" ] && args+=(--add-dir "$turns")
      # agentctl traces build|report|sql (lib/tracing/trace_analytics.py) write the warehouse there.
      local warehouse; warehouse=$(warehouse_dir)
      [ -d "$warehouse" ] && args+=(--add-dir "$warehouse")
    fi
  fi
  # Dev jobs (RA_CLI_GUARD, lib/devjobs/dev_jobs.py): no other agent CLIs. Codex has no per-run deny rules
  # (exec-policy .rules are per account, so they'd hit chats too), so the guard is the PATH stubs:
  # codex runs with them first on PATH, and without the shell snapshot, which would re-source
  # ~/.bashrc and put ~/.local/bin (the real codex/claude) back in front. Gap: an absolute path
  # (~/.local/bin/claude) gets past it; the sandbox then only limits what that CLI can write.
  if [ -n "$(cli_guard_names)" ]; then
    args+=(--disable shell_snapshot)
  fi
  [ -n "$model" ] && args+=(-m "$model")
  # No --append-system-prompt in codex: developer_instructions adds a developer message
  # to the session. A JSON string is a valid TOML string, which is what -c parses.
  [ -n "${RA_INSTRUCTIONS:-}" ] && args+=(-c "developer_instructions=$(jq -Rs . <<<"$RA_INSTRUCTIONS")")
  [ -n "$session" ] && args+=(resume "$session")
  # Images the owner sent with this message (RA_IMAGES, one path per line). After `resume`,
  # which takes --image too. --image=PATH, so the flag's list can't swallow the "-" below.
  local img
  while IFS= read -r img; do
    [ -n "$img" ] && [ -f "$img" ] && args+=("--image=$img")
  done <<<"${RA_IMAGES:-}"
  args+=(-)
  local bin
  if ! bin=$(command -v codex); then # resolved before the guard stubs go on PATH
    if [ "${RA_UNATTENDED_ROUTE:-}" = 1 ]; then
      provider_start_failed "the agent CLI isn't installed"
      return
    fi
    bin=codex
  fi
  local err out rc=0
  err=$(mktemp)
  # The stream goes through codex_tool_trace (tool events); rc stays codex's own exit code.
  local run=("$bin")
  if codex_interactive_chat && [ -n "${RA_PROGRESS_FD:-}" ] && [ "${RA_REPLY_TEXTS:-}" = 1 ]; then
    run=(python3 -I "$(dirname "${BASH_SOURCE[0]}")/app_server.py" "$bin")
  fi
  [ -n "${CODEX_TIMEOUT:-}" ] && run=(timeout --foreground -k 10 "$CODEX_TIMEOUT" "${run[@]}")
  out=$(PATH=$(cli_guard_path) provider_live "${run[@]}" "${args[@]}" <<<"$msg" 2>"$err" | codex_tool_trace "$session"; exit "${PIPESTATUS[0]}") || rc=$?
  CODEX_RC=$rc
  if chat_compaction_turn; then
    codex_parse "$session" "$rc" "$(tail -c 600 "$err")" "$model" <<<"$out" | codex_observe
  else
    codex_parse "$session" "$rc" "$(tail -c 600 "$err")" "$model" <<<"$out" | codex_observe model
  fi
  rm -f "$err"
}

# Tool trace events (lib/tracing/tracing.py, docs/ARCHITECTURE.md "Tracing"): Codex has no hooks, so the
# exec --json stream passes through tool_trace.py, which writes one tool event per finished command,
# file change or MCP call and copies every line through unchanged. Plain cat when it's switched off
# (agent_settings.tool_trace = "off") or can't start (it reads nothing before its imports succeed).
# Args: the resumed session id (or ""); the provider name on the events comes from CODEX_TRACE_PROVIDER.
codex_tool_trace() {
  local tracer; tracer="$(dirname "${BASH_SOURCE[0]}")/tool_trace.py"
  if [ "$(setting tool_trace on)" != off ] && [ -f "$tracer" ]; then
    python3 -I "$tracer" "$1" "${CODEX_TRACE_PROVIDER:-codex}" || cat
  else
    cat
  fi
}

# Names of the MCP servers in the account's config.toml, one per line (only plain names, which
# are safe in a -c key). Used to switch them all off for read-only reviewer runs.
codex_mcp_names() {
  local f; f="$(account_dir)/config.toml" || return 0
  [ -f "$f" ] || return 0
  python3 -I -c 'import re, sys, tomllib
s = tomllib.load(open(sys.argv[1], "rb")).get("mcp_servers", {})
print("\n".join(n for n in (s if isinstance(s, dict) else {}) if re.fullmatch(r"[A-Za-z0-9_-]+", n)))' "$f" 2>/dev/null || true
}

# Preview setup and transport selection must never change the replay policy.
codex_interactive_chat() {
  [ "${RA_ORDERED_ROUTE:-}" = 1 ] && [ "${RA_UNATTENDED_ROUTE:-}" != 1 ] &&
    [ -z "${RA_TASK_KIND:-}" ] && [ "${RA_READONLY:-}" != 1 ] &&
    [ "${CODEX_NO_TOOLS:-}" != 1 ] && [ -z "${RA_CLI_GUARD:-}" ]
}

# codex exec --json events (JSONL on stdin) -> the provider_chat JSON line.
#   {"type":"thread.started","thread_id"}            session id
#   {"type":"item.completed","item":{"type":"agent_message","text"}}   the reply (last one wins)
#   {"type":"item.completed","item":{"type":"error",...}}  NON-fatal (e.g. "Code Mode is unavailable")
#   {"type":"turn.completed"}                         success
#   {"type":"turn.failed","error":{"message"}} / {"type":"error","message"}   failure
#   {"type":"turn.completed","usage":{input_tokens,cached_input_tokens,output_tokens}}  -> "metrics"
#                                                     (turn trace event, lib/tracing/tracing.py; the rest stays null).
#                                                     The thread's running total, not the turn's.
# RA_REPLY_TEXTS=1 (dev jobs, lib/devjobs/dev_jobs.py): "texts", every agent_message of the turn, in order.
# Ordered retry uses the final turn.failed message in a pre-tool stream. The pinned exec schema has no
# structured error code, so match the specific messages emitted by its protocol error formatter.
# App Server also requires a matching v2 error code and no evidence of work, including token usage.
# Args: resumed session id (or ""), codex exit code, stderr tail, model override (or "" = CLI-managed).
codex_parse() {
  local interactive=false
  codex_interactive_chat && interactive=true
  provider_event_lines | jq -nc --arg resume "$1" --arg rc "$2" --arg stderr "$3" --arg model "${4:-}" \
     --argjson interactive "$interactive" --arg model_refusal "$CODEX_MODEL_REFUSAL" --arg no_tools "${CODEX_NO_TOOLS:-}" '
    def resets: ([capture("try again (?<r>(at|in) [^\\n]+?)\\.?$"; "i") | .r] | first);
    def provider_status($status):
      startswith("unexpected status \($status):") or
      ("exceeded retry limit, last status: \($status)" as $prefix |
       . == $prefix or startswith("\($prefix), request id: "));
    def quota_rejection:
      provider_status("429 Too Many Requests") or
      test("\\AYou[\u0027\u2019]ve hit your usage limit(\\.| for )") or
      . == "Quota exceeded. Check your plan and billing details.";
    def gateway_rejection:
      # The gateway emits this refusal in its pre-call admission hook.
      ([capture("\\Aunexpected status 503 Service Unavailable: (?<body>\\{[^\\n]*?\\})(?:, url: https?://\\S+)?\\z").body][0] // ""
       | try fromjson catch null
       | . == {detail: {by: "ra-gateway", error: "model budget unavailable"}});
    # Classify exec diagnostics before redaction. These labels only select a
    # gateway notice. App Server supplies its own category from codexErrorInfo.
    def gateway_error:
      # Prefer the terminal HTTP status to anything quoted in the response body.
      (if $interactive then
         [capture("\\A(?:unexpected status |exceeded retry limit, last status: )(?<code>[0-9]{3})\\b").code][0]
       else null end) as $status
      | if $status == "503" then "gateway"
      elif $status != null then (if ($status | startswith("5")) then "server" else null end)
      # Codex 0.173.0 replaces HTTP 500 with this message. Exec can append details.
      elif $interactive and startswith("We\u2019re currently experiencing high demand, which may cause temporary errors.") then
        "server"
      elif test("\\b503\\b|service unavailable"; "i") then "gateway"
      elif test("\\b50[0248]\\b|bad gateway|gateway time-?out|internal server error"; "i") then "server"
      elif test("connection refused|error sending request|failed to connect|connection reset|stream disconnected|timed out"; "i") then
        "connection"
      else null end;
    ($ENV.CODEX_TRACE_PROVIDER == "deepseek" or $ENV.CODEX_TRACE_PROVIDER == "local") as $gateway
    | [inputs] as $lines
    | ($lines[-1] | objects // null) as $public
    | [$lines[] | strings | try fromjson catch null] as $stream
    | [$stream[] | objects] as $ev
    | $ev[-1].app_server as $app
    | ($stream[-1] | if type == "object" and .type == "turn.failed" and (.error | type == "object")
                     then .error.message | strings // "" else "" end) as $failure
    | (($app == null or $app == "quota") and ($failure | quota_rejection)) as $quota
    | (($app == null or $app == "capacity") and
       $failure == "Selected model is at capacity. Please try a different model.") as $capacity
    | ($ENV.RA_ORDERED_ROUTE == "1" and $rc == "1" and $failure != "" and
       ($app == null or $ev[-1].before_activity == true) and
       (($interactive | not) or all($ev[]; (has("usage") | not))) and
       all($stream[:-1][]; if type != "object" then false else
           (.type == "thread.started" or .type == "turn.started" or
            (.type == "error" and .message == $failure)) end)) as $before_work
    | ([$ev[] | select(.type == "thread.started") | .thread_id] | first) as $sid
    | (if ($public | has("final")) then $public.final else
        [$ev[] | select(.type == "item.completed" and .item.type == "agent_message") | .item.text] | last end) as $text
    | (if any($ev[]; .type == "turn.completed") then null
       else ([$ev[] | select(.type == "turn.failed") | .error.message]
             + [$ev[] | select(.type == "error") | .message] | map(select(. != null)) | last)
            // (if $stderr != "" then $stderr else null end)
            // "codex exited \($rc) without a reply"
       end) as $error
    | ([$ev[] | select(.type == "turn.completed") | .usage | objects] | last) as $u
    | (if ($ENV.RA_CLI_GUARD // "") != "" and $ENV.CODEX_TRACE_PROVIDER == null then
         # exec has no model field, but emits a CLI notice if the server reroutes the model.
         ([$ev[] | select(.type == "item.completed" and .item.type == "error") | .item.message | strings
           | capture("\\Amodel rerouted: [A-Za-z0-9][A-Za-z0-9_.-]{0,95} -> (?<model>[A-Za-z0-9][A-Za-z0-9_.-]{0,95}) \\([^\\r\\n]+\\)\\z").model]
          | last) // (if $model == "" then "CLI-managed" else $model end)
       elif $model != "" then $model else null end) as $metric_model
    | {session_id: ($sid // (if $resume == "" then null else $resume end)), text: ($text // ""), error: $error,
       metrics: ({input_tokens: $u.input_tokens, output_tokens: $u.output_tokens,
                  cache_read_input_tokens: $u.cached_input_tokens, cache_creation_input_tokens: null} as $usage
                 | {model: $metric_model, duration_ms: null, num_turns: null,
                    total_cost_usd: null, usage: $usage,
                    # the tokens a turn cost (lib/tracing/turn_cost.py): usage is the thread total, so it is
                    # the turn alone only on a new session; codex_observe reads a resumed turn from the rollout
                    cost_usage: (if $resume == "" then $usage else null end)})}
    | if $ENV.RA_REPLY_TEXTS == "1" then
        . + {texts: ($public.texts // [$ev[] | select(.type == "item.completed" and .item.type == "agent_message") | .item.text
                     | strings | select(. != "")])}
      else . end
    # A resume can fail outright or start a fresh thread. Never use a fresh thread for a subscription.
    | if $no_tools == "1" and $resume != "" and
         (($error == null and $sid != null and $sid != $resume) or
          ($error // "" | test("^(?:Error: )?(?:no rollout found|no session found|thread not found)\\b"; "i"))) then
        . + {session_gone: true, error: "The saved session was not found.", text: "", session_id: null}
      else . end
    # An interactive turn can hit its limit after a tool call. Keep the notice even when replay is unsafe.
    | if $interactive and ($app == "quota" or $quota) then
        . + {limited: true, resets: ($failure | resets)}
      elif ($interactive | not) and ($error // "" | test("usage limit|hit your .*limit"; "i")) then
        . + {limited: true, resets: ($error | resets)}
      else . end
    | if ($app == null or $app == "model_refused") and
        (if $ENV.RA_READONLY == "1" then $model != "" else ($ENV.RA_MODEL // "") != "" end) and
        $ENV.CODEX_TRACE_PROVIDER == null and
        (if $interactive then $before_work and ($failure | test("\\A(?:" + $model_refusal + ")\\.?\\z"; "i"))
         else ($error // "" | test($model_refusal; "i")) end) then
        del(.limited, .resets)
        | . + {model_refused: true, error: (if $ENV.RA_READONLY == "1" then
                   "This account can\u0027t use review model \($model)."
                 else "This account can\u0027t use model \($model). Change or retire the profile." end),
               session_id: null}
      else . end
    | if $before_work then
        if .model_refused and $ENV.RA_READONLY != "1" and ($failure | test($model_refusal; "i")) then
            . + {safe_retry: "model_refused", unavailable: .error}
          elif $quota then
            . + {safe_retry: "quota", limited: true, resets: ($failure | resets)}
          elif $capacity or
               (($app == null or $app == "gateway") and
                (($interactive | not) or $gateway) and
                ($failure | gateway_rejection)) then
            del(.limited, .resets) | . + {safe_retry: "capacity", unavailable: "the model is at capacity"}
          elif ($interactive | not) and $app == null and ($failure | provider_status("503 Service Unavailable")) then
            del(.limited, .resets)
            | if $ENV.RA_UNATTENDED_ROUTE == "1" then . + {unavailable: "the provider returned 503"}
              else . + {safe_retry: "capacity", unavailable: "the model is at capacity"} end
          elif $ENV.RA_UNATTENDED_ROUTE == "1" and ($failure | provider_status("401 Unauthorized")) then
            del(.limited, .resets)
            | . + {safe_retry: "auth", unavailable: "provider authentication was rejected"}
          else . end
      else . end
    | if $gateway and .error != null then
        .gateway_failure = (if $interactive and .limited then "quota"
                            elif $interactive and $capacity then "capacity"
                            elif $app != null then $app
                            elif $interactive and $failure != "" then ($failure | gateway_error)
                            else (.error | gateway_error) end)
      else . end
    # Keep provider diagnostics out of interactive replies on both transports.
    | if ($interactive and .error != null and .model_refused != true) then
        .error = "The model could not complete the turn."
        | if (.resets // "" | test("\\Aat ((Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) ([1-9]|[12][0-9]|3[01])(st|nd|rd|th), [0-9]{4} )?([1-9]|1[0-2]):[0-5][0-9] [AP]M\\z"))
          then . else del(.resets) end
      else . end'
}
