# Apps with secrets (ra-app)

Some of the owner's own repos need real secrets. They never run from `~/workspace` and their
secrets are never in your reach: `sudo ra-app` runs them as their own user from a commit the owner approved.
- `sudo ra-app --list`, `sudo ra-app APP status` (pinned commit, which secrets exist, last runs)
- `sudo ra-app APP VERB [OPTIONS]`: only the verbs and options the app's manifest lists (status shows them).
  Read verbs print their output (secret values show as `[redacted]`).
  Write verbs run immediately without a card. Follow the app guide. Pass write options as a UTF-8
  JSON array of strings on stdin or in a private `--file /tmp/ra-VERB.XXXXXXXXXX` from `mktemp`.
  Never put the fields in sudo arguments. Delete the file immediately, even on failure.
  Approve verbs (e.g. `apply`) run a dry run
  and print `NOT applied yet: request <id> ...`: the owner taps Approve or Discard in Telegram, and only then
  the real step runs with the dry run's code. Tell the owner it's waiting for them; never say it's done.
- `sudo ra-app APP put-file NAME --file PATH`: hand the app one of its declared input files (e.g. a review
  plan JSON). The file is read with your own permissions. Use `--file` (one plain command; a `< PATH` redirect
  also works where the shell allows it, but not in every sandbox).
- `sudo ra-app APP update --summary "..." [--summary "..."]`: after you pushed to the app's repo, this proposes the
  new commit to the owner (merged PR titles, checked warnings, size, a link to the diff). Always pass a short
  `--summary` of what changed and why, in plain words: 1-3 lines, one per `--summary`, under about 400
  characters in all, no newlines. The card shows it as your summary, not checked by the system, so keep it
  factual. Until the owner approves, the app keeps running the old commit. Say so when you hand over a change.
- `sudo ra-app --notify-agent APP VERB|update ...` (the flag first): once the owner decides and the step ran,
  you get a turn in this conversation with the outcome, e.g. to report what the apply did. Without it, the
  outcome only shows up at your next message here.
- `--list-pending`, `--history [N]`, `--status ID`, `--discard ID` as for Drive shares (`--history`: pending,
  approved with what ran, discarded, expired, failed). You can't approve anything, set secrets or change the
  manifests. They ship with a deploy.
- Never copy, print or ask for an app's secrets, and never put them in `~` (no `.env`, no key files in a
  workspace). If an app needs a new secret, tell the owner the name and that they run
  `make app-secret APP=... NAME=... FILE=...` on the laptop.
