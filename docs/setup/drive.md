Part of the setup and usage guides. Index: [README](../../README.md).

## Google Drive (ra-drive)

The agent can use the **bot account's Google Drive** (the same Google account as [Email](email.md#email-gmail)) through
`sudo ra-drive`, a root-owned script next to `ra-email` and `ra-mail`: find and download files (including ones
shared with the bot, or a Drive link in an email you forwarded), upload reports, keep folders tidy. Sharing
anything always waits for your tap in Telegram.

```
sudo ra-drive ls [PATH|ID] [--shared]          sudo ra-drive find QUERY [--shared]       sudo ra-drive info PATH|ID
sudo ra-drive get PATH|ID [--export docx|pdf|md|csv|xlsx|...] [-o DIR]
sudo ra-drive put FILE [--to FOLDER] [--name NAME] [--convert]     sudo ra-drive put FILE --replace ID
sudo ra-drive mkdir PATH     sudo ra-drive mv PATH|ID DEST     sudo ra-drive copy PATH|ID [--to FOLDER]
sudo ra-drive trash PATH|ID
sudo ra-drive share PATH|ID --to ADDR [--role reader|commenter|writer] [--no-notify]     sudo ra-drive link PATH|ID
sudo ra-drive --list-pending | --discard ID      sudo ra-drive about      sudo ra-drive --setup (you, SSM shell)
sudo ra-drive --history [N] | --status ID       what became of share requests (shared, discarded, expired...)
```

PATH is from the root of My Drive (`Reports/2026/q3.pdf`); ID is a file ID, a full Drive/Docs URL
(`drive.google.com/file/d/…`, `docs.google.com/document/d/…`, `…?id=…`) or `id:ID`. Google Docs, Sheets, Slides
and Drawings are exported on `get` (default docx / xlsx / pptx / pdf; `--export` picks another format). `put
--replace ID` uploads a new version of an uploaded file (same ID and link, Drive keeps the version history);
`put --convert` turns .md/.docx/.csv/.xlsx/.pptx … into a Google Doc/Sheet/Slides.

Locked down like ra-email and ra-mail:

- **Every share needs your tap.** `share` (to anyone, including you and people on the email allowlist) and
  `link` (anyone with the link may view) only store a request and show it to you in Telegram: file name, ID,
  type, owner, who gets access and with which role, whether Google emails them, and a warning for folders. **Share**
  creates exactly that permission, once; **Discard** drops it. The command prints `NOT shared yet`. Requests
  expire after 24 hours; at most 10 wait at once, 30 a day. Your tap is signed by the wake-bot Lambda with the
  email approval key (its own signing domain, so an email approval can't be replayed as a share) and checked
  by root-run ra-drive (signature, expiry, single use, the text you saw is this request's preview), exactly
  like an [email draft](email.md#email-to-anyone-else-you-approve-in-telegram).
- **Nothing is ever deleted.** `trash` moves to Drive's trash (restorable for 30 days); there's no permanent
  delete, no emptying the trash, no editing of Docs/Sheets content (no Docs/Sheets API) and no permission
  changes except approved shares. Every request goes through one check (`check_request`) that refuses anything else.
- **Separate token, full `drive` scope**, so files shared with the bot and Drive links in forwarded email are
  reachable. It lives in `/srv/agent/secrets/drive.json` (root 0600), apart from ra-email's and ra-mail's
  tokens; the agent can't read it.
- **Your files are read and written as the agent user, never as root.** `put` reads the file in a child that has
  dropped to the user who ran sudo, and refuses executables, scripts and secrets with the same rules as
  `tg-send` (`.env`, keys, credentials, `~/.ssh`, `~/.aws`, agent logins, `/srv/agent/secrets`, files starting
  with `#!` …; one shared list, `host/lib/file_policy.py`). `get` writes into `-o DIR` (default: the current
  directory) the same way, mode 0600, never over an existing file (`name (2).ext` instead); Windows executables
  aren't saved. At most 100 MB per upload, 1 GB per download.
- **Audit log:** every command is appended to `/srv/agent/secrets/drive.log` (and `journalctl -t ra-drive`)
  before anything happens (no log line, nothing done), then its outcome: file IDs, names, sizes, SHA-256 of
  uploads and downloads, share requests, approvals and discards.
- The agent treats file names and contents as untrusted data and acts on Drive only when you ask.

### One-time setup (after [Email (Gmail)](email.md#email-gmail) is set up and this change is deployed)

1. **Enable the Drive API.** Google Cloud Console (signed in as the bot account, same project) → *APIs &
   Services → Library → Google Drive API → Enable*.
2. **Publishing status: In production.** *Google Auth Platform → Audience*. In *Testing*, Google expires refresh
   tokens after **7 days** (for ra-email, ra-mail and ra-drive alike).
3. **Add the scope.** *Google Auth Platform → Data Access → Add or remove scopes*: add
   `https://www.googleapis.com/auth/drive` (keep the Gmail ones) and save.
4. **On the host:** `make shell`, then `sudo ra-drive --setup`. Answer *Y* to reuse ra-email's OAuth client, open
   the printed URL in a browser **signed in as the bot account**, allow access to Google Drive, and paste back
   the whole `http://127.0.0.1:8765/?...` URL. It refuses a token whose scopes aren't exactly `drive`, leaves
   the Gmail tokens alone and prints the account it reached.
5. **Shares** use the email approval key: if you never ran `make email-approval-key`, run it once (laptop).
6. **Test:** `sudo ra-drive about`, `sudo ra-drive ls`.

If it fails with `invalid_grant`: fix the publishing status, then `sudo ra-drive --setup` again. **Revoke:**
myaccount.google.com/permissions on the bot account (revokes the Gmail tokens too), or
`sudo rm /srv/agent/secrets/drive.json`. Shares you approved stay until you remove them in Drive
(*Share → remove access*); `sudo ra-drive info ID` shows who has access.
