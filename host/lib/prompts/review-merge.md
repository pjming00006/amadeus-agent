Review of a merge resolution only. Branch `{BRANCH}` conflicted with `{BASE_REF}` in:
{FILES}

A sync turn merged `{BASE_REF}` into the branch: merge commit `{MERGE}`{LATER}. Check only that merge:

- `git show --cc {MERGE}`: the conflict hunks and how they were resolved.
- `git diff {MERGE}^1 {MERGE}`: what the merge brought onto the branch (should be `{BASE}`'s changes).
- `git diff {MERGE}^2 {MERGE}`: how the result differs from `{BASE}` (should be the branch's own change).
- Both sides keep their intent; nothing from either side was dropped or half-applied; no conflict
  markers are left; nothing unrelated was changed.
- The repo's check: the runner ran it after the sync turn: {VALIDATE}. Run `make validate` again only
  if the resolution makes you doubt that, in the foreground.

Original job brief for grading findings in the merge resolution:
{TASK}

Merge check now: {CHECK}
An unresolved conflict with `{BASE_REF}` is a blocker. Earlier review findings about the change itself
are out of scope here. Sync turn says:
{REPLY}
