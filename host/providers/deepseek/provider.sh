# shellcheck shell=bash
# DeepSeek provider: Codex CLI on the model gateway with a DeepSeek alias (docs/architecture/deepseek-provider.md).
# It is the local provider (providers/local/provider.sh, sourced below) under another name: same pinned codex,
# sandbox, gateway config, readiness checks, "unavailable" fallback, tool traces and session resume. What
# differs is set here: its own CODEX_HOME, its settings (deepseek_*), the aliases it may use, and the full
# prompt profile (no PROMPT_PROFILE line: DeepSeek's window is big, so the full instructions, memory index and
# every MCP server meant for it). The aliases are hosted (backend deepseek), so there is never a GPU wake and
# never the "local-model" feature.
#
# Settings (agent_settings in Terraform):
#   deepseek_model_alias           deepseek-flash (default) or deepseek-pro; anything else -> fallback. The
#                                  default for /new deepseek and unqualified background routes. An exact
#                                  conversation or background route passes RA_MODEL per attempt.
#   deepseek_chat_sandbox          deprecated default for profiles with no sandbox setting
#   deepseek_turn_timeout_minutes  a longer turn is stopped and falls back (default 15)
#   deepseek_mcp_servers           which MCP servers to register (providers/deepseek/mcp.py; default all)
#   deepseek_prompt_profile        full (default) | lean (lib/prompt_profile.py)
#   model_gateway_daily_usd_<alias>  the gateway's daily budget per alias (default 2)
#
# Images: deepseek-flash reads them, deepseek-pro doesn't ("vision": false in host/gateway/models.json), so
# provider_features drops "images" while the alias (the chat's or the setting's) is deepseek-pro.

# shellcheck source=SCRIPTDIR/../local/provider.sh
. "$(dirname "${BASH_SOURCE[0]}")/../local/provider.sh"
# local's provider_chat, kept under local_provider_chat (provider_chat below is the one the bridge finds).
eval "local_$(declare -f provider_chat)"

# Accounts (lib/accounts.py): its own CODEX_HOME, apart from codex's and local's.
# shellcheck disable=SC2034 # read by lib/accounts.py
ACCOUNT_ENV=CODEX_HOME
# shellcheck disable=SC2034 # routing and accounts read this capability
ACCOUNT_BINDINGS=single
# shellcheck disable=SC2034 # read by lib/accounts.py
ACCOUNT_DIR=.codex-deepseek
# shellcheck disable=SC2034 # read by lib/skills.py
SKILLS_DIR=skills
# agentctl installs it, syncs its MCP servers and skills and shows it in status while
# agent_settings.model_gateway = "on" (agentctl gateway_providers).
# shellcheck disable=SC2034 # read by agentctl
USES_MODEL_GATEWAY=1
# shellcheck disable=SC2034 # read by lib/cli_guard.py
CLI_COMMAND=codex
# No dev jobs on it (docs/architecture/deepseek-provider.md): agent-dev and job routing read this line
# (ra_common/routes.py).
# shellcheck disable=SC2034 # read by ra_common/routes.py
DEV_JOBS=no
# Not lean: local's PROMPT_PROFILE is a shell variable only; lib/prompt_profile.py reads this file's own line.
unset PROMPT_PROFILE

# shellcheck disable=SC2034 # read by providers/local/provider.sh
LOCAL_AGENT=deepseek
# shellcheck disable=SC2034 # read by providers/local/provider.sh
LOCAL_ALIAS_DEFAULT=deepseek-flash
# shellcheck disable=SC2034 # read by providers/local/provider.sh
LOCAL_ALIASES="deepseek-flash deepseek-pro"
# Per-conversation models for Telegram (lib/chat/chat_selection.py reads this line): /new deepseek flash|pro
# [message]. word=alias pairs, each alias one of LOCAL_ALIASES; the first is LOCAL_ALIAS_DEFAULT (a test
# checks both). The bridge hands the pick to provider_chat and provider_features as RA_MODEL; the setting
# named by CHAT_MODEL_SETTING stays the default (bare /new deepseek, scheduled tasks).
# shellcheck disable=SC2034 # read by lib/chat/chat_selection.py
CHAT_MODELS="flash=deepseek-flash pro=deepseek-pro"
# shellcheck disable=SC2034 # read by lib/chat/chat_selection.py
CHAT_MODEL_SETTING=deepseek_model_alias

provider_chat() {
  local_provider_chat "$@"
}
