#!/usr/bin/env bash
# Telegram /deploy ships only what you merged on GitHub. The agent host can push to main (its deploy key
# has write access and a private repo on GitHub Free has no branch protection), so deploy.sh runs this
# before planning: every commit the deploy adds must have been made by GitHub itself (committer
# "GitHub <noreply@github.com>", signed with a web-flow key from web-flow.gpg). PR merges, squash and
# rebase merges and web edits are; anything pushed with git isn't. The App and the PR token have no
# Contents write, so only you can make such commits on main (the Merge button).
#
# Which commits are checked (git rev-list --first-parent, so a merge's PR side is what you reviewed):
#   target descends from last-sha          last-sha..target on the first-parent line. Every one, not just
#                                          the tip: a commit pushed to main becomes the first parent of
#                                          the next merge.
#   target is last-sha or an ancestor      the target itself (redeploy or rollback: what came before it
#                                          was checked when last-sha was deployed)
#   main was rewritten (diverged)          merge-base..target on the first-parent line
#   no last-sha (first deploy), or         the target itself
#   last-sha isn't in the repo
#
# Offline on purpose: git verify against the vendored keys, no GitHub API call, token or rate limit, and
# nothing a commit can change (this file and the keys are in the deployer stack, laptop-applied).
#
# Usage: check-commits.sh <keyring> <target> [<last-sha>]   (run inside the clone)
#   ALLOWED   full SHAs you allowed from the laptop (make deploy-allow); they pass unsigned
# Exit 0: all good (prints what was checked). Exit 1: prints "<short> <subject>" per refused commit,
# newest first. Exit 2: setup error (printed).
set -euo pipefail

keyring=${1:?keyring} target=${2:?target} last=${3:-}
command -v gpg >/dev/null || { echo "gpg not found"; exit 2; }

GNUPGHOME=$(mktemp -d)
export GNUPGHOME
trap 'rm -rf "$GNUPGHOME"' EXIT
gpg --batch --quiet --import "$keyring" 2>/dev/null || { echo "can't import $keyring"; exit 2; }
# Trust exactly the primary keys in the keyring (the only keys this GNUPGHOME has).
trusted=$(gpg --batch --with-colons --list-keys 2>/dev/null | awk -F: '$1 == "pub" {p = 1; next} p && $1 == "fpr" {print $10; p = 0}')
[ -n "$trusted" ] || { echo "no keys in $keyring"; exit 2; }

if [ -z "$last" ] || ! git cat-file -e "$last^{commit}" 2>/dev/null; then
  scope="the commit itself (no earlier deploy to compare with)"
  commits=$target
elif git merge-base --is-ancestor "$last" "$target"; then
  if [ "$last" = "$target" ]; then
    scope="the commit itself (redeploy)"
    commits=$target
  else
    scope="every commit since ${last:0:7}"
    commits=$(git rev-list --first-parent "$last..$target")
  fi
elif git merge-base --is-ancestor "$target" "$last"; then
  scope="the commit itself (rollback)"
  commits=$target
else
  base=$(git merge-base "$last" "$target" || true)
  scope="every commit since ${base:0:7} (main was rewritten after ${last:0:7})"
  commits=$(git rev-list --first-parent ${base:+"$base.."}"$target")
fi

refused=()
for c in $commits; do
  if [[ " ${ALLOWED:-} " == *" $c "* ]]; then
    continue
  fi
  # %G?: G good, U good (key not ultimately trusted: expected, nothing is), Y good but the key has
  # expired since (the 2017 key), X good but the signature has expired. B/R/E/N: refused.
  # (\x1f, not a tab: read would merge the empty fields of an unsigned commit.)
  IFS=$'\x1f' read -r status primary committer <<<"$(git log -1 --format='%G?%x1f%GP%x1f%cn <%ce>' "$c")"
  if [[ "$status" =~ ^[GUXY]$ ]] && grep -qxF "$primary" <<<"$trusted" && [ "$committer" = "GitHub <noreply@github.com>" ]; then
    continue
  fi
  refused+=("$(git log -1 --format='%h %s' --abbrev=7 "$c")")
done

if [ "${#refused[@]}" -gt 0 ]; then
  printf '%s\n' "${refused[@]}"
  exit 1
fi
echo "Merged on GitHub: $scope"
