Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Email (Gmail, send-only)

The agent and scheduled tasks email the owner (and a few allowlisted people) from a dedicated Gmail account
through the Gmail API. No AWS resources, no SMTP or app password.

```mermaid
flowchart LR
  agent["agent (user agent)"] -->|"sudo ra-email --subject … [--attach F]<br/>body: --body / --body-file / stdin"| ra["/usr/local/bin/ra-email<br/>(root)"]
  ra -->|"fork, drop to SUDO_UID,<br/>open F, stream over a pipe"| rd["reader child<br/>(user agent)"]
  ra -->|read| sec["/srv/agent/secrets (root 0700)<br/>gmail.json · email-allowlist<br/>email-sent.json · email-sent-ids.json · email.log"]
  ra -->|"refresh token → access token"| tok["oauth2.googleapis.com/token"]
  ra -->|"POST upload/…/messages/send?uploadType=media<br/>(message/rfc822)"| gm["gmail.googleapis.com"]
  owner["owner (make shell)"] -->|"sudo ra-email --setup / --add-recipient"| sec
```

- **Send-only token.** `--setup` requests exactly `https://www.googleapis.com/auth/gmail.send` (Desktop-app
  OAuth client, PKCE, `access_type=offline`, loopback redirect the owner copies from the address bar) and refuses
  to store a token with any other scope. The token can send mail and nothing else: no reading, settings or
  password. The OAuth app must be "In production", or Google expires refresh tokens after 7 days.
- **Root-owned secrets.** Client ID/secret + refresh token (`gmail.json`), the allowlist, the rate-limit state
  and the log live in `/srv/agent/secrets` on the data volume (`agentctl install` creates it root 0700). Nothing
  is in the repo, Terraform state or SSM. `ra-email` refuses to use the directory or a file that isn't
  root-owned or is group/other-writable, or is a symlink.
- **Enforced in the sudo'd script.** `agentctl install` copies `host/bin/ra-email` to `/usr/local/bin`
  (root:root 755) and adds it to the agent's sudoers line next to `ra-sleep`. It runs as `python3 -I`, stdlib only
  (plus the root tools' [shared code](root-tools.md#root-tools-shared-code-ra_common), never anything from the bundle).
  Every To and Cc recipient (`--to`, `--cc`) must be on the allowlist (case-insensitive, exact; default To: the
  first entry, the owner), max 10 per email (To and Cc together), no Bcc; mail with any recipient other than
  the owner also goes to the owner in Cc (added by ra-email, once); subject ≤ 200 chars and body ≤ 200 KB; newlines or control characters in the
  subject, addresses or attachment names, non-UTF-8 bytes and `=?` encoded words in the subject are refused (header
  injection). At most 20 sends per rolling 24 h (counted before the API call, under a lock).
- **Attachments never opened as root.** The body comes from `--body`, stdin or `--body-file PATH`, which is read
  like an attachment (as the sudo caller, ≤ 200 KB) and then checked like any body. For `--attach PATH` (≤ 10 files,
  ≤ 25 MB raw in total, no executable/script extensions such as `.exe .bat .js .msi .ps1 .jar .apk .lnk`), root
  forks a child that sets the sudo caller's groups, gid and uid (`SUDO_UID`/`SUDO_GID`, set by sudo; real, effective
  and saved ids), then opens the path (symlinks resolved as that user, `O_NONBLOCK` so a FIFO can't hang), checks
  with `fstat` that it's a regular file and streams it back over a pipe. The parent only counts bytes (stops at the
  cap) and builds the MIME message. Names with control, bidi-override or `=?` (encoded-word) characters are
  refused, and the built message is re-parsed to check every file name came out exactly as checked and logged
  (before the rate-limit slot). So the agent can attach exactly what user `agent` can already read, and
  `/srv/agent/secrets` (root 0700) stays out of reach. `SUDO_UID=0` is refused; with no `SUDO_UID` at all (root
  without sudo, i.e. the owner) files are read as root. The message (multipart/mixed, RFC 2231 file names) goes
  out through Gmail's media upload endpoint as raw `message/rfc822` bytes, which avoids JSON base64 overhead and
  allows up to 35 MB after encoding.
  `--setup`, `--add/--remove-recipient`, `--set-from`, `--forget-from` and `--set-bot-address` are refused when
  `SUDO_USER` is `agent` (sudo sets it; the agent's rule has no SETENV), so only the owner's SSM shell changes
  who may be emailed and from which address.
- **Audit.** Before the API call, an `attempt` line (time, recipients, subject, each attachment's name, size and
  SHA-256) is written and fsynced to `email.log`
  and syslog (`journalctl -t ra-email`); if the file write fails, nothing is sent. Then `sent` (Gmail message ID)
  or `failed` (error) follows, so a killed process or lost response still leaves the attempt on record.
- **Revoke.** myaccount.google.com/permissions on the bot account, or delete `gmail.json`.

A prompt-injected agent can at worst send up to 20 emails a day to people already on the allowlist (plus
recipients you temporarily allowed, below), from the bot account, with files it could already read (up to
25 MB each email). Anyone else needs your tap on that exact draft.

### Email to a registered correspondent

Every draft with a registered peer in To or Cc requires the owner's **Send** tap.
`ra-email` checks the registry when proposing and again when applying a signed approval.
A peer cannot be added to the permanent allowlist. A previous temporary entry never
authorizes sending to a current peer. A draft proposed before registration needs a new
preview. New peer drafts offer **Send** and **Discard** and set Reply-To to the bot's Gmail.

Each peer has its own rolling 24-hour send budget. Peer-only mail with the automatic owner
copy leaves the usual send and external buckets available. If an email also goes to an
ordinary recipient, it uses the applicable ordinary bucket as well. An over-budget peer
draft stays pending and its Send button can be tapped again. Successful peer sends update
the shared issue-thread loop ledger.

The registry's owner entry supplies the default recipient and the owner copy. The first
allowlist entry supplies those values on existing hosts without an explicit owner.
