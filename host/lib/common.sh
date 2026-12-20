# shellcheck shell=bash
# Helpers available to every provider.sh. Sourced as the agent user.

export PATH="$HOME/.local/bin:$PATH"

# Provider launches pass a copy of the settings. Keep it in this shell and out of child environments.
launch_settings_json=${RA_LAUNCH_SETTINGS-}
unset RA_LAUNCH_SETTINGS

# setting KEY DEFAULT -> value of agent_settings[KEY] from Terraform, or DEFAULT.
setting() {
  local v
  if [ -n "$launch_settings_json" ]; then
    v=$(jq -r --arg k "$1" '.[$k] // empty' <<<"$launch_settings_json")
  else
    v=$(jq -r --arg k "$1" '.settings[$k] // empty' "${RA_CONFIG:-/etc/remote-agent/config.json}")
  fi
  printf '%s' "${v:-$2}"
}

workdir() {
  local d
  d="$HOME/$(setting workdir workspace)"
  mkdir -p "$d"
  printf '%s' "$d"
}

# Shared memory folder for every agent (lib/shared-memory.sh sets it up; lib/agent_memory.py
# describes it to providers without native memory). Same default in both.
memory_dir() {
  if [ "${RA_SHARED_MEMORY_ENABLED:-1}" = 1 ]; then
    printf '%s' "${RA_MEMORY_DIR:-$HOME/agent-memory}"
  fi
}

# Files the owner sends in chat, e.g. Telegram (lib/chat/chat_files.py FILES_DIR: ~/files/YYYY-MM-DD/).
# Agents may delete them when the owner asks, so sandboxed CLIs need it writable.
files_dir() {
  printf '%s' "$HOME/files"
}

# Agent-written trace events (lib/tracing/tracing.py: turn events, tg-send's action events). Sandboxed CLIs
# need it writable or tg-send's event is lost (it only warns).
turns_dir() {
  printf '%s' "${RA_TRACES:-/srv/agent/traces}/turns"
}

# The trace warehouse (lib/tracing/trace_analytics.py: warehouse.duckdb, its .tmp spill dir, .lock).
# Sandboxed CLIs need it writable for `agentctl traces build|report|sql`.
warehouse_dir() {
  printf '%s' "${RA_TRACES:-/srv/agent/traces}/warehouse"
}

# Background dev jobs (lib/devjobs/dev_jobs.py ensure_cli_guard) set RA_CLI_GUARD to a directory of stubs named
# after the other agent CLIs (codex, claude, agent-dev, agentctl) that refuse to run. cli_guard_path
# prints PATH with that directory in front (plain PATH without it): provider_chat resolves its own CLI
# first, then starts it with this PATH so the agent's shell commands find the stubs, not the real CLIs.
cli_guard_path() {
  if [ -n "${RA_CLI_GUARD:-}" ] && [ -d "$RA_CLI_GUARD" ]; then
    printf '%s:%s' "$RA_CLI_GUARD" "$PATH"
  else
    printf '%s' "$PATH"
  fi
}

# An adapter could not launch its CLI, so the prompt never reached it.
# Other callers keep their existing startup error handling.
provider_start_failed() {
  [ "${RA_UNATTENDED_ROUTE:-}" = 1 ] || return 1
  jq -nc --arg why "$1" '{session_id: null, text: "", error: $why, unavailable: $why, safe_retry: "start_failed"}'
}

# Tap the stream before any command substitution, including the model-refusal and gateway wrappers.
# Only the filter inherits the preview writer. The model and its tools cannot write preview frames.
provider_live() {
  if [ -z "${RA_PROGRESS_FD:-}" ]; then
    "$@"
    return
  fi
  local relay adapter
  relay="$(dirname "${BASH_SOURCE[0]}")/chat/provider_progress.py"
  adapter="$(dirname "${BASH_SOURCE[1]}")/progress.py"
  (exec {RA_PROGRESS_FD}>&-; unset RA_PROGRESS_FD; "$@") |
    { python3 -I "$relay" "$adapter" 2>/dev/null || {
      # A failed reader may have consumed tool events. Both parsers treat a null
      # event as proof the stream is incomplete, even before a quota rejection.
      printf '\nnull\n'
      cat
    }; }
  return "${PIPESTATUS[0]}"
}

# jq 1.7 -R can split a UTF-8 character every 4095 bytes. Quote complete lines for
# normal jq input, leaving blank lines and JSON validation to each adapter.
# Both adapters treat "null" as an invalid event after fromjson, blocking replay.
provider_event_lines() {
  # Only interactive replies need the public view. Keep raw event strings separate from
  # its typed trailer, so provider JSON can never supply the trailer or affect retry evidence.
  local helper="" adapter=""
  if [ "${RA_REPLY_TEXTS:-}" = 1 ] && [ "${RA_ORDERED_ROUTE:-}" = 1 ] && [ "${RA_UNATTENDED_ROUTE:-}" != 1 ]; then
    helper="$(dirname "${BASH_SOURCE[0]}")/chat/provider_progress.py"
    adapter="$(dirname "${BASH_SOURCE[1]}")/progress.py"
  fi
  python3 -I -c 'import json, runpy, sys
helper, adapter = sys.argv[1:]
try:
    messages = runpy.run_path(helper)["Messages"](adapter) if helper else None
except Exception:
    messages = None
for raw in sys.stdin.buffer:
    try:
        line = raw.removesuffix(b"\n").decode("utf-8")
    except UnicodeDecodeError:
        line = "null"
    print(json.dumps(line))
    if messages and line.strip():
        messages.accept(line, preview=False)
if helper:
    print(json.dumps(messages.result() if messages else {"texts": []}))' "$helper" "$adapter" 2>/dev/null || {
    # Even a reader failure after a terminal rejection must block replay.
    local rc=$?
    printf '\n"null"\n'
    if [ -n "$helper" ]; then printf '%s\n' '{"texts":[]}'; fi
    return "$rc"
  }
}

# Names of the stubs in RA_CLI_GUARD, one per line (nothing without it).
cli_guard_names() {
  [ -n "${RA_CLI_GUARD:-}" ] && [ -d "$RA_CLI_GUARD" ] || return 0
  local f
  for f in "$RA_CLI_GUARD"/*; do
    [ -f "$f" ] && [ -x "$f" ] && printf '%s\n' "${f##*/}"
  done
  return 0
}

# The account's config dir (lib/accounts.py env sets RA_ACCOUNT_DIR, plus RA_ACCOUNT and the CLI's
# own config-dir variable). provider.sh reads the CLI's files only through this, never via a
# hard-coded ~/.<cli> path, so the same code serves every configured account.
account_dir() {
  [ -n "${RA_ACCOUNT_DIR:-}" ] || { echo "RA_ACCOUNT_DIR not set: run provider functions via agentctl or lib/accounts.py" >&2; return 1; }
  printf '%s' "$RA_ACCOUNT_DIR"
}

# share_into NAME...: for an account other than the default, links each NAME in the default account's
# dir (RA_DEFAULT_ACCOUNT_DIR) into the account dir: non-secret setup (instructions, settings, skills)
# the agent needs in each.
# Missing sources are skipped; a regular file already there is left alone (logged). Never pass a
# login file: credentials are never shared or copied between accounts.
share_into() {
  local dir src dst name
  dir=$(account_dir) || return 1
  [ -n "${RA_DEFAULT_ACCOUNT_DIR:-}" ] && [ "$dir" != "$RA_DEFAULT_ACCOUNT_DIR" ] || return 0
  for name in "$@"; do
    src="$RA_DEFAULT_ACCOUNT_DIR/$name" dst="$dir/$name"
    [ -e "$src" ] || continue
    if [ -L "$dst" ]; then
      [ "$(readlink "$dst")" = "$src" ] || ln -sfn "$src" "$dst"
    elif [ -e "$dst" ]; then
      echo "[accounts] $dst is a regular file/dir; left alone (delete it to share $src)" >&2
    else
      ln -s "$src" "$dst"
    fi
  done
}

# Pinned agent CLIs (README "Agent CLI versions"): each provider's cli-pin.json holds the version and the
# sha256 of every release file it installs; scripts/cli-pin.py writes it (make cli-pin).
# cli_pin FILE KEY -> the pinned version (KEY "version") or the sha256 of release file/platform KEY.
cli_pin() {
  if [ "$2" = version ]; then
    jq -er '.version | strings' "$1"
  else
    jq -er --arg k "$2" '.sha256[$k] | strings' "$1"
  fi
}

# pinned_download URL SHA256 DEST: downloads URL to DEST and keeps it only if its sha256 is SHA256.
pinned_download() {
  local url=$1 want=$2 dest=$3 got
  [[ "$want" =~ ^[0-9a-f]{64}$ ]] || { echo "no valid pinned sha256 for $url" >&2; return 1; }
  curl -fsSL --proto '=https' -o "$dest" "$url" || { rm -f "$dest"; echo "download failed: $url" >&2; return 1; }
  got=$(sha256sum "$dest" | cut -d' ' -f1)
  if [ "$got" != "$want" ]; then
    rm -f "$dest"
    echo "checksum mismatch, not installed: $url (got $got, pinned $want)" >&2
    return 1
  fi
}

# Chat compaction (lib/model_capabilities.py, docs/architecture/chat-compaction.md). Chat turns only: not
# tasks, follow-ups, mail, decision or failure turns, dev jobs or reviewers.
chat_compaction_turn() {
  [ "${RA_ORDERED_ROUTE:-}" = 1 ] && [ -n "${RA_CONV_ID:-}" ] && [ -z "${RA_TASK_KIND:-}" ] &&
    [ "${RA_READONLY:-}" != 1 ] && [ -z "${RA_CLI_GUARD:-}" ]
}

# chat_compaction launch|record PROVIDER MODEL [WINDOW]: model_capabilities.py for this profile (the login is
# RA_ACCOUNT; MODEL "" = the CLI's or host setting's). launch prints the compaction point, the window (0 = unknown)
# and then the CLI's launch items, one per line; nothing when the helper failed (the CLI's own default then).
chat_compaction() {
  local lib; lib=$(dirname "${BASH_SOURCE[0]}")
  python3 -I -B -c 'import sys
sys.path.insert(0, sys.argv[1])
import model_capabilities
sys.exit(model_capabilities.main(sys.argv[2:]))' "$lib" "$1" "$2" "${RA_ACCOUNT:-}" "${@:3}" 2>/dev/null
}

# chat_compaction_finish PROVIDER MODEL POINT CACHED_WINDOW [CONFIGURED_WINDOW]: add the launch point and
# prefer the explicitly configured window over a CLI observation. Save any window that differs from the cache.
chat_compaction_finish() {
  local line tagged window
  line=$(cat)
  [ -n "$line" ] || return 0
  if [[ "$3" =~ ^[0-9]+$ ]] &&
    tagged=$(jq -c --argjson c "$3" --arg w "${5:-}" '
      if (.metrics | type) == "object" then
        .metrics.compact_at_tokens = $c | if $w != "" then .metrics.context_window = ($w | tonumber) else . end
      else . end' \
      <<<"$line" 2>/dev/null); then
    line=$tagged
  fi
  window=$(jq -r 'try (.metrics.context_window | numbers | floor) catch empty' <<<"$line" 2>/dev/null | tail -1) || window=""
  if [[ "$window" =~ ^[0-9]+$ ]] && [ "$window" != "${4:-0}" ]; then
    chat_compaction record "$1" "$2" "$window" || true
  fi
  printf '%s\n' "$line"
}

# chat_compaction_launch PROVIDER MODEL [WINDOW]: sets CHAT_COMPACT_AT, CHAT_CACHED_WINDOW (0 = unknown)
# and CHAT_COMPACT_ITEMS (flags or environment assignments). They stay empty outside chat or on helper failure.
# shellcheck disable=SC2034 # the CHAT_COMPACT_* variables are read by provider.sh
chat_compaction_launch() {
  CHAT_COMPACT_AT=""
  CHAT_CACHED_WINDOW=""
  CHAT_COMPACT_ITEMS=()
  chat_compaction_turn || return 0
  local out=()
  mapfile -t out < <(chat_compaction launch "$1" "$2" "${@:3}")
  [[ "${out[0]:-}" =~ ^[0-9]+$ ]] && [[ "${out[1]:-}" =~ ^[0-9]+$ ]] || return 0
  CHAT_COMPACT_AT=${out[0]}
  CHAT_CACHED_WINDOW=${out[1]}
  CHAT_COMPACT_ITEMS=("${out[@]:2}")
}
