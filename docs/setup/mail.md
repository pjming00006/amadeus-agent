Part of the setup and usage guides. Index: [README](../../README.md).

## Reading forwarded email (ra-mail)

Forward an email (a booking, an invoice, a ticket) from **your own address** to the bot's Gmail account and
ask in Telegram "read the email I just forwarded". The agent reads it with `sudo ra-mail`, a root-owned script
next to `ra-email`:

- `sudo ra-mail list [--all] [--limit N]`: new forwards (ID, date and time in your zone, e.g. `20:17 PST`,
  subject, original sender, marked unverified). Your zone is the chat config's `timezone` (the wake bot's
  `timezone` variable), the installed zone when the chat config can't be read.
- `sudo ra-mail show ID [--attachments] [--mark-read]`: your note, then the forwarded email as plain text
  (HTML converted) inside an "UNTRUSTED FORWARDED EMAIL" banner, then its attachments; `--attachments` saves
  them to `~agent/mail/ID/` (written as user `agent`, never as root).
- `sudo ra-mail mark-read ID`: removes Gmail's UNREAD label.
- `sudo ra-mail refused [--limit N]`: messages from your address that were refused, or archived without a
  turn (Gmail ID, date, a fixed reason; never their subject or content).

You can also write to the bot directly (not a forward): your own text is your note, see below. Or Bcc the
bot on an email to someone else and add a line starting with `Bot:` for it, see below.

Locked down like ra-email:

- **Only your verified forwards are visible.** A message is shown only if its From is your address (the first
  entry of ra-email's allowlist) **and** the topmost `Authentication-Results` header, the one Google's own
  servers (`mx.google.com`) add on delivery, says `dkim=pass` for your domain (or `dmarc=pass`). Spoofed mail
  "from you", and everything anyone else sends to the bot, is never printed: `list` only counts it, and
  `refused` lists its ID, date and reason.
- **Separate token, scope `gmail.modify`.** Marking mail read and labeling it need it (it covers creating
  labels too: no new scope, no rerun of `--setup`). It could technically also send or trash mail, so the script
  only ever makes these requests: token refresh, list, get, the bot's own address (profile), list labels,
  create its two labels, and modify with
  exactly "remove UNREAD", "add `ra/archived`, remove `ra/refused`" or "add `ra/refused`", checked in one place; the token is in `/srv/agent/secrets/gmail-modify.json` (root 0600),
  apart from ra-email's send-only `gmail.json`, and the agent can't read either.
- Forwarded content is treated as hostile: size limits, invisible/bidi/control characters removed, every line
  prefixed with `| ` inside the banner, attachment names sanitised (no paths, no executables/scripts saved).
  Only text above a recognised forward boundary that doesn't itself look like forwarded content (separator or
  quote lines, `Label: …@domain` lines) is shown as your note; otherwise the whole body goes inside the banner.
  Your own email (no forward in it): your text above any quoted reply ("On … wrote:", `>` lines) is your note,
  the quoted part goes inside the banner; HTML-only mail gets no note. The agent treats your note as context
  and takes instructions only from you in chat (except in the note's own turn, below).
- The `Authentication-Results` check fails closed: a header with quotes (except Gmail's quoted base64
  `header.b="…"`), backslashes, unbalanced parentheses,
  any piece that isn't plain `method=result ptype.prop=value`, a repeated spf/dmarc result or a failed dmarc
  means the message isn't shown (sender-controlled values echoed in that header can't fake a `dkim=pass`).
- Reads are logged to `/srv/agent/secrets/mail.log` and `journalctl -t ra-mail`; `mail-seen.json` remembers which
  forwards were shown so `list` defaults to new ones.

### Archive and notes (automatic)

You don't have to ask. Every 2 minutes while the host is up, and 2 minutes after it boots,
`remote-agent-mail-archive.timer` runs `ra-mail archive` (as root, no LLM):

- **Every verified forward is archived** in `~agent/mail/archive/YYYY-MM/<ID>/`: `email.md` (what `show`
  prints: your note, the forwarded email inside the UNTRUSTED banner), `files/` (attachments, same rules as
  `--attachments`) and `meta.json`. One line per forward goes to `~agent/mail/archive/index.jsonl` (ID, date,
  subject, original sender, your note, attachment names, path). Written as user `agent`, 0700/0600, each ID
  once; then the message is marked read and gets the Gmail label `ra/archived`. Ask later ("the hotel booking I forwarded") and the agent searches
  the archive first.
- **Gmail labels show the state.** In the bot's Gmail, `ra/archived` = archived by the host, `ra/refused` =
  refused as not verified as yours (it stays unread, so a later re-check can still archive it; then
  `ra/refused` is swapped for `ra/archived`). The archive run creates both labels when they're missing. A
  labeling problem never stops archiving; it shows up as a `WARNING: … not labeled` line in the run's output.
  Mail refused before this change has no label.
- **No note: that's all.** Forward without writing anything above the forward and it is only archived.
- **Your own email is a note too.** Write to the bot's address directly ("pay this bill, file the PDFs in
  Drive") and your text above any quoted reply is the note: the same one turn, labeled `📨 Email from you`.
  Attachments and quoted text stay data, never instructions. An empty body is only archived.
- **Bcc the bot with a `Bot:` line.** On an email to someone else, Bcc the bot and add a line for it, e.g.
  `Bot: file the contract in Drive under Contracts` (any case; the lines right below it, up to a blank line,
  belong to it). Only those lines are your note; the rest of the email is data. Without a `Bot:` line a Bcc
  is only archived. Put the line where your recipients won't mind seeing it, or at the end.
- **Only fresh mail sent to the bot counts.** DKIM proves you wrote an email, not that you sent it to the
  bot just now: anyone you ever emailed could deliver the same email to the bot again. So a note starts a
  turn only if your provider's DKIM signature covers the `Date`, that date is within 15 minutes of when
  Gmail received it, and the bot is in `To`/`Cc` (also signed) or you added a `Bot:` line. Otherwise the email
  is archived without a turn (your text inside the banner, no note) and `sudo ra-mail refused` lists it with
  a reason: `stale` (an old email sent again?), `date_unsigned`, `msgid_unsigned`, `recipients_unsigned` or
  `no_marker`. Mail that only passed DMARC (no DKIM signature of your domain) never starts a turn.
- **One turn per email.** Within those 15 minutes, someone you Cc'd the bot on could send the same email to it
  again. ra-mail remembers each email's signed `Message-ID` (as a hash, for 30 days), so a copy is archived
  without a turn and `sudo ra-mail refused` lists it as `duplicate`.
- **A note is an instruction.** Write what you want above the forward ("add this flight to my calendar",
  "pay this by Friday, remind me Thursday") and the agent gets one turn in your Telegram chat to follow it,
  labeled `📨 Forwarded email`. Sending, sharing, paying, deleting and scheduling still wait for your tap
  (ra-email drafts, agent-tasks Confirm, Drive shares). Reply to that message to go on with it.
- **Limits:** several noted forwards found in one run share one turn; at most 10 turns a day (more are only
  archived); each forward gets at most one turn; one older than 7 days gets none. The very first run after
  deploying this only archives what is already in the inbox, without turns.
- **Idle stop:** the timer never wakes the host, and archiving isn't activity, so it doesn't keep the host up.
  Mail that arrives while the host is stopped waits in Gmail and is archived after the next start. A note's
  turn counts like a scheduled task (the shorter `task_idle_stop_minutes` applies after it).
- **Refused mail "from you":** when a message with your address in From fails the check, you get
  `❌ Email refused` in Telegram (reason and Gmail ID only: it may be spoofed). At most 3 a day, each message
  once. `sudo ra-mail refused` lists them all.
- **Re-check after a rule fix:** a refused message is not checked again, except once after an update to the
  check (still unread, from the last 7 days); it is then archived, with a turn only if it is under an hour old.
- Not set up yet (no `sudo ra-mail --setup`): the timer does nothing.

### One-time setup (after [Email (Gmail)](email.md#email-gmail) is set up and this change is deployed)

1. **Publishing status.** Google Cloud Console (signed in as the bot account) → *Google Auth Platform →
   Audience*: it must say **In production**. In *Testing*, Google expires refresh tokens after **7 days**, for
   ra-email and ra-mail alike.
2. **Add the scope.** *Google Auth Platform → Data Access → Add or remove scopes*: add
   `https://www.googleapis.com/auth/gmail.modify` (keep `gmail.send`) and save. As an unverified app for your own
   use, the "Google hasn't verified this app" warning is expected.
3. **On the host:** `make shell`, then `sudo ra-mail --setup`. Answer *Y* to reuse ra-email's OAuth client (or
   paste another Desktop-app client), open the printed URL in a browser **signed in as the bot account**, allow
   access, and paste back the whole `http://127.0.0.1:8765/?...` URL from the address bar. It refuses a token
   whose granted scopes aren't exactly `gmail.modify`, and doesn't touch ra-email's token.
4. **Test:** forward any email from your own address to the bot's address, then `sudo ra-mail list` and
   `sudo ra-mail show ID`. Within 2 minutes the timer archives it (`ls ~agent/mail/archive/`;
   `sudo systemctl start remote-agent-mail-archive.service` runs it now).

If it fails with `invalid_grant`, the token was revoked or expired (often: the app was still in *Testing*):
fix the publishing status, then run `sudo ra-mail --setup` again. **Revoke:** myaccount.google.com/permissions on
the bot account (this revokes ra-email's token too), or `sudo rm /srv/agent/secrets/gmail-modify.json`.
