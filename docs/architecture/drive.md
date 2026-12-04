Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Google Drive (ra-drive)

The agent uses the bot account's Drive with `sudo ra-drive` (root-owned copy in `/usr/local/bin`, sudo rule
next to ra-email and ra-mail). Reads and housekeeping run at once; every share is a request you approve in
Telegram, through the same Lambda signing as an email draft.

```mermaid
flowchart LR
  agent["agent (user agent)"] -->|"sudo ra-drive ls / find / info / get / put /<br/>mkdir / mv / copy / trash"| rd["/usr/local/bin/ra-drive<br/>(root)"]
  rd -->|"check_request(): only these calls"| drive["Drive API v3<br/>(drive token, root 0600)"]
  rd -->|"fork, drop to the caller"| child["child as agent:<br/>put: file_policy.py check + read<br/>get: write into -o DIR (0600, no overwrite)"]
  agent -->|"sudo ra-drive share / link"| rd
  rd -->|"drive-pending/ID.json + {drive_proposal}"| lam["wake-bot Lambda"]
  lam -->|"Share / Discard"| tg["Telegram (you)"]
  tg -->|tap| lam
  lam -->|"{drive_approval}: HMAC(approval key, ra-drive-share/v1, …)"| q["SQS → chat bridge"]
  q -->|"sudo -n ra-drive --approval"| rd
  rd -->|"permissions.create (exactly the request)"| drive
  rd --> log["drive.log (append-only) + journald"]
```

- **Token.** `drive.json` in `/srv/agent/secrets` (root 0600): ra-email's OAuth client, its own refresh token,
  scope exactly `https://www.googleapis.com/auth/drive` (full Drive, so files shared with the bot and Drive links
  in forwarded mail are reachable; `drive.file` would only see files the app created). `--setup` refuses other
  scopes and only the owner's SSM shell may run it. The Drive API must be enabled and the OAuth app "In production".
- **One gate.** Every HTTP request goes through `api()` → `check_request()`, which allows only: the token
  endpoint; `about`; `files.list/get` (+ `alt=media`) and `export`; creating a folder; `files.update` with only
  `name`, parents and `trashed: true`; `files.copy`; resumable uploads (new file, new version of a file) and
  their session PUT; and `permissions.create` **only** with the exact body of the request being approved, while
  `--approval` runs. No `DELETE`, no `emptyTrash`, no untrash, no permission updates or deletes, no Docs/Sheets API.
  Redirects aren't followed (urllib would resend the bearer token).
- **Caller's files.** `put` and `get` fork a child before the token is loaded; it drops to `SUDO_UID`/`SUDO_GID`
  (+ groups) for good. For `put` the child imports `lib/file_policy.py` from the bundle (tg-send's refusal list:
  executables/scripts by extension and header, secrets by name and location such as `~/.ssh`, `~/.aws`, agent
  logins, `/srv/agent/secrets`) **after** dropping, so bundle code never runs as root in ra-drive, and streams
  the bytes back (≤ 100 MB). For `get` the child creates a temp file in `-o DIR` (default: cwd) with
  `O_EXCL|O_NOFOLLOW`, writes the framed stream (≤ 1 GB) and hard-links it to a free name (`name (2).ext`), so
  nothing is overwritten and a half download is removed. Windows executables aren't saved. Names from Drive are
  untrusted: hidden/bidi/control characters become `U+FFFD` in output and are stripped from saved names.
- **Shares.** `share ID --to ADDR --role reader|commenter|writer [--no-notify]` and `link ID` (anyone with the
  link, reader, not discoverable) freeze `{file id, name, type, size, owner, recipient, role, notify}` in
  `drive-pending/<id>.json` (12 hex id, 128-bit hash of the canonical JSON) and invoke the Lambda with
  `{"drive_proposal": {id, hash, text}}`; the Lambda posts it with **Share / Discard** (`drive:<s|d>:<id>:<hash>`).
  The request also records the file's content: name, size, md5 and head revision (blobs; Google-native files and
  folders have only the name), covered by the hash. There is no allowlist: every share, including to the owner,
  waits. A tap is checked like an email tap (webhook secret re-read from SSM, your user ID, no hidden formatting,
  the tapped button's label is that action's own), signed with the email approval key over
  `ra-drive-share/v1\nid\nh\na\nexp\np\nu` (a different first line than `ra-email-approval/v1`, so neither
  signature passes for the other) and queued as `{"drive_approval": …}`; the bridge (`email_relay.py`) runs
  `sudo -n ra-drive --approval`. Root checks shape, signature, expiry (≤ 1 h), that the request is pending,
  unchanged and unexpired (24 h), and that the text you saw is its own preview; renames it to `<id>.used.json`
  (single use), re-reads the file and refuses if its name, size, md5 or head revision changed ("file changed
  since the request: propose it again"), creates the permission and reports through `{"drive_notice"}`. At most
  10 requests wait, 30 a day.
- **Nothing written where others see it.** `put --to`, `put --replace`, `mv` (move or rename), `copy --to` and
  `mkdir` refuse a target file or folder that is shared, not owned by the bot or on a shared drive. So the agent
  can't swap the content of a file after you approved its share, add files to a folder you shared, or write into
  folders others shared with the bot; you do those in Drive.
- **Audit.** `drive.log` (opened `O_APPEND`, fsynced): a `request` line (command, arguments, caller) before any
  work (no line, nothing done), then `ok` (file IDs, names, sizes, SHA-256 of uploads/downloads, folder, request
  id) / `refused` / `failed`, plus `proposed`, `approved`, `shared`, `discarded` (by tap or `--discard`),
  `approval-refused`, `expired` (with the request's file, recipient and role). `sudo ra-drive --history [N]` /
  `--status ID` print each share request's outcome from it (read-only, as ra-email's).

Threat model: as for email, the agent can propose any number of requests, read the queue, invoke the Lambda and
use the bot token, but can't make the signature, so it can't share anything you didn't see and tap. With the
token out of reach and the gate above, its worst case is to download what the account can see, upload clutter
or move files to the trash (restorable for 30 days, logged). It could upload a secret under an innocent name
(the refusal list is a guardrail against mistakes and injected instructions, not a sandbox), but only into the
bot's own unshared files and folders, which no one else sees without an approved share (and an approved share
covers the file as you saw it; a gap remains only in the moment between `--approval`'s re-read and the share).
