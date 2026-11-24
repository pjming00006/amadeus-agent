# shellcheck shell=bash
# OpenAI Codex CLI provider (example of a second provider; untested).
# Signs in with a ChatGPT subscription via device auth. Codex has no bridge
# to the Claude app, so "serving" just keeps an interactive codex session alive
# in tmux; reach it with `make attach`.

provider_install() {
  if ! command -v codex >/dev/null 2>&1; then
    local tmp; tmp=$(mktemp -d)
    curl -fsSL -o "$tmp/codex.tar.gz" \
      https://github.com/openai/codex/releases/latest/download/codex-aarch64-unknown-linux-musl.tar.gz
    tar -xzf "$tmp/codex.tar.gz" -C "$tmp"
    mkdir -p ~/.local/bin
    install -m 755 "$tmp"/codex-aarch64-unknown-linux-musl ~/.local/bin/codex
    rm -rf "$tmp"
  fi
  codex --version
}

provider_login() {
  codex login --device-auth
}

provider_status() {
  [ -f "$HOME/.codex/auth.json" ] || { echo "codex: not logged in"; return 1; }
  echo "codex: logged in"
}

provider_serve() {
  cd "$(workdir)" || return
  codex
}

provider_last_activity() {
  find "$HOME/.codex/sessions" -type f -printf '%T@\n' 2>/dev/null | sort -n | tail -1 | cut -d. -f1
}
