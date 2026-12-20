Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Email to anyone else (Telegram approval)

For a recipient off the allowlist (a hotel while travelling), `ra-email` doesn't send: it freezes the email
as a draft and asks you in Telegram. Only your tap, signed by the Lambda, makes root send it.

```mermaid
sequenceDiagram
  participant A as agent (user agent)
  participant R as ra-email (root)
  participant L as wake-bot Lambda
  participant T as Telegram (you)
  participant Q as SQS chat queue
  participant B as chat bridge (user agent)
  A->>R: sudo ra-email --to hotel@… --subject … (--body-file or stdin)
  R->>R: build the exact message (Cc + Reply-To you, explicit From: bot or alias), store<br/>pending/ID.eml + ID.json (root 0700), log "proposed" + hash
  R->>L: invoke {"email_proposal": id, hash, preview text, chat (RA_CHAT_ID)}
  L->>T: preview + Send / Send + Allow To 7 Days / Discard<br/>(in that chat if approval_chat allows, else your private chat)
  R-->>A: "NOT sent yet: draft ID waiting for approval"
  T->>L: tap (webhook secret, your user ID, the button's label is that action's own)
  L->>L: HMAC(approval key, id, hash, action, exp, sha256(text you saw), user)
  L->>Q: {"email_approval": signed token} (wakes the host)
  L->>T: remove the buttons
  Q->>B: token
  B->>R: sudo -n ra-email --approval (token on stdin)
  R->>R: check signature, expiry, draft pending + unchanged,<br/>preview == text you saw; use the draft up; limits
  R->>R: send through Gmail (log attempt/sent)
  R->>L: invoke {"email_notice": "✅ Sent …", the draft's chat}
  L->>T: the outcome
```

- **Which chat.** The request shows up in the chat you asked from, and so does its outcome. The bridge gives the
  agent the turn's chat as `RA_CHAT_ID` (scheduled tasks: the task's chat; dev jobs: none), sudo keeps it for
  the root tools (`env_keep`, like `RA_TRACE_ID`), and the tool stores it in the request
  (`ra_common.approval.request_chat` / `stored_chat`) and sends it as `"chat"` with the proposal and the notice.
  The agent can set any value, so the Lambda's `email_approval.approval_chat` (the one place that picks the
  chat) uses it only if it's a group where you (the owner: the first allowlisted ID) are a member
  (`getChatMember`) and the member count is at most 2: you and the bot (`getChatMemberCount`). Anything else
  (any private chat, even another allowlisted user's), a missing chat or a failed check means the owner's private
  chat. Previews and outcomes that move to private because the stored group failed the check carry one
  `↪️ Sent here` line with a reason and a repair hint. They share one delivery activity event per stored
  group per UTC day. Fallback traces keep the request or approval trace ID when available and record the
  delivery result. A group with other people in it gets a content-free "↪️ Approval sent to your private chat" notice.
  For previews verified by root tools, the Lambda adds the routing line after the preview and signs only
  the original preview text on a tap. If the preview fills the message, the line is sent just before it.
  Repository approvals store the fallback reason and verify the full rendering, including the line.
  Taps count in either chat, but only yours: the callback checks the tapper is the owner (`is_owner`), not just
  allowlisted; other allowlisted users can chat, never approve (owner decision, 2026-12-02). `/homeline on|off`
  is owner-only the same way. The same goes for Drive shares, calendar
  changes, app requests and new repos (`ra-repo`: the proposal; its outcome edits that message).

- **The draft is immutable.** At proposal time root builds the final MIME bytes (recipients, Cc/Reply-To the
  owner, the `--set-from` alias, attachments read as the caller) and stores them with the metadata in
  `/srv/agent/secrets/pending/` (root 0700). The draft hash (128 bits of SHA-256 over the canonical metadata,
  which includes the SHA-256 of the bytes) is in the preview and the buttons; the bytes are re-hashed before
  sending. Drafts expire after 24 h; at most 10 wait, 30 proposals a day.
- **The sender is frozen and flagged.** `email-settings.json` keeps the registered alias (SSM-only:
  `--set-from ADDR`), the mode (`bot`|`me`) and the bot's own address (asked by `--setup`, or
  `--set-bot-address`; the `gmail.send` token can't read it, and ra-email doesn't use ra-mail's separate read token). At proposal time the
  From (alias in mode `me`, else the bot's address; no header if that's unknown and Gmail fills it in) goes
  into the message bytes and the mode and address into the hashed metadata. The agent may pick the mode
  for one draft with `--propose --from bot|me` (stored as `sender_choice: agent`, else `default`: the
  `/sendas` mode); `--from` without `--propose` is refused before anything is read or sent. The preview's
  first line is `From: 🤖 as the bot (addr)` or `From: 👤 as you (alias)` + `⚠ SENDING AS YOU`, then the
  `📧 Approve this email?` title. On approval the draft goes out exactly From what it shows, whatever
  `/sendas` says now; ra-email refuses (Send/allow; Discard still works) only if that address is no longer
  set up: a `me` draft whose alias was removed or changed, a `bot` draft whose recorded bot address
  changed. So nothing goes out from an address you didn't see. Drafts from before this change keep their
  old preview (`v: 1`: before `/sendas`, still checked against the current setting; `v: 2`: the From line
  under the title).
- **No tap, no Me.** Mail sent at once (every recipient on the allowlist, or temporarily allowed by
  "Send + Allow To 7 Days") is always From the bot's address, whatever the default is: only a draft the
  owner approved can carry their own address. The temporary allowlist holds To addresses only, never a
  sender.
- **`/sendas` (Bot/Me).** The Lambda answers `/sendas` with two buttons; if the host runs it also queues
  `{"sendas_status": true}`, and the bridge posts `sudo ra-email --sendas-status` below ("reported by the
  host": display only, the agent controls the bridge). On a tap the Lambda checks the webhook secret (from
  SSM), your user ID, that the message starts with the `/sendas` title without hidden formatting, and that
  **the tapped button's own label is that mode's label** (the agent can send messages with any buttons
  through the bot token, e.g. "Bot" on a `sendas:me` button). It signs
  `{v, act: set_from, mode, n (random nonce), iat, exp = iat + 1 h, u}` with the approval key over
  `ra-email-sendas/v1\nact\nmode\nn\niat\nexp\nu` (a different first line than draft approvals, and a
  different token shape, so neither signature passes for the other) and queues it as an `email_approval`.
  Root ra-email checks shape, signature, expiry, that the nonce wasn't used (kept until expiry), and that
  `iat` isn't older than the last change (the previous tap's `iat`, or the time of the owner's last SSM
  change), so a tap the agent held back can't undo a later choice. "Me" with no registered alias is
  refused. Then it switches, logs `sendas`, and confirms through `email_notice`, naming the drafts still
  waiting (they keep the From they show). Telegram only toggles; the alias address itself changes only from SSM.
- **What you see is what's approved.** The preview (headers, the whole body, attachment names/sizes, hash)
  is rendered by root from the stored draft, deterministically. A draft whose body doesn't fit one Telegram
  message, or whose subject, body or attachment names contain invisible characters (controls, format
  characters such as zero-width space/joiners, U+FEFF, soft hyphen, bidi controls and the tag block,
  variation selectors and other default-ignorables), is refused; the preview also replaces any such
  character by `U+FFFD`. CRLF bodies are normalised to LF. The Lambda keeps the draft visible.
  A folded tap must have a single expandable quote exactly over the details heading and hash.
  The Lambda signs a distinct digest of the exact UTF-8 preview including that boundary. Root
  re-renders the preview and checks the digest. A fully visible tap uses the original digest
  after NFC and whitespace normalization. Spoilers, hidden links and other unexpected formatting
  invalidate the tap.
- **The key.** `make email-approval-key` first rotates the webhook secret (`wake-setup.sh telegram
  --new-webhook-secret`), then runs a Diffie-Hellman exchange (RFC 3526 group 14, stdlib; code in ra-email,
  loaded by `scripts/email-approval-key.sh` on the laptop) with root on the host over SSM Run Command
  (`ra-email --new-approval-key <laptop public value>`, refused for the agent user). Root writes
  SHA-256(shared secret) to `/srv/agent/secrets/approval.key` and prints only its public value; the laptop
  stores the same key as the SecureString `/remote-agent-wake/secrets/email-approval-key`. SSM's command
  history and the SSM agent's files on the host only ever see public values. Never in Terraform state or the
  repo. The Lambda reads it on each tap, and for `email:` taps also re-reads the webhook secret from SSM
  (not the per-environment cache) before signing, so a rotated-out secret can't get a tap signed by a warm
  Lambda. The host role is denied it explicitly
  (`DenyLambdaOnlySecrets` in `wake-bot/chat.tf`), on top of the host role's general boundary
  (`DenyOtherParameters`, see "Host role: SSM parameters" under the permissions table).
- **Signed token.** `{v, id, h, a: send|allow|discard, exp (1 h), p, u, sig}`, `sig` = HMAC-SHA256 over
  `ra-email-approval/v1\nid\nh\na\nexp\np\nu`. ra-email checks the shape, the signature (constant time),
  `exp` (not past, not more than 1 h ahead), that the draft is still pending with the same hash, unexpired, and
  that `p` matches its own preview. Then, under a lock, it renames the draft to `<id>.used.json` and deletes the
  bytes **before** sending: each draft is used once (a replay, or Send after Discard, is refused).
- **Limits.** External mail (any To or Cc recipient off the permanent allowlist) takes a slot of 10 a day as well as
  one of the 20 a day overall. "Send + Allow To 7 Days" puts the draft's To addresses that aren't on the
  permanent allowlist (never Cc) in `email-allowlist-temp.json` with an expiry. The draft freezes that list
  (`allow` in its metadata, so in its hash) and the preview names it (`Allowed 7 days if you tap Send + Allow To:
  …`); a draft with none gets no such button; until then the agent sends to them directly (still Cc/Reply-To you, still counted as external);
  expired entries are pruned on every run; `--remove-recipient` drops one early.
- **Root and boto3.** To reach the Lambda, root-run ra-email uses the system `python3-boto3` with the
  instance role. Before importing it, it drops every `AWS_*`/`BOTO*` variable, sets `HOME` to root's and points
  `AWS_CONFIG_FILE`/`AWS_SHARED_CREDENTIALS_FILE` at `/dev/null`, so the agent's `~/.aws/config`
  (`credential_process`, `endpoint_url`) can't run code as root or redirect the calls.
- **Outcome.** Root tells you through the Lambda (`email_notice`) after sending, a failure or a refused
  approval (so a forged one shows up too). For email, Drive, calendar and app notices,
  the bridge can repeat a direct send only after a definite refusal in the same checked chat
  without a flood limit. A lost response records an unconfirmed notice and stops there.
  This affects delivery only. The approval result stays in the audit log.
- **Audit.** `email.log` gets `proposed` (draft id, hash, message SHA-256, attachments, expiry), `approved` /
  `discarded` / `approval-refused` (with the draft id the tap named) / `expired` (written when an unapproved
  draft is pruned), `attempt` + `sent`/`failed` (with the draft id and hash) and `temp-allow`.
- **Outcome for agents.** `sudo ra-email --history [N]` / `--status ID` print what became of each draft (and
  direct send) from that log, read-only: id, pending / approved / sent / discarded / expired / failed /
  refused, times, From mode, recipients, subject, attachment names, Gmail id. No bodies, hashes or tokens. So
  any conversation or agent can check after the owner's tap, without a message back into one chat.

**Threat model.** The agent user (and anything that prompt-injects it) runs code as `agent` with the
instance role's AWS credentials and the Telegram bot token. What it can do, and why it isn't enough:

| It can | Why that doesn't send an email off the allowlist |
|---|---|
| propose any draft, any number of times | only you can approve; 10 pending, 30/day, 24 h expiry |
| run `sudo ra-email --approval` with anything | needs an HMAC from the key it can't read (root-only file; SSM read denied to the host role) |
| read approvals from the SQS queue (the bridge runs as `agent`) | each is bound to one draft, action and preview, expires in 1 h, and is single use: using it does only what you approved |
| inject messages into the queue (direct-invoking the Lambda, e.g. as a "scheduled task") | same: unsigned or altered tokens are refused |
| invoke the Lambda's `email_proposal`, or use the bot token, to show you any text with Send buttons for one of its drafts | the Lambda signs the hash of the text you saw; the host refuses unless it is exactly that draft's own preview, so a misleading message can't approve a different email |
| edit or replace the genuine preview message (bot token) | the edited text no longer matches; hidden-formatting entities are refused |
| forge a Telegram webhook call to the Lambda | needs the webhook secret: denied to the host role, and rotated by `make email-approval-key` before the key exists (it could read the old one); email taps are checked against SSM, not a cache |
| hide content in a harmless-looking email | invisible characters and bodies longer than the preview are refused |
| change the allowlist, the From alias, the bot address, or make a new key | `--add/--remove-recipient`, `--set-from`, `--forget-from`, `--set-bot-address` and `--new-approval-key` are refused when `SUDO_USER` is `agent` |
| switch Bot/Me, or show you a fake `/sendas` menu | a switch needs a Lambda-signed tap; the Lambda signs only a tap on a button labelled for that mode; the alias must already be registered from SSM |
| replay or reorder `/sendas` taps it relays | each nonce works once, 1 h expiry, and a tap older than the last change is refused |
| switch while a draft waits, so it goes out from another address | the draft's From is frozen in its bytes and hash and goes out as shown; approval is refused if that address is no longer set up |
| pick Me (`--from me`) for mail that skips the tap | `--from` only works with `--propose`; mail sent without a tap is always From the bot |
| write files anywhere it can | `pending/`, the key and the allowlists are in `/srv/agent/secrets` (root 0700); ra-email refuses non-root or writable files |

Left open: what you approve is only as good as what you read. Attachments are listed by name/size only, and
an HTML body is shown as source (hidden styling is visible there but easy to miss). The
agent can also delay or drop an approval (it controls the bridge), so an approval can arrive up to 1 h
late or never; you get a Telegram message either way only when ra-email runs. The same goes for
`/sendas` taps, and the "current setting" line under `/sendas` comes from the bridge, so a compromised
agent could misreport it; the signed confirmation and each draft's From line come from root. Rotating the key
(`make email-approval-key` again) invalidates approvals in flight.

### Correspondent cards

The host spools a root-owned preview with a stable request ID and request hash. The bridge
keeps sender, subject and destination visible and can fold the stored path and identifiers. The Lambda checks the webhook secret, owner and
button label and signs the tap in the `ra-mail-peer/v1` domain. Root checks the request and
preview hashes, expiry, and single use. A Process tap also rechecks the current receive rule,
off switch and loop pause before it queues a fresh mail turn. `/peer` changes use the
separate `ra-mail-peer-switch/v2` domain and bind the Telegram message time and update ID.
