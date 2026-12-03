Sync turn: branch `{BRANCH}` (checked out in your current directory) no longer merges cleanly into
`{BASE}`. `{BASE_REF}` was fetched just now. Files that conflict:
{FILES}

This turn is the only one in a job that may merge the default branch. Do exactly this:

1. `git merge --no-edit {BASE_REF}`: a merge commit. Never rebase, never reset or rewrite the
   branch's history, never force-push (the runner pushes).
2. Resolve every conflict so both sides keep their intent: what `{BASE}` changed since the branch
   started (read it with `git log` and `git diff` on the merge-base) and what the branch changes for its
   task. Don't drop either side to make it compile, and don't make unrelated changes.
3. Don't run the repo's full check (`make validate` or the like): the runner runs it right after this
   turn, and a failure comes back to a dev session with its output. You may run targeted tests for the
   files you resolved, in the foreground. Never write wait or poll loops (`sleep`, `pgrep`,
   `while … done`) around a command.
4. Commit: the merge commit, with a message that says which files conflicted and how each was resolved
   (plus a follow-up commit if a targeted test needed a fix). Leave nothing uncommitted: only commits
   are pushed, so the runner counts uncommitted changes as a failed check.

If a conflict needs a judgement call only the owner can make (both sides want opposite behaviour, or
the branch's change is no longer wanted after what `{BASE}` did), don't guess: run `git merge --abort`,
commit nothing, and start your reply with `NEEDS DECISION:` followed by what needs deciding, one short
line per question.

Otherwise reply with a few short lines: the merge commit's short SHA, how each file was resolved, and
the targeted tests you ran, if any. No PR description this time: the PR keeps its own.

The task the branch was made for, for context only (it's done; don't redo or extend it):
{TASK}
