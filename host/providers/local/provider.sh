# shellcheck shell=bash
# Local model provider: Codex CLI pointed at the host's model gateway (docs/architecture/local-provider.md).
# Everything but the model comes from the codex provider, sourced below: the pinned codex binary, the
# bubblewrap sandbox, the exec-policy rule for `sudo ra-*`, MCP servers (providers/local/mcp.py), images,
# tool trace events (as provider "local") and session resume. The model is a gateway alias
# (docs/architecture/model-gateway.md), reached through a custom model provider in this account's
# config.toml (gateway_config.py), never a model directly. No ChatGPT login: the gateway's client key
# (/etc/remote-agent/model-gateway.json) is the only credential, handed to codex in RA_GATEWAY_API_KEY for
# the one run (codex's shell commands never get it: *KEY* variables are left out of their environment).
#
# Settings (agent_settings in Terraform):
#   local_model_alias           gateway alias (default local-qwen; luna = OpenAI, for the comparison)
#   local_chat_sandbox          deprecated default for profiles with no sandbox setting
#   local_turn_timeout_minutes  a longer turn is stopped and falls back (default 15)
#   local_wake_timeout_minutes  how long to wait for the GPU box (`sudo ra-gpu start --wait`, only when
#                               /usr/local/bin/ra-gpu exists and RA_GPU_READY isn't 1, i.e. outside the
#                               bridge's own wake) before falling back (default 10)
#   tool_trace                  on | off, as for codex
# A provider that sources this file (providers/deepseek) reads the same settings under its own name
# (LOCAL_AGENT below: deepseek_model_alias, ...).
#
# Not available -> fallback: when the gateway is off or not answering (after waiting while it is still starting:
# local_gateway_wait), the alias isn't set up (or the gateway answers 5xx, e.g. its 503), the GPU box doesn't
# become healthy, or the turn times out, provider_chat prints its JSON line with "unavailable": "<plain reason>"
# (and "error"); the bridge then runs the turn on agent_settings.chat_fallback with one line saying why
# (lib/chat/telegram_bridge.py). There are no usage limits: "limited" is never reported, and /usage says "not
# applicable" (usage.py).
#
# No provider_native_memory: the bridge appends the shared-memory rules (lib/agent_memory.py).
#
# Context window: Codex doesn't know the self-hosted model, so it assumes a huge window (it logged
# model_context_window 258400 against vLLM's 45056) and never compacts. Every run gets the alias's real window
# from the gateway's client file (context_windows, from host/gateway/models.json, which a test keeps equal to the
# GPU box's MAX_MODEL_LEN) and an auto-compact threshold: on chat turns the owner's chat_compact_at_tokens, at
# most 2/3 of the window (chat_compaction_launch), on other turns 2/3 of it (local_context_args). Per run (-c),
# not in config.toml: an alias change needs no rewrite.
#
# Lean prompt (lib/prompt_profile.py): the self-hosted model's context window is small, so chat turns get the
# short instructions (lib/prompts/agent-tasks-lean.md + agent-memory-lean.md, no MEMORY.md index inline) and
# only the MCP servers in agent_settings.local_mcp_servers (default: browser; providers/local/mcp.py).
# agent_settings.local_prompt_profile = "full" turns it off. scripts/prompt-size.py measures the prompt.

# shellcheck source=SCRIPTDIR/../codex/provider.sh
. "$(dirname "${BASH_SOURCE[0]}")/../codex/provider.sh"
# The codex functions this file wraps, kept under codex_* names.
eval "codex_$(declare -f provider_install)"
eval "codex_$(declare -f provider_check)"

# Accounts (lib/accounts.py): its own CODEX_HOME, apart from the codex provider's, so its sessions, config
# and rules never mix with the ChatGPT ones. lib/accounts.py leaves CODEX_HOME unset for the default
# account (the CLI's default dir), so local_home always sets it. No ACCOUNT_CREDENTIALS: nothing to log in to.
# shellcheck disable=SC2034 # read by lib/accounts.py
ACCOUNT_ENV=CODEX_HOME
# shellcheck disable=SC2034 # routing and accounts read this capability
ACCOUNT_BINDINGS=single
# shellcheck disable=SC2034 # read by lib/accounts.py
ACCOUNT_DIR=.codex-local
unset ACCOUNT_CREDENTIALS
# shellcheck disable=SC2034 # read by lib/skills.py
SKILLS_DIR=skills
# agentctl installs it, syncs its MCP servers and skills and shows it in status while
# agent_settings.model_gateway = "on" (agentctl gateway_providers).
# shellcheck disable=SC2034 # read by agentctl
USES_MODEL_GATEWAY=1
# Its CLI is codex (lib/cli_guard.py guards that name, not "local").
# shellcheck disable=SC2034 # read by lib/cli_guard.py
CLI_COMMAND=codex
# shellcheck disable=SC2034 # read by lib/prompt_profile.py
PROMPT_PROFILE=lean

# Who this is: another gateway provider (providers/deepseek) sources this file and sets these after it.
#   LOCAL_AGENT          the provider's name: messages, tool trace events, settings <name>_model_alias,
#                        <name>_chat_sandbox, <name>_turn_timeout_minutes, <name>_wake_timeout_minutes
#   LOCAL_ALIAS_DEFAULT  the alias when <name>_model_alias isn't set
#   LOCAL_ALIASES        the aliases <name>_model_alias may name (space-separated; empty: any)
LOCAL_AGENT=local
LOCAL_ALIAS_DEFAULT=local-qwen
# Read by chat_selection and the root-owned profile catalog.
# shellcheck disable=SC2034
CHAT_MODELS="qwen=local-qwen luna=luna flash=deepseek-flash pro=deepseek-pro"
LOCAL_ALIASES=""
LOCAL_DIR="$(dirname "${BASH_SOURCE[0]}")"
LOCAL_GATEWAY_CLIENT=${RA_GATEWAY_CLIENT_FILE:-/etc/remote-agent/model-gateway.json}
LOCAL_RA_GPU=${RA_GPU_TOOL:-/usr/local/bin/ra-gpu} # PR 4's wake tool; optional
LOCAL_PROVIDER_ID=ra-gateway                       # the [model_providers.<id>] table (gateway_config.py)

# The account dir as CODEX_HOME (codex refuses to start without it).
local_home() {
  local dir; dir=$(account_dir) || return 1
  mkdir -p "$dir" && chmod 700 "$dir" || return 1
  export CODEX_HOME="$dir"
}

# A conversation or profile may select a declared alias in RA_MODEL. An unqualified
# launch still reads the host setting, with the provider's usual validation.
local_alias() {
  local a=${RA_MODEL:-}
  if [ -n "$a" ]; then
    case " $CHAT_MODELS " in
      *"=$a "*) ;;
      *) [ -z "$LOCAL_ALIASES" ] && [ "${RA_TASK_KIND:-}" = task ] || return 1 ;;
    esac
  else
    a=$(setting "${LOCAL_AGENT}_model_alias" "$LOCAL_ALIAS_DEFAULT")
  fi
  [[ "$a" =~ ^[A-Za-z0-9._-]+$ ]] || return 1
  if [ -n "$LOCAL_ALIASES" ]; then
    case " $LOCAL_ALIASES " in *" $a "*) ;; *) return 1 ;; esac
  fi
  printf '%s' "$a"
}

# local_minutes SETTING DEFAULT: a whole number of minutes (the default when the setting isn't one).
local_minutes() {
  local m; m=$(setting "$1" "$2")
  [[ "$m" =~ ^[0-9]+$ ]] && [ "$m" -gt 0 ] || m=$2
  printf '%s' "$m"
}

local_turn_minutes() {
  local_minutes "${LOCAL_AGENT}_turn_timeout_minutes" 15
}

# local_client FIELD: a field of the gateway's client file ("" when missing).
local_client() {
  jq -r --arg f "$1" '.[$f] // empty | strings' "$LOCAL_GATEWAY_CLIENT" 2>/dev/null
}

# local_text_only ALIAS: exit 0 when the alias's model can't read images (the client file's text_only, from
# "vision": false in host/gateway/models.json).
local_text_only() {
  jq -e --arg a "$1" '(.text_only // []) | index($a) != null' "$LOCAL_GATEWAY_CLIENT" >/dev/null 2>&1
}

# local_self_hosted ALIAS: exit 0 when the gateway serves ALIAS from the GPU box (the client file's self_hosted).
local_self_hosted() {
  jq -e --arg a "$1" '(.self_hosted // []) | index($a) != null' "$LOCAL_GATEWAY_CLIENT" >/dev/null 2>&1
}

# local_window ALIAS: the alias's context window from the gateway's client file (nothing when it has none, e.g.
# luna: Codex's own default).
local_window() {
  local window
  window=$(jq -r --arg a "$1" '(.context_windows // {})[$a] // empty | numbers | floor' "$LOCAL_GATEWAY_CLIENT" 2>/dev/null) ||
    return 0
  [[ "$window" =~ ^[0-9]+$ ]] && [ "$window" -ge 1024 ] || return 0
  printf '%s' "$window"
}

# local_context_args ALIAS: the -c options that tell Codex the alias's real context window and compact at 2/3
# of it, one per line (nothing without a window). Turns other than chat turns, and chat turns whose compaction
# helper failed; chat turns compact at the owner's chat_compact_at_tokens, at most 2/3 of the window
# (lib/common.sh chat_compaction_launch). Option names checked in the pinned Codex 0.173.0 binary's config schema.
local_context_args() {
  local window
  window=$(local_window "$1")
  [ -n "$window" ] || return 0
  printf '%s\n' -c "model_context_window=$window" -c "model_auto_compact_token_limit=$((window * 2 / 3))"
}

# Read-only check of the gateway client configuration for this alias.
local_gateway_ready() {
  local alias=$1 problem
  if [ ! -r "$LOCAL_GATEWAY_CLIENT" ] || [ -z "$(local_client base_url)" ] || [ -z "$(local_client api_key)" ]; then
    echo "the model gateway is off (agent_settings.model_gateway)"
    return 1
  fi
  if ! jq -e --arg a "$alias" '.aliases | has($a)' "$LOCAL_GATEWAY_CLIENT" >/dev/null 2>&1; then
    echo "the model gateway has no alias $alias (agent_settings.${LOCAL_AGENT}_model_alias)"
    return 1
  fi
  problem=$(jq -r --arg a "$alias" '.aliases[$a] // empty | strings' "$LOCAL_GATEWAY_CLIENT" 2>/dev/null)
  if [ -n "$problem" ]; then
    echo "$alias isn't set up: $problem"
    return 1
  fi
}

# local_ready ALIAS: exit 0 when a turn can go to the gateway; else prints the plain reason (exit 1).
# Wakes the GPU box first for a self-hosted alias, when the wake tool is installed, and waits for a gateway that
# is still starting (local_gateway_wait).
local_ready() {
  local alias=$1
  local_gateway_ready "$alias" || return 1
  # RA_GPU_READY=1: the chat bridge already checked or woke the box, with the owner's warming-up notice
  # (lib/chat/gpu_wake.py); don't wake it twice.
  if [ "${RA_GPU_READY:-}" != 1 ] && local_self_hosted "$alias" && [ -x "$LOCAL_RA_GPU" ]; then
    local wake rc=0; wake=$(local_minutes "${LOCAL_AGENT}_wake_timeout_minutes" 10)
    timeout --foreground -k 10 "$((wake * 60))" sudo -n ra-gpu start --wait >&2 </dev/null || rc=$?
    # Same wording as the bridge's wake (gpu_wake.unavailable), so the fallback line reads the same.
    if [ "$rc" = 124 ] || [ "$rc" = 137 ]; then
      echo "the GPU box didn't start: the model server wasn't ready after $wake min"
      return 1
    elif [ "$rc" != 0 ]; then
      echo "the GPU box didn't start: ra-gpu couldn't start it"
      return 1
    fi
  fi
  local_gateway_wait "$(local_client base_url)"
}

# Waiting for a gateway that is just starting. ra-gateway.service is Type=simple, so systemd calls it active as soon as
# LiteLLM's process starts, while LiteLLM is still loading (right after a host wake). A turn whose first probe fails
# while the unit is active or activating probes again about every LOCAL_GATEWAY_POLL_MS, each time only after the
# unit still reads active or activating, until it answers or LOCAL_GATEWAY_START_SECONDS (counted from the first
# probe) have passed; then it falls back as before. The ceiling is one deadline: no sleep or probe runs past it, and
# an answer that comes after it doesn't count. It bounds how long a turn waits; it isn't a measured start time, so a
# gateway that takes longer still fails the turn. Constants, not settings (tests set them after sourcing this file).
# The unit name is model_gateway.py's UNIT.
LOCAL_GATEWAY_UNIT=ra-gateway.service
LOCAL_GATEWAY_START_SECONDS=120
LOCAL_GATEWAY_POLL_MS=2000

# local_now_ms: the wall clock in milliseconds (same clock as the probe's time.time()).
local_now_ms() {
  date +%s%3N
}

# local_gateway_answers BASE_URL [DEADLINE_MS]: exit 0 when the gateway's liveness probe (/health/liveliness, no
# key) answers within 5 s and, with DEADLINE_MS (local_now_ms time), before that deadline: the probe's timeout is
# cut to the time left, and nothing is sent once it has passed.
local_gateway_answers() {
  python3 -I -c 'import sys, time, urllib.request
timeout = 5.0
deadline = float(sys.argv[2]) / 1000 if len(sys.argv) > 2 else None
if deadline is not None:
    timeout = min(timeout, deadline - time.time())
    if timeout <= 0:
        sys.exit(1)
urllib.request.urlopen(sys.argv[1], timeout=timeout).close()
if deadline is not None and time.time() > deadline:
    sys.exit(1)' "${1%/v1}/health/liveliness" ${2:+"$2"} >/dev/null 2>&1
}

# local_gateway_starting: exit 0 while ra-gateway.service is active or activating (`systemctl is-active`, which
# any user may run: no sudo). No systemctl or no such unit counts as not starting.
local_gateway_starting() {
  local state
  state=$(systemctl is-active "$LOCAL_GATEWAY_UNIT" 2>/dev/null) || true
  case "$state" in active | activating) return 0 ;; esac
  return 1
}

# local_sleep_ms MS: sleep that many milliseconds.
local_sleep_ms() {
  sleep "$(($1 / 1000)).$(printf '%03d' $(($1 % 1000)))"
}

# local_gateway_wait BASE_URL: exit 0 once the gateway answers, waiting while it is just starting (above); else
# prints the plain reason (exit 1), with how long it waited when it did. One stderr line when it waits.
local_gateway_wait() {
  local base=$1 start deadline next now waited=""
  start=$(local_now_ms)
  local_gateway_answers "$base" && return 0
  if local_gateway_starting; then
    echo "waiting for the model gateway to start" >&2
    deadline=$((start + LOCAL_GATEWAY_START_SECONDS * 1000))
    next=$((start + LOCAL_GATEWAY_POLL_MS)) # each probe is due LOCAL_GATEWAY_POLL_MS after the last one started
    while :; do
      [ "$next" -lt "$deadline" ] || break
      now=$(local_now_ms)
      [ "$now" -ge "$next" ] || local_sleep_ms $((next - now))
      local_gateway_starting || break
      next=$(($(local_now_ms) + LOCAL_GATEWAY_POLL_MS))
      local_gateway_answers "$base" "$deadline" && return 0
    done
    waited=" (waited $((($(local_now_ms) - start + 500) / 1000)) s for it to start)"
  fi
  echo "the model gateway isn't answering$waited"
  return 1
}

# The [model_providers.ra-gateway] table in the account's config.toml (base URL from the client file).
local_write_config() {
  local base; base=$(local_client base_url)
  [ -n "$base" ] || return 1
  python3 -I "$LOCAL_DIR/gateway_config.py" "$(account_dir)/config.toml" "$base"
}

# local_unavailable SESSION WHY: the provider_chat line of a turn that didn't run on the model.
local_unavailable() {
  jq -nc --arg s "$1" --arg w "$2" \
    --arg a "$LOCAL_AGENT" '{session_id: (if $s == "" then null else $s end), text: "",
      error: "\($a) isn'"'"'t available: \($w)", unavailable: $w}
      | if $ENV.RA_ORDERED_ROUTE == "1" then . + {safe_retry: "provider_preflight"} else . end'
}

# local_finish RC TIMEOUT_MIN: codex_chat's JSON line (stdin) -> the local provider's. No usage limits
# ("limited"/"resets" dropped: an error text that looks like one is still just an error). A turn that timed
# out (RC 124/137 from timeout) or failed on the gateway or model (5xx, no connection, a cut stream) gets
# "unavailable"; other errors (4xx: a bad request, a full context window) stay plain errors.
local_finish() {
  jq -c --arg rc "$1" --arg min "$2" '
    del(.limited, .resets)
    | (.error // "") as $e
    | if ($rc == "124" or $rc == "137") and $e != "" then
        del(.safe_retry) | . + {unavailable: "the turn took longer than \($min) min"}
      elif $e == "" then .
      elif .safe_retry == "quota" then . + {limited: true}
      elif .safe_retry == "capacity" then . + {unavailable: "the model gateway returned 503"}
      elif ($e | test("\\b503\\b|service unavailable"; "i")) then . + {unavailable: "the model gateway says the model isn'"'"'t ready (503)"}
      elif ($e | test("\\b50[0248]\\b|bad gateway|gateway time-?out|internal server error"; "i")) then
        . + {unavailable: "the model backend failed (server error)"}
      elif ($e | test("connection refused|error sending request|failed to connect|connection reset|stream disconnected|timed out"; "i")) then
        . + {unavailable: "the model gateway couldn'"'"'t be reached"}
      else . end'
}

# local_box_state: the GPU box's state from `sudo -n ra-gpu status --json` (healthy, running, starting, stopping,
# stopped, absent), or nothing when ra-gpu isn't installed or didn't answer. ra-gpu writes its gpu.status
# action event under the turn's trace id (RA_TRACE_ID, kept through sudo).
local_box_state() {
  [ -x "$LOCAL_RA_GPU" ] || return 0
  timeout -k 5 60 sudo -n ra-gpu status --json </dev/null 2>/dev/null | tail -n 1 |
    jq -r '.state // empty | strings | select(test("^[a-z]+$"))' 2>/dev/null || true
}

# local_box_down STATE: a failed turn's JSON line (stdin) when the GPU box isn't healthy (STATE) -> a clear line
# instead of Codex's own text for a backend that's gone (with a stopped box it said "We're currently
# experiencing high demand"). A reply the model already gave (e.g. before its own `sudo ra-gpu stop`) is kept,
# with one line saying the turn ended there (also on the last of "texts", RA_REPLY_TEXTS), and doesn't fall back
# (no repeat of its tool calls elsewhere);
# without one the turn falls back, like any turn whose model went away.
local_box_down() {
  jq -c --arg st "$1" '
    if (.text // "") != "" then
      del(.unavailable, .safe_retry) | .error = null
      | "\n\n_The local model box is \($st), so this turn ended here._" as $note
      | .text += $note
      | if (.texts | type) == "array" and (.texts | length) > 0 then .texts[-1] += $note else . end
    else
      .error = "the local model box is \($st): the model couldn'"'"'t be reached"
      | .unavailable = "the GPU box is \($st)"
    end'
}

provider_install() {
  local_home || return 1
  codex_provider_install || return 1
  if [ -r "$LOCAL_GATEWAY_CLIENT" ]; then
    local_write_config || echo "warning: couldn't write the gateway provider into $(account_dir)/config.toml" >&2
  else
    echo "$LOCAL_AGENT: the model gateway is off (agent_settings.model_gateway); chats on it fall back"
  fi
}

provider_login() {
  echo "$LOCAL_AGENT needs no login: it uses the model gateway's key. Turn the gateway on"
  echo "(agent_settings.model_gateway = \"on\", then deploy) and set the alias's key (make gateway-secret)."
}

# 0 when it can be picked (codex installed, gateway on); the alias's state in the text. An alias that isn't
# set up still counts: its turns fall back, saying why.
provider_status() {
  local alias problem
  alias=$(local_alias) || { echo "$LOCAL_AGENT: agent_settings.${LOCAL_AGENT}_model_alias isn't a valid alias${LOCAL_ALIASES:+ (one of: $LOCAL_ALIASES)}"; return 1; }
  command -v codex >/dev/null 2>&1 || { echo "$LOCAL_AGENT: codex isn't installed (sudo agentctl install)"; return 1; }
  if [ "${RA_REQUIRE_READY:-}" = 1 ]; then
    local_gateway_ready "$alias" || return 1
    echo "$LOCAL_AGENT ($alias): ready (no login needed)"
    return 0
  fi
  if [ ! -r "$LOCAL_GATEWAY_CLIENT" ]; then
    echo "$LOCAL_AGENT: the model gateway is off (agent_settings.model_gateway)"
    return 1
  fi
  if ! jq -e --arg a "$alias" '.aliases | has($a)' "$LOCAL_GATEWAY_CLIENT" >/dev/null 2>&1; then
    echo "$LOCAL_AGENT ($alias): the model gateway has no such alias"
    [ -z "${RA_MODEL:-}" ]
  elif problem=$(jq -r --arg a "$alias" '.aliases[$a] // empty | strings' "$LOCAL_GATEWAY_CLIENT") && [ -n "$problem" ]; then
    echo "$LOCAL_AGENT ($alias): not set up: $problem"
    [ -z "${RA_MODEL:-}" ]
  else
    echo "$LOCAL_AGENT ($alias): ready (no login needed)"
  fi
}

provider_check() {
  local_home || return 1
  codex_provider_check
}

provider_serve() {
  local_home || return 1
  local alias; alias=$(local_alias) || return 1
  local_write_config || return 1
  local window_args; mapfile -t window_args < <(local_context_args "$alias")
  cd "$(workdir)" || return
  RA_GATEWAY_API_KEY=$(local_client api_key) codex_interactive "$LOCAL_AGENT" \
    -c "model_provider=\"$LOCAL_PROVIDER_ID\"" "${window_args[@]}" -m "$alias"
}

# Images: attached with --image like codex's, advertised unless the alias's model is text-only (the client
# file's text_only, e.g. deepseek-pro); the bridge then says it can't take images instead of sending them.
# The alias is the chat's (RA_MODEL, which the bridge passes here too) or the setting's, as for provider_chat.
# No "usage": there are no plan limits (usage.py says so in /usage). "local-model" while the alias is
# self-hosted (local-qwen, not luna): the bridge then wakes the GPU box before each turn, with the owner's
# warming-up notice, and passes RA_GPU_READY=1 (lib/chat/gpu_wake.py).
provider_features() {
  local alias images="images "
  alias=$(local_alias) || alias=""
  [ -n "$alias" ] && local_text_only "$alias" && images=""
  if [ -n "$alias" ] && local_self_hosted "$alias"; then
    echo "${images}documents local-model"
  else
    echo "${images}documents"
  fi
}

# One headless turn (same contract as codex's provider_chat), plus "unavailable" when it didn't reach the
# model; then the bridge falls back.
provider_chat() {
  local session=${1:-} msg alias why
  msg=$(cat) # read first, whatever happens: the bridge keeps it for the fallback
  if ! local_home; then
    local_unavailable "$session" "its config dir couldn't be created"
    return 0
  fi
  if ! alias=$(local_alias); then
    if [ -n "${RA_MODEL:-}" ]; then
      local_unavailable "$session" "this chat's model isn't a valid alias"
    else
      local_unavailable "$session" "agent_settings.${LOCAL_AGENT}_model_alias isn't a valid alias"
    fi
    return 0
  fi
  if ! why=$(local_ready "$alias"); then
    local_unavailable "$session" "$why"
    return 0
  fi
  local provider_args=() inline
  if [ "${CODEX_NO_TOOLS:-}" = 1 ]; then
    # --ignore-user-config excludes config.toml, including the gateway. Pass just our validated table.
    if ! inline=$(python3 -I "$LOCAL_DIR/gateway_config.py" --inline "$(local_client base_url)"); then
      local_unavailable "$session" "the gateway settings couldn't be read"
      return 0
    fi
    provider_args=(-c "$inline")
  elif ! local_write_config >&2; then
    local_unavailable "$session" "its Codex config couldn't be written"
    return 0
  fi
  local minutes tmp item configured_window="" window_args trace_args=()
  minutes=$(local_turn_minutes)
  chat_compaction_launch "$LOCAL_AGENT" "$alias" "$(local_window "$alias")"
  if [ -n "$CHAT_COMPACT_AT" ]; then
    mapfile -t window_args < <(codex_compact_items "${CHAT_COMPACT_ITEMS[@]}")
    for item in "${window_args[@]}"; do
      if [[ "$item" == model_context_window=* ]]; then configured_window=${item#*=}; fi
    done
  else
    mapfile -t window_args < <(local_context_args "$alias")
  fi
  if [[ "${RA_ATTEMPT_ID:-}" =~ ^t_[0-9a-f]{8,32}$ ]]; then
    trace_args=(-c "model_providers.$LOCAL_PROVIDER_ID.env_http_headers={x-ra-trace-id=\"RA_TRACE_ID\",x-ra-attempt-id=\"RA_ATTEMPT_ID\"}")
  fi
  tmp=$(mktemp)
  RA_GATEWAY_API_KEY=$(local_client api_key)
  export RA_GATEWAY_API_KEY CODEX_TIMEOUT=$((minutes * 60)) CODEX_TRACE_PROVIDER=$LOCAL_AGENT
  codex_chat "$alias" "$session" \
    -c "model_provider=\"$LOCAL_PROVIDER_ID\"" "${provider_args[@]}" \
    -c 'shell_environment_policy.exclude=["RA_GATEWAY_API_KEY"]' "${window_args[@]}" "${trace_args[@]}" <<<"$msg" >"$tmp"
  local out state
  out=$(local_finish "$CODEX_RC" "$minutes" <"$tmp")
  rm -f "$tmp"
  # A failed turn on the GPU box's model: is the box still up? (ra-gpu's own status, one call; only after a
  # failure.) Not healthy: say so plainly instead of Codex's generic error.
  if [ "$(jq -r '.error // empty' <<<"$out")" != "" ] && local_self_hosted "$alias" &&
    state=$(local_box_state) && [ -n "$state" ] && [ "$state" != healthy ] && [ "$state" != absent ]; then
    out=$(local_box_down "$state" <<<"$out")
  fi
  if [ -n "$CHAT_COMPACT_AT" ]; then
    out=$(chat_compaction_finish "$LOCAL_AGENT" "$alias" "$CHAT_COMPACT_AT" "$CHAT_CACHED_WINDOW" \
      "$configured_window" <<<"$out")
  fi
  printf '%s\n' "$out"
}
