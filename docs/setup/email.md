Part of the setup and usage guides. Index: [README](../../README.md).

## Email (Gmail)

The agent (and scheduled tasks, e.g. "every Monday 9:00 … and email me the result") can send email to you and a
few people you allowlist, from a **separate Gmail account** made just for this. It's free (no AWS resources)
and locked down:

- The token has only the `gmail.send` scope: it can send mail, not read it, change settings or the password.
  (Reading your forwards uses a separate token: [Reading forwarded email](mail.md#reading-forwarded-email-ra-mail).)
- The token and the allowlist live in `/srv/agent/secrets` (root only, 0700), which the agent can't read or edit.
  It sends through `sudo ra-email`, a root-owned script that sends to nobody off the allowlist without your
  tap in Telegram.
- At most 20 emails per 24 hours, 10 recipients each (To and Cc together), subject ≤ 200 characters, body
  ≤ 200 KB, no Bcc. `--cc ADDR` (repeatable) copies people; the allowlist applies to them like to `--to`.
- **You get a copy of everything sent to others:** any email with a recipient other than you goes to you in Cc
  as well (once: not when you're already in To or Cc).
  Up to 10 attachments, 25 MB in total (Gmail's limit); executables and scripts (`.exe`, `.bat`, `.js`, `.msi`,
  `.ps1`, `.jar`, `.apk`, …) are refused, archives are fine. Every attempt is logged to
  `/srv/agent/secrets/email.log` and the journal (`journalctl -t ra-email`) before it's sent (no log line, no
  email), with each attachment's name, size and SHA-256, then its outcome.
- Attachments are read with the **caller's** permissions, not root's: a child process drops to the user who ran
  sudo and streams the file back. So the agent can attach only files user `agent` can already read, never
  `/srv/agent/secrets` or other root-only files. From an SSM shell (`sudo ra-email`, also inside `sudo -s`)
  they're read as `ssm-user`; only a root process without sudo's `SUDO_UID` (e.g. after `sudo su -`) reads them
  as root.
- The agent is told to email only when you asked (in chat or in the task's prompt).
- Anyone **not** on the allowlist (a hotel, a shop) gets an email only after you tap **Send** under the draft
  in Telegram: see [Email to anyone else](#email-to-anyone-else-you-approve-in-telegram).

### One-time setup (laptop browser + `make shell`)

1. **Bot account.** Create a new Gmail account (a name like `<you>.agent`) and turn on
   2-Step Verification (myaccount.google.com → Security). Don't use your main account.
2. **Google Cloud project** (free; signed in as the bot account), at console.cloud.google.com:
   create a project, then *APIs & Services → Library → Gmail API → Enable*.
3. **OAuth consent screen** (*Google Auth Platform* / *OAuth consent screen*): user type **External**, any app
   name, the bot's address as support/contact email; add the bot account under *Audience → Test users*.
   No scopes need to be added there.
4. **Publish it:** *Audience → Publish app → In production*. Skip this and the token expires after 7 days.
   You don't need Google verification: for your own use, the "Google hasn't verified this app" warning is fine.
5. **OAuth client:** *Clients → Create client → Application type: Desktop app*. Keep the client ID and secret
   at hand (you'll paste them in the next step; they don't go anywhere else).
6. **On the host:** `make shell`, then `sudo ra-email --setup`. Paste the client ID and secret, open the printed
   URL in a browser **signed in as the bot account**, click *Advanced → Go to … (unsafe)* on the warning, allow
   "Send email on your behalf". The browser then shows a "can't connect to 127.0.0.1" page: that's expected.
   Copy the **whole URL from the address bar** and paste it back. Then enter your own address: it becomes the
   first allowlist entry and the default recipient.
7. **More recipients** (same shell): `sudo ra-email --add-recipient friend@example.com`,
   `sudo ra-email --remove-recipient …`, `sudo ra-email --list-recipients`. Or edit
   `/srv/agent/secrets/email-allowlist` (one address per line, first = you; keep it root-owned, 0600).
   The agent can list the allowlist but can't change it.
8. **Test:** `sudo ra-email --test` (sends to you). If it lands in spam, mark it "Not spam" or add a Gmail filter
   on the recipient side: *from:* the bot address → *Never send it to Spam*.

Then ask in Telegram: "email me a summary of today's commits". The agent runs something like
`sudo ra-email --subject "Today's commits" --body-file summary.md` (`--body TEXT` or stdin work too; `--to ADDR` /
`--cc ADDR` for others on the allowlist, `--html` for an HTML body). With a file: `sudo ra-email --subject "Report"
--body-file body.md --attach report.pdf` (`--attach` is repeatable; relative paths are from the caller's
directory; `--body-file` and attachments are read as the agent user, never as root). Codex chats can use it too,
as one plain command (see [Waking from your phone](wake.md#waking-from-your-phone) on sudo in Codex: no pipes, so
`--body-file` rather than `cat … |`).

**Revoke:** on the bot account, myaccount.google.com/permissions → your app → *Delete all connections* (or
delete the OAuth client in Cloud Console). On the host, `sudo rm /srv/agent/secrets/gmail.json` stops it as well.
After a revoke (or an `invalid_grant` error), run `sudo ra-email --setup` again.

### Email to anyone else (you approve in Telegram)

Say in Telegram "email the hotel at reservations@… and ask for a quiet room and a late check-in". The agent
writes it and runs `sudo ra-email --to … --subject … --propose` (it always adds `--propose` for someone off
the allowlist). Since the hotel isn't on the allowlist,
nothing is sent: ra-email stores the exact message as a root-only draft and the bot shows it to you, with
**who it's From on the first line** (`From: 🤖 as the bot (bot address)`, or `From: 👤 as you (alias)`
followed by `⚠ SENDING AS YOU`), recipients, Cc/Reply-To, subject, the **whole** body and each
attachment's name and size, under three buttons.
A body too long for one Telegram message (about 3,500 characters) or with invisible characters (zero-width,
tag or bidi characters …) is refused, so what you see is what is sent; attachments you only see by name.



- **Send**: sends exactly this draft, once.
- **Send + Allow To 7 Days**: sends it and lets the agent email the draft's To recipients directly for 7 days
  (for the back-and-forth; `--list-recipients` shows the expiry, then they're dropped automatically). Cc
  addresses are never allowed; the preview's `Allowed 7 days if you tap Send + Allow To:` line names exactly
  who is. A draft whose To addresses are all allowlisted already has no such button.
- **Discard**: drops it.

The draft shows up in the chat you asked from: your private chat with the bot, or a group that holds only you
and the bot. If anyone else is in that group, it goes to your private chat instead and the group only gets a
one-line notice ("↪️ Approval sent to your private chat"), without the request. The outcome goes to the same
chat as the request. Drive shares, calendar changes, app requests and new repos work the same way. Approval
cards never go to another person's private chat, and only your own taps count: someone else on
`telegram_user_ids` (the first ID is you) can chat with the bot but can't approve anything.

The bot confirms in Telegram when it's sent (or why not); the agent can check too, in any chat, with
`sudo ra-email --history` (sent, discarded, expired...) or `--status ID`. To change something, tell the agent: it proposes a
new draft and discards the old one. Drafts expire after 24 hours; the agent may have at most 10 waiting,
30 proposals and 10 approved external emails a day (on top of the 20/day total). Such mail goes out with
**you in Cc and as Reply-To**, so the hotel's answer lands in your own inbox and you see what was sent.

Your tap can't be faked by the agent: the wake-bot Lambda signs it with a key only the Lambda (SSM) and root
on the host (`/srv/agent/secrets/approval.key`) can read, binding it to the draft's ID and hash and to the text
you saw; root-run ra-email checks all of that, plus expiry and single use, before sending. Details:
[ARCHITECTURE.md, "Email to anyone else"](../architecture/email-approval.md#email-to-anyone-else-telegram-approval).

**One-time setup** (laptop, after the change is deployed with `/deploy` or `make deploy`, host running):

```bash
make email-approval-key   # 1. new webhook secret (re-registers the webhook), 2. new approval key; re-run to rotate
```

The webhook secret is rotated **first, every time**: before this version the host (and so the agent) could
read it, and with it a fake "tap" would get signed. Approvals stay off until this has run (no key, no
signature). The key itself is agreed by Diffie-Hellman between your laptop and root on the host, so only
public values pass through SSM Run Command (whose history keeps parameters and output); it ends up only in
the Lambda-only SSM parameter and `/srv/agent/secrets/approval.key`.

**Bot address in previews.** The token can't read the bot's own address (that would need a Gmail read
scope), so `--setup` asks for it. On an install from before this, record it once (`make shell`):
`sudo ra-email --set-bot-address you.agent@gmail.com`. Until then previews say `🤖 BOT (address unknown)`
and Gmail fills in the address itself.

**Optional: send as your own address (`/sendas`, `--from`).** By default external mail comes from the bot's Gmail
address. To be able to send it from your main address instead:

1. In the **bot** Gmail account: *Settings (gear) → See all settings → Accounts and Import → Send mail as →
   Add another email address*. Enter your name and main address, keep "Treat as an alias" ticked, *Next*.
2. Gmail sends a confirmation code/link to your main address: confirm it there. (For a non-Gmail main address,
   Gmail asks for that provider's SMTP server; follow its prompts.)
3. On the host (`make shell`): `sudo ra-email --set-from you@example.com`. This **registers** the alias and
   switches to it. `--set-from none` switches back to the bot's address but keeps the alias registered;
   `--forget-from` unregisters it. Only the owner's SSM shell can register or change the address.
   Only drafts you approve in Telegram can use it: mail that goes out without your tap (the allowlist, and
   addresses a "Send + Allow To 7 Days" tap allowed) always comes from the bot. If the alias isn't verified,
   Gmail silently uses the bot's own address.
4. From then on, **`/sendas`** in Telegram toggles between **Bot** and **Me (My Address)**. A tap is signed by the
   Lambda with the approval key, like an email approval (its own signing domain, single use, 1 h, and never
   older than the last change), and root on the host applies it and confirms ("✅ Sender changed", From:
   …). The current setting under the buttons is reported by the host (only while it runs). "Me" without a
   registered alias is refused. Telegram can only switch between the two; the agent can't switch at all.
   `/sendas` is the **default** for new drafts. The agent can also pick the sender for one draft
   (`sudo ra-email --propose --from bot|me …`): Bot when it writes as itself (e.g. to a registered peer), Me only when
   you asked it to write in your name. `--from` works only with `--propose`, so it never changes mail
   that goes out without your tap.
   Every draft freezes its From when proposed and goes out exactly as shown, even if you switch `/sendas`
   while it waits. It's refused on Send (propose it again) only if that address is no longer set up: the
   alias was removed or changed (`--forget-from`, `--set-from`) or the bot's address changed.
