Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Apps with secrets (ra-app)

Some of your own repos need real secrets (Plaid, a Google service account). The agent can edit and push those
repos (write deploy key, no branch protection on GitHub Free), so code it can change must never run with the
secrets until you approved that exact commit. `sudo ra-app` (root-owned copy in `/usr/local/bin`, sudo rule next
to ra-drive) runs them from a pinned, root-owned copy, as a per-app system user, with secrets the agent can't read.

```mermaid
flowchart LR
  agent["agent (user agent)"] -->|"git push (deploy key)"| gh["GitHub repo"]
  agent -->|"sudo ra-app APP update"| ra["/usr/local/bin/ra-app<br/>(root)"]
  ra -->|"fetch with the app's own<br/>read-only key"| bare["/srv/agent/apps/APP/repo.git<br/>(root)"]
  ra -->|"{app_proposal}: commits, diffstat, compare link"| lam["wake-bot Lambda"]
  lam -->|"Approve / Discard"| tg["Telegram (you)"]
  tg -->|tap| lam
  lam -->|"{app_approval}: HMAC(approval key, ra-app-approval/v1, …)"| q["SQS → chat bridge"]
  q -->|"sudo -n ra-app --approval"| ra
  ra -->|"pin SHA, build venv<br/>(pip as the app user)"| state["state.json (root)"]
  agent -->|"sudo ra-app APP VERB"| ra
  ra -->|"git archive SHA + secrets,<br/>systemd-run sandbox"| app["app as ra-app-APP<br/>(own data dir only)"]
  app -->|"output, secrets [redacted]"| agent
```

- **Manifest.** The root-owned bundle under `/opt/remote-agent` contains `apps/<app>.json`
  and optional `modules/<module>/apps/<app>.json` files. The runner checks each directory
  and manifest for ownership and write permissions. Duplicate app names are refused. `validate_manifest()` is the schema: `repo`, `branch`,
  `python` (`3` or `3.N`), `requirements`, `secrets` (one file each: `json`, `max_bytes`, `redact`), `env`
  (each variable is exactly one of `secret` (the value), `secret_file` (the path of the injected file), `data`
  (a path in the data dir) or `value`), `files` (secrets placed in the checkout, e.g. `.plaid/items.json`,
  optionally `writeback`), `touch` (empty files such as `.env`), `data_dirs`, `inputs` (files the agent may
  supply with `put-file`, JSON-checked) and `verbs`. A `read` or `write` verb runs at once.
  An `approve` verb runs a dry run now and applies after your tap.
  Each argv starts with `{python}` (the app's venv). `{code}` appears only in an approve
  verb's apply argv, and options are only the declared ones, each value matched by its regex. Variable names
  like `PATH`, `LD_*`, `PYTHON*`, `HTTP(S)_PROXY`, `NO_PROXY` are refused. Unknown keys, unused secrets, `..` or
  `.git` paths fail validation. Optional: `egress` (the only hosts a run may reach, see **Network** below) and
  `watch` (paths whose changes are flagged on an update proposal).
- **Optional apps.** `requires` maps `repo` and optionally `host` or `origin` to deployment settings.
  Each must match the corresponding placeholder. Unset keys skip installation and listing.
  An HTTPS origin supplies one environment value and its hostname is the sole egress destination
  (CONNECT on port 443). Both the pin and secret paths depend on the repository and origin.
  A configured repository binds the pin to that repository. With a host, `fixed` binds each
  command to one redacted token and one HTTPS destination. The pin covers the resolved
  manifest, including token assignments. Private readers accept selectors only over stdin
  or from a caller-readable file. Their token must differ from every other token.
- **Code pinning.** The app never runs from `~/workspace`. `ra-app APP update` fetches `origin/<branch>` into a
  root-owned bare repo with the app's **own read-only deploy key** (`/srv/agent/secrets/ra-app/<app>/deploy_key`,
  `make app-add`; not the agent's write key, which lives in `~/.ssh` where the agent could swap it), with git
  hooks off and GitHub's host key pinned. It proposes the new commit on a phone-sized card:
  - **Merged PRs** (`PR #7 Title`, newest first), read root-side from the first-parent commits in `old..new`:
    GitHub merge commits (`Merge pull request #N from …`, title = first body line) and squash/rebase subjects
    (`Title (#N)`); a count of first-parent commits that aren't PRs. Without PRs: the newest 3 commit subjects.
    Commit text is untrusted (anyone who pushes or opens a PR writes it): cleaned like all card text.
  - **The agent's summary** (`update --summary TEXT`, up to 3 lines, 200 characters each, 400 in all, hidden
    characters and newlines refused), under a heading saying the agent wrote it and the system didn't check it.
    It's part of the request, so the request hash and the signed tap cover it. Traces get only
    `summary` (bool), `summary_lines` and `summary_chars`; `ra-app.log` gets `[summary]` in place of the text.
  - **Facts the system checked:** `⚠️` warnings (force-push or a vanished pinned commit, a changed requirements
    file, install/import-time files such as `setup.py` or `.pth`, and manifest `watch` paths the diff touches:
    `dir/` = anything under it, else the exact file; the matching `watch` entries, not file names), then
    `22 files · +410 −880` (`git diff --shortstat`). Changed paths come from `git diff --name-only --no-renames -z`,
    so both sides of a rename count and odd names aren't quoted.
  - `Expires: Fri 20:23` in the owner's zone (`ra_common.owner_tz`; the zone is stored in the request, so the
    `--approval` re-render doesn't depend on an SSM lookup) and the compare link (`tree/<sha>` for a first pin).
  The request hash isn't printed: the Lambda's callback data carries it and the signed tap covers the sha256 of
  the text you saw. Requests proposed before this layout (`"v": 1`) keep the old card (`render_preview_v1`).
  Your tap pins it; a request made against another pinned commit is refused. Each run exports exactly
  the pinned commit (`git archive`) into a fresh run dir, extracted as the app user with tarfile's `data` filter.
- **Venv.** Built when you approve an update, keyed by python + the requirements file's content (reused when it
  doesn't change): `python -m venv` and `pip install -r` run as the app user in the same sandbox without the data
  dir, then the venv is chowned to root and made read-only (`chown -R -h`/`chmod -R`, which don't follow the
  symlinks the build may have left). Its "complete" marker is `venvs/<key>.ok`, root's, beside the venv dir and
  never inside what the app user owned. The key includes the real interpreter path (`python3` → `python3.12`), so
  after an OS upgrade `update` rebuilds the pinned commit's venv without a new approval (same commit). Without
  `--require-hashes` in the file, pip resolves versions at build time; the card warns whenever the file
  changes. An update card too long for one message drops the agent's summary lines first (last first), then the
  oldest PR lines (`… and N more PRs`); the newest PR line, warnings, the size line and the link always stay.
- **Isolation.** Each app has a system user `ra-app-<app>` (no login, no home; `ra-app --install`, run by
  `agentctl install`). A run is `systemd-run` with `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`,
  `PrivateTmp`, no capabilities, `IPAddressDeny` for the instance metadata endpoint (no instance role),
  `/srv/agent/home`, `/srv/agent/secrets`, `/etc/remote-agent` and the traces inaccessible, and only the run
  and data dirs writable. `/srv/agent/apps/<app>` is `root:ra-app-<app>` 0750 and the data dir is the app user's
  0700, so neither the agent nor other apps can read them. The uid is whatever `useradd` gives; after an instance
  rebuild `ra-app --install` re-owns the app's data and secret files that belong to no user any more
  (`chown --from=<old uid>`, symlinks not followed) and refuses ones another existing user owns.
- **Network (`egress`).** Without the key a run reaches any host but the metadata endpoint.
  Venv builds have the same access for PyPI. With
  `"egress": ["production.plaid.com", "*.example.org", ...]` (lowercase hostnames; `*.` = any subdomain, never
  wider; `[]` = no network), all reads, writes, dry runs and applies get `PrivateNetwork=yes`
  (their own namespace with only loopback, no route out, so no metadata
  endpoint, VPC or host services), `IPAddressDeny=any` with `IPAddressAllow=localhost`, and an empty read-only
  `/run` (`TemporaryFileSystem=/run:ro`): the network namespace doesn't cover path-named Unix sockets, and
  systemd-resolved's varlink socket or the system D-Bus there would be a way out as DNS lookups. Its one way out:
  `sandbox_net`'s CONNECT proxy (the same code as `ra-sandbox --net on` and the browser; `agentctl install`
  copies `host/lib/sandbox_net.py` and `sandbox_relay.py` into the checked `ra_common` package) with the list as
  `allow_hosts`: any other name or IP literal is refused (403) before a DNS lookup, and the listed ones still need
  public addresses on port 80/443. ra-app forks the proxy before the unit starts; the child drops to `nobody`, so
  the code parsing the app's requests is neither root nor the app user, and it runs outside the app's sandbox
  and cgroup. It listens on a Unix socket in `/srv/agent/apps/<app>/net/` (dir `root:ra-app-<app>` 0750,
  socket the app user's 0600: only that run can use it); the unit's command starts `sandbox_relay.py`, which
  serves it on `127.0.0.1:3128` inside the run's namespace (exit 125 if it can't), then execs the app with
  `HTTPS_PROXY`/`https_proxy`/`HTTP_PROXY`/`http_proxy` there and `NO_PROXY` empty. Python's `urllib.request` and
  `requests` (so `google-auth` and `gspread`) honour those. A loopback TCP port on the host was the simpler
  option, but allowing the host's localhost would have opened every local service (MCP servers) to the app and
  the port to every local user. The proxy stops with the run (`finally`, also on SIGTERM/SIGHUP); after a
  SIGKILL of ra-app, the child exits when its control pipe closes and the next run replaces the `net/` dir.
  Refused connections are listed at the end of the run's output (`[ra-app: network: refused HOST: not on the
  app's egress list]`, plus the allowed list) so the agent and you see why a run failed; the run's action event
  gets `egress_allowed`/`egress_refused` counts, the allowed and refused hostnames and reason codes (no paths,
  no data). `status` prints the app's network rule.
- **Builds vs runs.** pip (setup.py, build backends from PyPI) runs as the app user, the same user whose
  secret files sit in `run/` during a run, so a venv build takes the app's run lock as well (order repo → run):
  builds and runs never overlap, and a SIGKILLed run's leftover `run/` is removed before a build. systemd-run gets
  `--expand-environment=no` (otherwise `${VAR}` in argv is expanded from the unit's environment, secrets included,
  into a command line any user can read). The runner refuses `$` in manifest argv and public options.
  [Direct writes](../setup/ra-app.md#direct-writes) pass validated argv over stdin to a Python
  launcher in the sandbox. It calls `execv` so private values stay out of the unit command.
- **Stopping.** SIGTERM/SIGHUP (an agent tool timeout, a bridge restart during an apply) become an exception: the
  run's transient unit is stopped, its egress proxy stopped, its EnvironmentFile removed, writeback files kept, the run dir removed. After a
  SIGKILL, the next run (under the app's run lock) stops leftover `ra-app-<app>.run-*` units and removes stale
  `run-*.env` files; the next venv build (under the repo lock) does the same for `ra-app-<app>.build-*` and
  `build-*.env`. Each kind clears only its own, so a run never stops a build going on meanwhile, and `.` (never in
  an app name) keeps app `x`'s pattern off app `x-y`'s units. An active `ra-app-*` unit counts as busy for `agentctl idle-check`, so the idle stop never powers off
  mid-apply or mid-build. An approval the bridge started still dies with a bridge restart (the outcome says so);
  ask the agent to run the verb again.
- **Secrets.** `/srv/agent/secrets/apps/<app>/NAME` (0600, the app user's, inside root-0700 `/srv/agent/secrets`).
  Root reads them per run: env values go into a root-0600 EnvironmentFile that systemd reads before the sandbox
  starts (never argv or unit properties, which every user can list), files are written into the run dir by a
  child that has dropped to the app user (no symlink tricks with root's rights). `writeback` files are read back
  the same way after the run, checked (size, JSON) and stored; the run dir is then removed. Output to the caller
  (and into Telegram) has every injected value replaced by `[redacted]`: whole values, token-like JSON string
  leaves (one word of 8+ characters with a digit, or 20+ characters; labels like "Plaid Checking" or
  "depository" stay readable), token-like words of non-JSON values, lines of 16+ characters of multi-line values
  (e.g. a private key) and their JSON-escaped form. Both the old values and whatever the app wrote back (kept or
  refused) are redacted, so a rotated-out token doesn't leak either. `redact: false` for harmless values like
  `PLAID_ENV`. Best effort: an app that prints a transformed secret (base64, a substring) isn't caught.
- **Approve verbs.** `sudo ra-app APP apply` runs the dry-run argv, takes the approval code from its output with
  the verb's `code` regex (letters, digits, `_`, `-`, never starting with `-`), and freezes a request: app, verb,
  options, code, the pinned SHA, the sha256 of the inputs the verb reads, up to 3 output lines matching the verb's
  optional `summary` regex (shown first, under "Summary"), and the last 15 lines of the redacted output (with a
  note when earlier lines were left out or long ones cut). The trace gets only how many lines matched
  (`highlights`). Your tap runs the apply argv with
  exactly that code; it's refused if the pinned commit or an input changed since the dry run. Both checks happen
  under the app's run lock right before the run, and the request records the commit and input hashes the dry run
  itself used (read under the same lock); `put-file` and pinning wait for that lock, so what was checked is what
  runs. `put-file NAME --file PATH` reads the file in a child dropped to the sudo caller (as `ra-email
  --body-file`), never as root; stdin works too. The outcome (exit code + redacted tail) comes back as
  `{"app_notice"}`.
- **Approvals.** As Drive shares: `pending/<id>.json` (12 hex id, 128-bit hash of the canonical JSON), shown
  through the Lambda with **Approve / Discard** (`app:<a|d>:<id>:<hash>`), the tap signed with the email approval
  key over `ra-app-approval/v1\nid\nh\na\nexp\np\nu` (its own first line, so no email or share signature passes),
  `{"app_approval"}` queued, the bridge runs `sudo -n ra-app --approval` (up to an hour: venv build or the apply).
  Root checks shape, signature, expiry (≤ 1 h), that the request is pending and unchanged (update 24 h, approve
  verbs the manifest's `approval_ttl`, default 6 h) and that the text you saw is its own preview, then uses it up.
  At most 10 requests wait, 30 a day (all apps).
- **Secret upload.** `make app-secret APP=x NAME=y FILE=path`: the laptop agrees on a key with root by
  Diffie-Hellman (RFC 3526 group 14, as `make email-approval-key`; root keeps `transfer.key`), encrypts the file
  (HMAC-SHA256 keystream + tag over app, name, nonce and ciphertext; stdlib only) and sends only ciphertext through
  SSM Run Command in pieces, so no secret lands in SSM's command history. `--secret-commit` checks the tag, that
  the name is declared, size and JSON, and stores it. The owner-only commands (`--install`, `--key`,
  `--transfer-key`, `--secret-*`) refuse the agent (`SUDO_USER=agent`).
- **Audit.** `ra-app.log` (append-only, fsynced; never values: args, SHAs, request ids, secret names, exit codes),
  `<app>/runs.jsonl` (verb, phase, SHA, exit, duration), one action event per run in the traces. Requests get
  `proposed`, `approved`, `pinned` / `applied` (exit code), `discarded`, `expired`, `approval-refused` /
  `approval-failed`; `sudo ra-app --history [N]` / `--status ID` print each request's outcome from it (read-only).

Threat model: a prompt-injected agent can push any code to the app's repo, propose any number of updates and
dry runs, invoke any declared direct write, write the declared input files and read redacted output.
It can't make the signature, so nothing it
pushed runs with the secrets before you approved that commit (review the diff: an approved commit can do
anything with its own secrets and data), and no apply step runs without your tap on that request. It can't read
the secrets, the deploy key, the data dir or another app's anything, and can't change a manifest except through
a remote-agent PR you merge and deploy. With `egress`, even approved code (or a compromised dependency) can send
the secrets only to the listed hosts; without it, anywhere.
