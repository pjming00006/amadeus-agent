Part of the setup and usage guides. Index: [README](../../README.md).

## Apps with secrets (ra-app)

Some of your own repos need real secrets: bank access (Plaid), a Google service account. The agent reads
untrusted content and can push to your repos (GitHub Free has no branch protection on private repos), so it must
never hold those secrets, and code it can edit must not run with them until you approved that exact commit.
`sudo ra-app` does both. It's a root-owned runner next to ra-drive, driven by one manifest per app in
`host/apps/` or [optional modules](../../host/modules/) (a made-up example:
[`tests/fixtures/ra_app/exampleLedger.json`](../../tests/fixtures/ra_app/exampleLedger.json)):

```
sudo ra-app --list                       sudo ra-app APP status
sudo ra-app APP update [--summary TEXT]...   (up to 3 times, one line each)
sudo ra-app APP VERB [OPTIONS]           sudo ra-app APP put-file NAME --file PATH
sudo ra-app --list-pending | --discard ID   sudo ra-app --history [N] | --status ID
```

- **Pinned code.** The app never runs from `~/workspace`. `update` fetches `origin/main` as root with the app's
  **own read-only deploy key** and shows you the new commit in Telegram. **Approve** pins exactly that commit and
  builds its venv; until then the old commit keeps running. Review the diff before you approve: approved code can
  do anything with its own secrets and data. The card:
  - the merged PRs, newest first (`PR #7 Title`, from GitHub's merge and squash commits); without PRs, the newest
    3 commit subjects
  - "What changed (written by the agent, NOT checked by the system)": the agent's `--summary` lines, if it gave
    any. Treat them as the agent's claim, not a fact
  - "Facts the system checked": warnings ra-app found itself (dependencies changed, files that run on
    install/import, watched paths, force-push or a vanished pinned commit), then `22 files · +410 −880`
  - the expiry in your time zone (`Expires: Fri 20:23`) and the GitHub link to the full diff
  If it doesn't fit one Telegram message, the agent's summary lines go first, then the oldest PR lines.
- **Own user, own secrets.** Each app runs as `ra-app-<app>` in a systemd sandbox. It can read only its own
  secrets (handed over per run, never readable by the agent) and its data dir `/srv/agent/apps/<app>/data`, not
  `~`, `~/.ssh`, the agent logins, other apps or the instance role. Secret values in the output are replaced by
  `[redacted]` before the agent sees it (best effort).
- **Only the manifest's verbs.** Each verb maps to a fixed argv; options are only the declared ones, each value
  checked by a regex. `read` verbs run at once. `approve` verbs run the dry run, then send you its summary and
  approval code with **Approve / Discard**; your tap runs the real step with exactly that code (refused if the
  pinned commit or an input file changed since the dry run). Signed and single-use like a Drive share. The card
  starts with a "Summary": up to 3 dry-run lines that match the verb's `"summary"` regex in the manifest (e.g. the
  totals and the approval code), then the dry run's last 15 lines (it says how many earlier ones were left out).
- `put-file` lets the agent hand the app a declared input file (e.g. a review plan JSON); nothing else.
- **Network allowlist (`egress`).** With `"egress": ["production.plaid.com", ...]` in the manifest, the app's runs
  have no direct network: everything goes through a proxy run by ra-app that lets through only those hostnames
  (`*.example.com` for subdomains), so even approved code or a bad dependency can't send the secrets anywhere
  else. Refused hosts are listed at the end of the output (`[ra-app: network: refused HOST: not on the app's
  egress list]`): add a host to the manifest (a remote-agent PR + deploy) if the app really needs it. The venv
  build (pip) isn't limited. Without `egress`, a run reaches any host.
- **Watched paths (`watch`).** Paths like `plaid_integration/` or `requirements.txt`: when an update touches one,
  its Telegram card says `⚠️ Touches watched paths: ...` under "Facts the system checked". Read that diff closely.

### Repo trust tiers

| Tier | What | Rule |
|---|---|---|
| **0** | your own repos | write deploy key (`make repo-add`), `~/workspace/<repo>`, normal work |
| **0 + secrets** | your repos that need real secrets | develop as tier 0; run with secrets **only** via `sudo ra-app`; secrets never in `~` |
| **1** | third-party repos from the internet | no deploy key, not on the GitHub App/token; pinned, credential-free clone in `~/sandbox/OWNER__REPO`; static review first (install hooks, network calls, obfuscation); run only via `ra-sandbox` (bubblewrap, no host secrets; see `bin/ra-sandbox` above) |

A fork you modify counts as tier 0; merging upstream into it is a reviewed diff. Every agent gets these rules
(`host/lib/prompts/agent-tasks.md`, "Repo trust tiers"; how to use `ra-app` in `host/lib/prompts/host-tools/ra-app.md`;
dev jobs a short version).

### Add a new app

1. **Repo for the agent** (if it should develop it): `make repo-add REPO=owner/name`.
2. **Manifest**: `host/apps/<app>.json` in this repo (the schema is
   `validate_manifest()` in `host/bin/ra-app`, explained in [ARCHITECTURE](../architecture/ra-app.md#apps-with-secrets-ra-app)):
   repo, python + requirements, every secret (one file each) and how it reaches the app (`env` value,
   `secret_file` path, or a file in the checkout), data dirs, input files, verbs. `make validate` checks it.
3. **Deploy** it (`/deploy <sha>`): `agentctl install` creates the `ra-app-<app>` user and its directories.
4. **Read-only key + first commit**: `make app-add APP=<app>` (your `gh` registers the key, then the host proposes
   the newest commit). **Approve** it in Telegram; that builds the venv.
5. **Secrets**: `make app-secret APP=<app> NAME=<secret> FILE=<path>` for each one (encrypted end to end over SSM;
   stored 0600 for the app user). `make app-status APP=<app>` (or `sudo ra-app <app> status`) lists which exist.
6. **Try a read verb**: ask the agent, or `make shell` then `sudo ra-app <app> <verb>`.

Later code changes: push (you or the agent), then `sudo ra-app <app> update` (the agent may run it) and Approve.
Rotate a secret: `make app-secret` again. Revoke: delete the deploy key on GitHub, or
`sudo rm /srv/agent/secrets/apps/<app>/<name>` in an SSM shell.
After an instance rebuild (new root volume, same data volume) the next deploy's `ra-app --install` gives the app's
data and secret files back to the recreated `ra-app-<app>` user (its uid may differ), and the next
`sudo ra-app <app> update` rebuilds the pinned commit's venv if the system python changed (no new approval:
same commit).
Such a rebuild installs `requirements.txt` again from PyPI. Pin every requirement exactly (`pkg==1.2.3`, ideally
with `--hash`), or the rebuild can bring in newer package versions you never approved, which then run with the
app's secrets. Venv builds and runs of the same app never overlap (a build takes the run lock), so a package's
install code never sees a run's secret files.
That takeover only touches files whose old uid now belongs to no user. If the rebuild gave the old uid to another
user (another app's recreated user, a new system user), `--install` refuses with "... is owned by <user>, not the
app user". Recover from an SSM shell: `sudo chown -R -h ra-app-<app>: /srv/agent/apps/<app>/data
/srv/agent/secrets/apps/<app>`, then deploy again.

### Bookkeeping example

This example uses an app named `example-bookkeeping` and a repository named `OWNER/bookkeeping-repo`.
Substitute the app and repository from your manifest.

- env `PLAID_CLIENT_ID`, `PLAID_SECRET`, `PLAID_ENV` (the code `setdefault`s these after reading `.env`, so env
  vars work; an empty `.env` is created in the checkout), `GOOGLE_SERVICE_ACCOUNT_FILE` (path of the injected
  `google-service-account.json`), `EXAMPLE_APP_USER_PATH=/srv/agent/apps/example-bookkeeping/data`
  (with `INPUT_bankStatements/`, `OUTPUT/`, `AUDIT/`, `LOGS/`), `TZ` from the owner zone with `"owner_timezone": true` in the manifest
- files `.plaid/items.json` and `.plaid/accounts.json` in the checkout, from the secrets `plaid-items.json` and
  `plaid-accounts.json`, written back after each run if the app changed them (e.g. Plaid cursors)
  (`plaid-accounts.json` holds card labels, names and masks, no credentials: `redact: false`, so card names
  stay readable in the output; `plaid-items.json`, with the access tokens, stays redacted)
- egress: `production.plaid.com` (the Plaid client calls `https://$PLAID_ENV.plaid.com` with `urllib.request`;
  switching `PLAID_ENV` to `sandbox` needs `sandbox.plaid.com` added), `oauth2.googleapis.com` (service-account
  token), `sheets.googleapis.com` (Sheets API), `www.googleapis.com` (Drive files list: gspread's `open(name)`)
- watch: `plaid_integration/`, `gsheets/`, `requirements.txt`, `requirements.in`
- read verbs: `sync [--month YYYY-MM]`, `accounts`, `dry-run`, `review-pending`, `review-plan` (reads
  `AUDIT/review_plan.json`: the agent supplies it with `sudo ra-app example-bookkeeping put-file review_plan.json --file plan.json`),
  `search` (`gsheets.search`, reads the sheet only: `--merchant`, `--category`, `--subcategory`, `--card` (each
  starts with a letter or digit, up to 40 chars), `--min`/`--max` (amount, up to 2 decimals), `--since`/`--until`
  (YYYY-MM-DD), `--group merchant`, `--limit 1-999` (the script caps it at 500))
- approve verbs: `apply` (dry run `run_monthly.py`, then `run_monthly.py --apply --confirm CODE`) and
  `review-apply` (dry run `gsheets.review plan`, then `gsheets.review apply --confirm CODE`). CODE is taken from
  the dry run's output with the regex in the manifest (`--confirm CODE` or `Confirmation code: CODE`); adjust it
  if the app prints its code differently. Card summaries (`"summary"`): `apply` leads with the upload's
  `2026 logs: N rows to append (...)` line(s) and the `Approval code:` line; `review-apply` with the
  `... rows to change:`, `AMOUNT CHECK ...` and approval code lines.

Setup, in order (laptop):

1. Merge and deploy this version (`make deploy`: it also updates the Lambda).
2. `make email-approval-key` if you never ran it (approvals use that key).
3. `make repo-add REPO=OWNER/bookkeeping-repo` (the agent's dev clone).
4. `make app-add APP=example-bookkeeping`, then tap **Approve** in Telegram.
5. Secrets (from your laptop copy of the repo):
   `make app-secret APP=example-bookkeeping NAME=PLAID_CLIENT_ID FILE=<file with the value>`, same for
   `PLAID_SECRET` and `PLAID_ENV`; `NAME=plaid-items.json FILE=.plaid/items.json`,
   `NAME=plaid-accounts.json FILE=.plaid/accounts.json`,
   `NAME=google-service-account.json FILE=<service-account key>.json`.
6. Bank statements for `INPUT_bankStatements/`, if the monthly run needs them: copy them in from an SSM shell as
   the app user (`sudo -u ra-app-example-bookkeeping cp ... /srv/agent/apps/example-bookkeeping/data/INPUT_bankStatements/`).
7. `make app-status APP=example-bookkeeping`, then ask the agent for `accounts` or `sync`.

**Linking a bank (Plaid Link) stays a laptop task**: `python -m plaid_integration.link` opens an interactive
Hosted Link URL. Run it in your laptop checkout, then upload the updated `.plaid/items.json` (and
`accounts.json`) with `make app-secret` as in step 5. Note that a writeback on the host may have changed them
since: upload right after linking and run `sync` from the host afterwards.
