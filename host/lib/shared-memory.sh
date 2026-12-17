#!/usr/bin/env bash
# shared-memory.sh: one memory folder and one instructions file for every agent on the host.
# Run by `agentctl install` as the agent user; idempotent. Steps:
#   1. create ~/agent-memory (with an empty MEMORY.md index) and set Claude Code's
#      autoMemoryDirectory to it in Claude's settings (other keys kept);
#   2. migrate every ~/.claude/projects/*/memory/ into it: files move over, identical
#      duplicates are dropped, name clashes with different content are kept under a new
#      name (logged), MEMORY.md lines are merged without duplicates; each emptied old dir
#      becomes a symlink to ~/agent-memory;
#   3. move ~/.claude/CLAUDE.md (if a regular file) to ~/agent-memory/INSTRUCTIONS.md and
#      link ~/.claude/CLAUDE.md and ~/.codex/AGENTS.md to it. Never creates its contents.
# Nothing is ever deleted unless an identical copy is already in ~/agent-memory.
# Usage: shared-memory.sh [enabled|legacy|disabled] [ACCOUNT...]: the ACCOUNTs are the install's accounts
# other than the default (agent_settings.accounts), whose dirs are ~/.claude-ACCOUNT and ~/.codex-ACCOUNT.
# RA_MEMORY_DIR overrides the folder (tests).
set -euo pipefail

MEM=${RA_MEMORY_DIR:-$HOME/agent-memory}
INDEX=$MEM/MEMORY.md
INSTR=$MEM/INSTRUCTIONS.md

log() { printf '[shared-memory] %s\n' "$*" >&2; }

claude_dirs=("$HOME/.claude") codex_dirs=("$HOME/.codex")
for account in "${@:2}"; do
  [[ "$account" =~ ^[a-z][a-z0-9]{0,15}$ ]] || { log "ignoring account name '$account'"; continue; }
  claude_dirs+=("$HOME/.claude-$account") codex_dirs+=("$HOME/.codex-$account")
done

# Remove the wiring created by this script while preserving the shared files and
# unrelated provider settings. Other accounts may have their own settings files.
if [ "${1:-}" = disabled ]; then
  shared=$(realpath -m -- "$MEM")
  shopt -s nullglob
  for settings in "${claude_dirs[@]/%//settings.json}"; do
    [ -s "$settings" ] || continue
    settings=$(realpath -- "$settings")
    current=$(jq -r 'if type == "object" then .autoMemoryDirectory // empty else error("Expected a JSON object") end' "$settings")
    if [[ "$current" = \~/* ]]; then current=$HOME/${current:2}; fi
    if [[ "$current" = /* ]]; then
      current=$(realpath -m -- "$current")
      if [[ "$current" = "$shared" || "$current" = "$shared/"* ]]; then
        tmp=$(mktemp "$settings.XXXXXX")
        jq 'del(.autoMemoryDirectory)' "$settings" >"$tmp"
        chmod --reference="$settings" "$tmp"
        mv -- "$tmp" "$settings"
      fi
    fi
  done
  # Other accounts' instruction links first: they may point at the default one, which is unlinked after them.
  links=()
  for d in "${claude_dirs[@]:1}" "${claude_dirs[0]}"; do links+=("$d/CLAUDE.md"); done
  for d in "${codex_dirs[@]:1}" "${codex_dirs[0]}"; do links+=("$d/AGENTS.md"); done
  for d in "${claude_dirs[@]}"; do links+=("$d"/projects/*/memory); done
  for link in "${links[@]}"; do
    if [ -L "$link" ]; then
      current=$(realpath -m -- "$link")
      if [[ "$current" = "$shared" || "$current" = "$shared/"* ]]; then rm -- "$link"; fi
    fi
  done
  exit 0
fi

# --- 1. folder + Claude setting ------------------------------------------------
mkdir -p "$MEM"
chmod 700 "$MEM"
[ -e "$INDEX" ] || : >"$INDEX"

mkdir -p "$HOME/.claude"
default_settings=$HOME/.claude/settings.json
settings_files=("$default_settings")
if [ "${1:-}" = enabled ]; then
  for d in "${claude_dirs[@]:1}"; do
    if [ -f "$d/settings.json" ] && ! [ "$d/settings.json" -ef "$default_settings" ]; then
      settings_files+=("$d/settings.json")
    fi
  done
fi
for settings in "${settings_files[@]}"; do
  if [ "${1:-}" = enabled ]; then settings=$(realpath -m -- "$settings"); fi
  if [ ! -s "$settings" ]; then
    echo '{}' >"$settings"
  fi
  if ! jq -e 'type == "object"' "$settings" >/dev/null 2>&1; then
    log "warning: $settings is not a JSON object; left alone (set autoMemoryDirectory=$MEM by hand)"
    if [ "${1:-}" = enabled ]; then exit 1; fi
  elif [ "$(jq -r '.autoMemoryDirectory // empty' "$settings")" != "$MEM" ]; then
    tmp=$(mktemp "$settings.XXXXXX")
    jq --arg d "$MEM" '.autoMemoryDirectory = $d' "$settings" >"$tmp"
    chmod --reference="$settings" "$tmp" 2>/dev/null || true
    mv "$tmp" "$settings"
    log "Claude autoMemoryDirectory set to $MEM"
  fi
done

# --- 2. migrate per-project Claude memory --------------------------------------

# Same content? (files or directories)
same() { diff -rq -- "$1" "$2" >/dev/null 2>&1; }

# A free name in $MEM for entry NAME coming from project SLUG: name.<slug>.md, name.<slug>-2.md, ...
free_name() {
  local name=$1 slug=$2 base ext cand n=1
  if [[ "$name" == *.* ]]; then base=${name%.*}; ext=.${name##*.}; else base=$name; ext=; fi
  cand="$base.$slug$ext"
  while [ -e "$MEM/$cand" ] || [ -L "$MEM/$cand" ]; do
    n=$((n + 1))
    cand="$base.$slug-$n$ext"
  done
  printf '%s' "$cand"
}

# Link target of an index line "- [Title](file.md) — hook", or "" if it has none.
line_target() { sed -nE 's/^[^]]*\]\(([^)]+)\).*/\1/p' <<<"$1" | head -1; }

# Appends LINE unless it is an exact duplicate. If another line points to the same file,
# keep this differing line in a migration archive rather than silently discarding its notes.
add_index_line() {
  local line=$1 target
  [ -n "${line//[[:space:]]/}" ] || return 0
  grep -qxF -- "$line" "$INDEX" && return 0
  target=$(line_target "$line")
  if [ -n "$target" ] && grep -qF -- "]($target)" "$INDEX"; then
    local archive=$MEM/.migration/${slug}.MEMORY.md
    mkdir -p "$MEM/.migration"
    [ ! -s "$archive" ] || [ -z "$(tail -c1 "$archive")" ] || echo >>"$archive"
    printf '%s\n' "$line" >>"$archive"
    log "warning: kept conflicting index line in $archive: $line"
    return 0
  fi
  # Keep the index newline-terminated before appending.
  [ ! -s "$INDEX" ] || [ -z "$(tail -c1 "$INDEX")" ] || echo >>"$INDEX"
  printf '%s\n' "$line" >>"$INDEX"
}

migrate_dir() {
  local src=$1 slug entry name dest new line
  slug=$(basename "$(dirname "$src")")
  slug=${slug#-}
  local renames=("")  # "old<TAB>new" for this dir's index lines; empty sentinel is safe under Bash set -u
  shopt -s nullglob dotglob
  for entry in "$src"/*; do
    name=$(basename "$entry")
    [ "$name" = MEMORY.md ] && continue
    dest=$MEM/$name
    if [ ! -e "$dest" ] && [ ! -L "$dest" ]; then
      mv -- "$entry" "$dest"
    elif same "$entry" "$dest"; then
      rm -rf -- "$entry"
    else
      new=$(free_name "$name" "$slug")
      mv -- "$entry" "$MEM/$new"
      renames+=("$name"$'\t'"$new")
      log "name clash: $src/$name differs from $dest; kept it as $MEM/$new"
    fi
  done
  shopt -u nullglob dotglob

  if [ -f "$src/MEMORY.md" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
      local r
      for r in "${renames[@]}"; do
        [ -n "$r" ] || continue
        line=${line//"](${r%%$'\t'*})"/"](${r#*$'\t'})"}
      done
      add_index_line "$line"
    done <"$src/MEMORY.md"
    rm -f -- "$src/MEMORY.md"
  fi

  if rmdir -- "$src" 2>/dev/null; then
    # Sessions started before the setting took effect still write here; send them along.
    ln -s "$MEM" "$src"
    log "migrated $src -> $MEM"
  else
    log "warning: $src not empty after migration; left in place"
  fi
}

# The main dir (Claude's slug of ~/workspace) goes first, so its files keep their names.
main_dir=$HOME/.claude/projects/$(printf '%s' "$HOME/workspace" | sed 's/[^A-Za-z0-9]/-/g')/memory
shopt -s nullglob
for d in "$main_dir" "$HOME"/.claude/projects/*/memory; do
  [ -L "$d" ] && continue
  [ -d "$d" ] || continue
  migrate_dir "$d"
done
shopt -u nullglob

# --- 3. shared instructions ----------------------------------------------------

# Makes LINK a symlink to $INSTR. A regular file there is dropped when identical to
# $INSTR; when $INSTR doesn't exist yet and MAY_MOVE=1 it becomes $INSTR; otherwise it
# is left alone (logged). A symlink to somewhere else is left alone too.
link_instructions() {
  local link=$1 may_move=$2
  mkdir -p "$(dirname "$link")"
  if [ -L "$link" ]; then
    [ "$(readlink "$link")" = "$INSTR" ] && return 0
    log "warning: $link is a symlink to $(readlink "$link"), not $INSTR; left alone"
    return 0
  elif [ -e "$link" ]; then
    if [ ! -e "$INSTR" ] && [ "$may_move" = 1 ]; then
      mv -- "$link" "$INSTR"
      chmod 600 "$INSTR"
      log "moved $link to $INSTR"
    elif [ -e "$INSTR" ] && same "$link" "$INSTR"; then
      rm -f -- "$link"
    else
      log "warning: $link differs from $INSTR; left alone (merge it into $INSTR by hand and delete it, then rerun agentctl install)"
      return 0
    fi
  fi
  [ -e "$INSTR" ] || return 0 # nothing to share yet; never create the contents here
  ln -s "$INSTR" "$link"
  log "linked $link -> $INSTR"
}

# ~/.claude/CLAUDE.md is the source of the shared file; Codex reads ~/.codex/AGENTS.md.
link_instructions "$HOME/.claude/CLAUDE.md" 1
link_instructions "$HOME/.codex/AGENTS.md" 0
