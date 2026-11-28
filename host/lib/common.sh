# shellcheck shell=bash
# Helpers available to every provider.sh. Sourced as the agent user.

export PATH="$HOME/.local/bin:$PATH"

# setting KEY DEFAULT -> value of agent_settings[KEY] from Terraform, or DEFAULT.
setting() {
  local v
  v=$(jq -r --arg k "$1" '.settings[$k] // empty' "${RA_CONFIG:-/etc/remote-agent/config.json}")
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
  printf '%s' "${RA_MEMORY_DIR:-$HOME/agent-memory}"
}

# Files the owner sends in Telegram (lib/telegram_files.py FILES_DIR: ~/files/YYYY-MM-DD/).
# Agents may delete them when the owner asks, so sandboxed CLIs need it writable.
files_dir() {
  printf '%s' "$HOME/files"
}

# Agent-written trace events (lib/tracing.py: turn events, tg-send's action events). Sandboxed CLIs
# need it writable or tg-send's event is lost (it only warns).
turns_dir() {
  printf '%s' "${RA_TRACES:-/srv/agent/traces}/turns"
}

# The trace warehouse (lib/trace_analytics.py: warehouse.duckdb, dbt target/ and logs/, .lock).
# Sandboxed CLIs need it writable for `agentctl traces build|report|sql`.
warehouse_dir() {
  printf '%s' "${RA_TRACES:-/srv/agent/traces}/warehouse"
}

# The account's config dir (lib/accounts.py env sets RA_ACCOUNT_DIR, plus RA_ACCOUNT and the CLI's
# own config-dir variable). provider.sh reads the CLI's files only through this, never via a
# hard-coded ~/.<cli> path, so the same code serves the personal and the alt account.
account_dir() {
  [ -n "${RA_ACCOUNT_DIR:-}" ] || { echo "RA_ACCOUNT_DIR not set: run provider functions via agentctl or lib/accounts.py" >&2; return 1; }
  printf '%s' "$RA_ACCOUNT_DIR"
}

# share_into NAME...: for a alt account, links each NAME in the personal dir (RA_PERSONAL_DIR)
# into the account dir: non-secret setup (instructions, settings, skills) the agent needs in both.
# Missing sources are skipped; a regular file already there is left alone (logged). Never pass a
# login file: credentials are never shared or copied between accounts.
share_into() {
  local dir src dst name
  dir=$(account_dir) || return 1
  [ "${RA_ACCOUNT:-main}" != main ] || return 0
  for name in "$@"; do
    src="$RA_PERSONAL_DIR/$name" dst="$dir/$name"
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
