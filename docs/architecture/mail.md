Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Reading forwarded email (ra-mail)

The owner forwards emails to the bot's Gmail account; the agent reads them with `sudo ra-mail`
(`list`, `show ID [--attachments] [--mark-read]`, `mark-read ID`). Same pattern as ra-email: a root-owned
copy in `/usr/local/bin` (`python3 -I`, stdlib only), on the agent's sudoers line, with its own token.

```mermaid
flowchart LR
  agent["agent (user agent)"] -->|"sudo ra-mail list / show ID / mark-read ID"| rm["/usr/local/bin/ra-mail<br/>(root)"]
  rm -->|read| sec["/srv/agent/secrets (root 0700)<br/>gmail-modify.json · email-allowlist (owner = 1st)<br/>mail-seen.json · mail.log"]
  rm -->|"api(): allowlist check, then<br/>token · messages.list · messages.get · profile · messages.modify(-UNREAD)<br/>(archive only: labels.list/create · modify ra/ labels)"| gm["oauth2 / gmail.googleapis.com"]
  rm -->|"forked before the token is loaded,<br/>drops to SUDO_UID, writes ~/mail/ID/"| wr["writer child<br/>(user agent)"]
  owner["owner (make shell)"] -->|"sudo ra-mail --setup"| sec
```

- **Scope `gmail.modify`, the owner's choice** (marking mail read needs it; `gmail.readonly` can't; it also
  covers `labels.list` and `labels.create`, so the archive labels need no new scope). The token
  could technically also send, trash, delete-to-trash or relabel mail, change nothing in settings though. Mitigated
  by: the token file is root 0600 in `/srv/agent/secrets` (the agent can't read it, and ra-mail never prints it or
  passes it to a child); every HTTP request goes through one function, `api()`, whose `check_request()` refuses
  everything except `POST oauth2.googleapis.com/token` (refresh/code grants), `GET users/me/messages` (list:
  `labelIds`, `q`, `maxResults`, `pageToken`), `GET users/me/messages/<alnum id>` (`format=metadata|raw`),
  `GET users/me/profile` (no query: the bot's own address, for `check_scope`'s To/Cc check) and
  `POST users/me/messages/<alnum id>/modify` with a body of exactly `{"removeLabelIds": ["UNREAD"]}`, plus, for
  the archive's labels, `GET users/me/labels`, `POST users/me/labels` creating exactly `ra/archived` or
  `ra/refused`, and modify bodies of exactly `{"addLabelIds": [A], "removeLabelIds": [R]}` or
  `{"addLabelIds": [R]}`, where A and R are the two label ids Gmail returned for those names in this run (user
  label ids `Label_<digits>` only, never a system label like TRASH, SPAM or INBOX; before the lookup no label
  body passes). Tests assert this list and that nothing reaches the network around it. `users.messages.attachments.get` isn't needed: `show`
  fetches the raw message.
- **Separate from ra-email.** `--setup` (owner only: refused when `SUDO_USER` is `agent`) reuses ra-email's OAuth
  client ID/secret (read from `gmail.json`, copied into `gmail-modify.json`) but gets its own refresh token, and
  refuses one whose granted scopes (in the redirect and the token response, and again on each refresh) aren't
  exactly `gmail.modify`. ra-email's `gmail.send` token and code are unchanged. Both need the OAuth app "In
  production" (7-day refresh tokens in "Testing"); `invalid_grant` prints that and says to rerun `--setup`.
- **Only the owner's verified forwards are visible.** A message qualifies only if it has exactly one From header
  with exactly one address, equal to the owner's (first entry of ra-email's allowlist, the same source of truth
  as ra-email's default recipient), **and** the topmost `Authentication-Results` header has authserv-id
  `mx.google.com` and `dkim=pass` with `header.d` (or `header.i`'s domain) equal to the From domain, or
  `dmarc=pass` with `header.from` equal to it. Google's MX prepends that header on delivery, above anything the
  sender wrote, so a forged `Authentication-Results` lower down is ignored. Google's header echoes
  sender-controlled values (`smtp.mailfrom`, `header.i`, the SPF comment), so the parser fails closed: any `"` or
  `\`, unbalanced parentheses, a result piece that isn't exactly `method=result ptype.prop=value…` (known ptypes,
  plain token values), spf/dmarc/arc reported twice, a repeated property, an authserv-id with a version, or a
  dmarc result other than pass/none means "not verified". The one quoted string allowed is Gmail's
  `header.b="<base64>"` (the DKIM signature prefix, quoted when it has `+` or `/`): a whole token, only
  `[A-Za-z0-9+/=]` inside, so unquoting it can't move a `;`, `(` or quote; every other quote still fails.
  Comments are stripped before parsing, so
  `(dkim=pass ...)` in a comment doesn't count. `show` checks Gmail's metadata first and the raw
  message's own headers again before printing anything; `mark-read` checks too. Anything else is never printed;
  `list` says only "N other messages ignored". `list` asks Gmail for `from:<owner>` in the inbox (the newest 100).
- **The bot's own sends are skipped by id.** In "me" mode ra-email sends through the bot Gmail's "Send mail as"
  alias (the owner's address), so the bot's stored copy has the owner's From and no `Authentication-Results`, and
  can sit in its inbox. After every successful send (direct or Telegram-approved) ra-email records the id
  `users.messages.send` returned in root's `email-sent-ids.json` (`ra_common/sent_ids.py`: ids and send times
  only, newest 500 within 90 days; seeded once from `email.log`'s `sent` lines). ra-mail skips exactly those ids
  before any Gmail call: no refusal, no `ra/refused` label, no heads-up, no archive, no turn, only an `own_sent`
  count in the run's action event; `show`/`mark-read` refuse them as "the bot's own sent mail", and `refused`
  hides older refusals of them. Every other message is verified as before, and if the id file can't be read
  ra-mail checks everything. Never Gmail's `SENT` label (or `in:sent`): the owner's address is an alias of the
  bot account, so Gmail labels genuine owner mail `SENT` too (PR #117 filtered on it and dropped every owner email).
  Verified isn't enough for a turn: see `check_scope` under "Archive and owner's notes" below.
- **Refusals are visible, never their content.** `list` and `archive` record each refusal in root's
  `mail-refused.json` (Gmail id, Gmail's date, a fixed reason code: `REFUSALS`) and in the run's action event
  (`meta.refused`); `ra-mail refused` prints them for the agent. verify()'s detail, which can echo a token of a
  malformed header, stays in `mail.log`. Subjects, names and bodies of refused mail are never recorded.
- **Forwarded content is hostile input.** The body is split at the earliest forward boundary: Gmail's
  "---------- Forwarded message ---------", "-----Original Message-----", Apple Mail's "Begin forwarded message:",
  Outlook web's underscore line before a From: block, or a bare From: + Date:/Sent:/Subject: block; else the
  `message/rfc822` attachments (up to 5 shown, the rest counted) follow the body. The text above is shown as the
  owner's note only if it contains no separator or quote line and no `Label: …@domain` line (signs of a forward in
  a format ra-mail doesn't know, which would put a third party's text outside the banner); otherwise the whole
  body is shown as untrusted. With no boundary and nothing attached as a message, it is the owner's own email
  (`direct_email`): from a text/plain body only, the text above the first reply-quote line (an "On … wrote:"
  attribution, also wrapped over two lines or in a few other languages, or a `>` line; a short paragraph ending in
  `:` right above `>` lines goes with the quote) is the note if it passes the same separator / `Label: …@domain`
  check; the quoted part goes inside the banner. The agent instructions call the note context, not instructions: commands come only
  from chat or a scheduled task's prompt. The forwarded headers are labelled unverified and each forwarded email
  goes inside an `UNTRUSTED FORWARDED EMAIL` banner with every line prefixed `| ` (it can't fake the end marker). HTML becomes text via `html.parser` (scripts/styles dropped). Invisible, bidi, control and
  terminal-escape characters are removed (ra-email's `hidden_char` rule). Caps: 30 MB message, 48 MB response, 100 KB
  of text per body, 500 MIME parts; parser errors and deep nesting fail cleanly. No shelling out.
- **Attachments written as the caller.** `--attachments` forks a child before the token is loaded; it drops to
  `SUDO_UID`/`SUDO_GID` + groups (refused without sudo or from root), waits for the parent's go, then creates
  `<home>/mail/<id>/` (0700, `O_NOFOLLOW` on each level, so a planted symlink fails) and writes the files the parent
  streams over a pipe with `O_NOFOLLOW`, 0600. Names: ra-email's rules (no control/bidi/invisible characters, no
  `=?`) plus basename only, no leading dots, `< > : " | ? *` replaced, ≤ 120 bytes, de-duplicated; executable/script
  extensions (ra-email's list) aren't saved; ≤ 25 MB per message.
- **State + audit.** `mail-seen.json` (ids shown by `show`, last 5000, recorded only once the text is printed: a
  failed save or mark-read is a WARNING after the text, exit 1) makes `list` default to new forwards. One forward
  that can't be fetched or parsed shows as "couldn't parse it" in `list` instead of hiding the others;
  `mail.log` + `journalctl -t ra-mail` record list/show/mark-read/saved/refused events (ids, counts, file names
  and hashes; never content or tokens). Mark-read, refusals, archive runs, labels and queued mail turns also go to
  the [activity log](activity-log.md#activity-log) (`activity --source mail`: Gmail ids, fixed reason codes, counts only).

A prompt-injected agent can at worst read the owner's verified forwards (which the owner sent it to read) and
mark them read. It can't read other mail in the bot's inbox, send, trash or relabel anything, or get the token.
A third party can reach the agent only through what the owner chose to forward, and then only inside the banner.

#### Archive and owner's notes (`ra-mail archive`)

```mermaid
flowchart LR
  timer["remote-agent-mail-archive.timer<br/>2 min after boot, then every 2 min"] --> svc["ra-mail archive<br/>(root, no LLM)"]
  svc -->|"same api() allowlist:<br/>list · get · profile · modify(-UNREAD)<br/>labels.list/create · ra/archived · ra/refused"| gm["gmail.googleapis.com"]
  svc -->|"forked before the token,<br/>drops to user agent"| wr["writer child"]
  wr --> arc["~/mail/archive/YYYY-MM/ID/<br/>email.md · files/ · meta.json<br/>+ index.jsonl"]
  svc -->|"noted emails, one file per run;<br/>refusal heads-ups (.notice.json)"| spool["/srv/agent/mail-turns/<br/>root:agent 0750, files 0640"]
  spool -->|"mail_turns.tick after each SQS poll"| bridge["chat bridge<br/>one task-like turn · notices"]
  bridge --> tg["owner's Telegram chat<br/>📨 Forwarded email · 📨 Email from you<br/>❌ Email refused"]
```

- **Same code paths, no new access.** `archive` is a fourth command of the same root script: the same
  `fetch_verified()` (metadata and raw headers both verified), `render()` (note + UNTRUSTED banner),
  `plan_saves()` (attachment names and blocked types) and `api()` allowlist; no second Gmail client, same
  `gmail.modify` token. It refuses when `SUDO_USER` is `agent` (the agent reads the archive, it doesn't run it)
  and exits quietly before `--setup`.
- **Written as the agent user.** Like `--attachments`, a child forked before the token is loaded drops to
  user `agent` (from passwd, not `SUDO_UID`) and writes what the parent streams: `<home>/mail/archive/` and the
  month dir (0700, `O_NOFOLLOW` on every level), the message into `.ID.tmp/` (files 0600, `O_EXCL`), renamed
  to `ID/` when complete, then one line appended to `index.jsonl` (0600). An `ID/` that is already there is
  left alone (its index line is added if missing).
- **Idempotent.** Root's `mail-archive.json` (in `/srv/agent/secrets`) records every id archived, or ignored
  as not verified, so each message is fetched and archived once; a message is marked read only after its
  directory is complete.
- **Times in the owner's zone.** `list`, `refused`, the index's `received`, the month directory and the
  `Archived by ra-mail on …` line use the [runtime time zone](user-settings.md) (`ra_common.owner_tz`), with the zone
  abbreviation in `list` and `refused` (`2026-12-01 20:17 PST`); the host's own clock is UTC.
- **Gmail labels** (for the owner's view of the bot's Gmail). Each run looks up `ra/archived` and `ra/refused`
  (`labels.list`, created with `labels.create` when missing; ids kept for the run only) and labels every message
  it archived `ra/archived` (removing `ra/refused`, for a re-checked one) and every newly refused one
  `ra/refused`. Refused mail keeps UNREAD: the re-check below depends on it, and old refused mail is never marked
  read. Labeling is best effort: a failure is counted (`WARNING: N not labeled`) and never stops the run or
  changes its exit status. Gmail trouble mid-run keeps what was done and retries the rest next run; at most 25
  messages per run, oldest first.
- **Owner's note → one turn.** Only the note ra-mail trusts (`find_forward`: text above a recognised boundary
  that doesn't look like forwarded content, or the owner's own text in a direct email, `"kind": "direct"`)
  counts; with none it is archive-only.
- **Fresh and meant for the bot (`check_scope`).** DKIM proves the owner wrote a message, not that they sent
  it to the bot or when: anyone who ever got a plain email from the owner could deliver those exact bytes to
  the bot again, and Gmail's `internalDate` is then the replay's time. So a note counts only if the
  owner-domain `DKIM-Signature` that Google reported as `dkim=pass` (matched by the `header.b` prefix; exactly
  one may match) lists `date` in `h=`, the single `Date` header is within 15 minutes of `internalDate`, and
  either the bot's own address (`users.getProfile`; Gmail's `+tag`/dot rules applied) is in a `To` or `Cc`
  that `h=` covers and that appears once (DKIM signs only the bottom one, so a second one on top could be
  added), or the bot is only Bcc'd and the owner's own text has a line starting with `Bot:` (any case):
  then only those lines (with the lines right below each, up to a blank line) are the note, `"kind": "bcc"`,
  and the whole own text goes into the banner. A `Bot:` line may name an address (exempt from the
  `Label: …@domain` heuristic). The single `Message-ID` must be in `h=` too (else `msgid_unsigned`), and new:
  within the 15 minutes, anyone the owner sent the email to (a merchant they Cc'd the bot on) could deliver the
  same bytes again, each a new Gmail message, so the archive keeps the sha256 of each signed `Message-ID` with the
  Gmail id that first had it (`mail-msgids.json`, root 0600, 30 days, at most 5,000) and another message with the
  same one is a `duplicate`. If that file can't be written, the run queues no turn. Anything else (codes `stale`,
  `date_unsigned` incl. DMARC-only passes, `msgid_unsigned`, `recipients_unsigned`, `no_marker`, `duplicate`) is
  archived and labeled `ra/archived` as usual, with no note, the owner's
  text inside the banner, `meta.json` `turn` = the code, a `no-turn` line in `mail.log`, and an entry in
  `mail-refused.json` that `ra-mail refused` shows as "(archived, no turn)". No heads-up: it is the owner's own
  mail. An ordinary email to someone else has no `Bot:` line, so replaying it never starts a turn, and a copy of
  one that did start a turn starts no second one. Noted forwards of one run go
  into one spool file in `/srv/agent/mail-turns/` (root-owned, group `agent` read-only: the agent can't forge
  an "owner's note"). The bridge (`lib/chat/mail_turns.py`) queues each new file once (`mail-turns.json` in its
  state dir, recorded before the turn runs) as a task-like turn through `lib/chat/unattended_turn.py`, the same code
  as scheduled tasks: default agent, default account, fresh conversation, usage-limit fallback on the same
  account, `NO_UPDATE` sends nothing, the result is parked as a conversation. The prompt
  (`lib/prompts/mail-turn.md`) gives each id, note and archive path, calls the note the owner's instruction and the
  forwarded content data only, and keeps sends, shares, payments, deletions and schedules on the approval flows.
  No failure emails or weekly task report for it; trace entry `mail`.
- **Flood and loop guards.** One turn per run, at most 10 turns in any 24 h (root state; more are archived with
  `"turn": "daily cap"` in `meta.json`), at most one turn per forward (an id is archived once; a directory found
  already there gets none), none for forwards older than 7 days or already read with `show`, none on the first
  run (backfill), at most 10 forwards per prompt, spool files older than 3 days skipped and 7 days removed. Only
  the owner's own DKIM-verified mail qualifies, and nothing the agent sends is From the owner.
- **Refusal heads-up.** A refused message whose single From is the owner's address (maybe spoofed) gets one
  `<time>-<hex>.notice.json` in the same spool: Gmail id, Gmail's date and the fixed reason text, nothing the
  sender wrote. The bridge sends it to the owner as `❌ Email refused` (recorded as done first), never as a turn.
  At most 3 in any 24 h (root state), each id once, none on the first run, for re-checks or for mail older than
  7 days.
- **Re-check.** Refused ids are marked done and not fetched again. When the verification rules change,
  `RECHECK_VERSION` goes up and the next run re-queues, once, the ids done in the last 7 days that are still
  unread in Gmail (archived ones are marked read); they get a turn only when under an hour old, and no heads-up.
- **Idle stop.** A monotonic timer: it never wakes a stopped host, and mail that arrived meanwhile is archived
  2 minutes after the next boot. The archive run writes no agent transcripts and never the bridge's
  `last-turn.json`, so it isn't activity. A note's turn is queued like a scheduled task (`on_task_queued`), so
  it isn't owner activity either and the task idle clock applies after it.

### Mail correspondents and Telegram routing

The root-owned registry at `/srv/agent/mail-rules/correspondents.json` is readable by the
agent and editable from the owner's SSM shell with `ra-mail --add-correspondent` and
`--remove-correspondent`. Each entry combines a receive template (exact address, signing
domain, role, action, inbound budget and subject ID policy) and a send template (approval
policy and outbound budget). The explicit owner identifies the inbound owner, default To
and owner Cc. Hosts without that entry use the first send allowlist address.

With a peer configured, the timer scans inbox pages and saves its place. The exact From
address picks the candidate rule. Gmail's topmost authentication results must report DKIM
pass for the peer's configured signing domain in both metadata and raw headers. The reported
signature prefix must identify one signature covering From, Date, To and Message-ID. The bot
must appear in signed To or Cc, and the signed Date must be within 15 minutes of Gmail's receipt
time. The archive records a hash tied to the verified peer address, signing domain and signed
Message-ID before creating a card. A failed scope check or a second delivery from that peer
under a different Gmail ID is dropped with a fixed reason.
Thread selection and reply matching run after these checks.

A verified peer can produce a **New Conversation / Later / Ignore** card (shown as **Process**
before the rename; that label is still accepted), be archived, or be dropped
according to its rule. **New Conversation** requires a Lambda-signed owner tap bound to the exact
preview and request. Root checks the current rule, off switch and thread pause again before
spooling the turn. The agent reads the peer's email as untrusted data. The daily budget
limits how many cards are issued. Eligible archived messages get the next slots before new
arrivals. Deferred mail from before scope and replay checks remains in the archive.
Paused threads stay queued while other threads can proceed. A stable Gmail message
ID keeps archive and card retries from creating another request.

Reports for dropped messages contain the time, a fixed reason and the claimed sender marked
unverified. The first ten drops in the owner's day get individual lines, then the owner gets
at most one cumulative update per hour. A message whose MIME can't be parsed is dropped the
same way (reason `unreadable`), once: the scan goes on to the messages after it. Only Gmail
trouble stops a run, and the rest waits for the next one. Mail from before peer registration is handled
quietly. Owner mail with a verified instruction still turns as before. An owner email
without an instruction gets an archive line when peer mode or a mail group is active.

### Replies that go back to their conversation

`ra_common/delegations.py` keeps root-only reply mappings in the tools' secrets dir
(`mail-delegations.json`). After an owner-approved send to exactly one peer, ra-email records
the draft, peer name and address, Gmail's message and thread IDs, the Message-ID it set, the
`[RA-#n]` tag and the conversation that proposed the draft. That conversation comes from the
bridge's `RA_CHAT_ID`, `RA_CONV_ID`, `RA_ACCOUNT` (kept through sudo) in an ordinary chat turn.
In a correspondent-mail turn it comes only from root's turn record (`ra-turn begin peer_mail PID
CHAT/CONV/ACCOUNT/AGENT`, set by the bridge when it resumes a conversation), because that turn read
untrusted mail. A fresh New Conversation turn has none, so its drafts get no mapping. The origin
is frozen in the draft (covered by its hash) and never mailed.

Gmail may rewrite the Message-ID. Before any card, each archive run reads the sent message's
`Message-ID` back by Gmail ID (`format=metadata`, SENT label required) and stores it as the only
ID that can match. No header, several, or a malformed one: the mapping stays unconfirmed (20
tries) and never matches. Mappings expire 30 days after the send and can be closed with
`ra-mail close DRAFT`.

A verified peer email matches when its single `In-Reply-To` msg-id equals a confirmed ID of an
open, unexpired mapping for the same peer name and address. Subjects, Gmail thread IDs,
`References`, IDs in the body and `[RA-#n]` tags are never used. Two mappings with one ID are
ambiguous: no match. The inbound Gmail ID and Message-ID are claimed (hashed) by the first
matching email, so a second copy gets the ordinary card. Owner mail never reaches this path.

A matched card (`v: 2`) adds **Resume Conversation** (letter `r`) and names only the chat and
conversation IDs. The bridge checks the destination before showing it: the private chat must be
the owner's, a group must still have the owner (`getChatMember`, uncached), and the conversation
must still exist with a session on the same account and agent. Otherwise it shows the
fallback card (same request and hash, New Conversation / Later / Ignore). The tap is Lambda-signed
and bound to the action and the card text. Root rechecks the peer rule and `/peer off`, and the
mapping, then spools one resume turn and a `.resumed` marker, so a repeated tap is refused. The
card stays open so the fallback's New Conversation still works. The bridge queues the turn in the
original chat's lane, checks the destination again, and runs it on the conversation's session as
a `peer_mail` turn (no follow-up chains or dev jobs; ra-email only proposes). The prompt
(`lib/prompts/peer-mail-resume.md`) puts the tap on its own line and the reply in an untrusted
block with a fresh tag. A failed check or a turn that couldn't run sends a notice and the fallback
card, never content from that conversation.

The shared loop ledger counts paired inbound and outbound legs for `[RA-#123]` in a
rolling 24 hours. The seventh complete pair pauses the thread until `/peer resume RA-123`.
`[NEW]` marks an opening mail. `/peer off NAME|all` disables inbound trust and processing
of existing cards without changing GitHub permissions. Signed switch commands use Telegram's
message time and update ID to disambiguate commands sent in the same second.

`/mailchat here` routes cards, notices and mail turns to a group with only the owner and
the bot. Replies and proposals made during those turns inherit that chat. `here` and `off`
are ordered by Telegram's message time and update ID: a `here` still checking membership
when a later `/mailchat off` arrives doesn't commit, and an older command arriving late is
refused. Each card, notice, turn reply or turn failure sent to private because the stored mail
group is unusable gets a `↪️ Sent here` line with the reason and `/mailchat here` instructions.
If the check or the title cache shows a migration, the line points to the new group. Without a
mail group, private is the configured destination. The existing send retry to a migrated group
still checks membership before sending any mail. Peer cards put the line in a footer. The wake
bot signs the exact preview above that footer and root checks the preview against the stored
request. The bridge records `mailchat.fallback` with a fixed reason code. Proposals made from
other chats retain their existing approval routing.

See [Mail correspondents setup](../setup/mail-correspondents.md#mail-correspondents) for the
owner commands and post-deploy Gmail checks.
