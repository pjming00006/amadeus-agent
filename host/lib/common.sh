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
