Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Google Calendar (ra-calendar)

The agent reads the **owner's own** Google Calendar with `sudo ra-calendar` (root-owned copy in
`/usr/local/bin`, sudo rule next to ra-drive). Unlike ra-email, ra-mail and ra-drive, its token belongs to the
account the owner picks at `--setup` (normally their personal one), not the bot's. Reads run at once; every
new, moved or deleted event is a request you approve in Telegram, through the same Lambda signing as a Drive share.

```mermaid
flowchart LR
  agent["agent (user agent)"] -->|"sudo ra-calendar calendars / agenda /<br/>show / find / free"| rc["/usr/local/bin/ra-calendar<br/>(root)"]
  rc -->|"check_request(): GET only"| cal["Calendar API v3<br/>(owner's token, root 0600)"]
  agent -->|"sudo ra-calendar add / move / delete"| rc
  rc -->|"calendar-pending/ID.json + {calendar_proposal}"| lam["wake-bot Lambda"]
  lam -->|"Approve / Discard"| tg["Telegram (you)"]
  tg -->|tap| lam
  lam -->|"{calendar_approval}: HMAC(approval key, ra-calendar-event/v1, …)"| q["SQS → chat bridge"]
  q -->|"sudo -n ra-calendar --approval"| rc
  rc -->|"exactly the request's one call,<br/>sendUpdates=none"| cal
  rc --> log["calendar.log (append-only) + journald"]
```

- **Token.** `calendar.json` in `/srv/agent/secrets` (root 0600): ra-email's OAuth client (same Google Cloud
  project), its own refresh token, scopes exactly `calendar.events` and `calendar.calendarlist.readonly` (no
  settings, ACLs or calendar create/delete), and the authorized account's address (the primary calendar's ID),
  shown after `--setup` and in the previews. The consent URL uses `prompt=consent select_account` so the owner
  picks the account. `--setup` refuses other scopes and only the owner's SSM shell may run it.
- **One gate.** `api()` → `check_request()` allows only: the token endpoint; `GET users/me/calendarList[/ID]`;
  `GET calendars/ID/events[/ID]`; and `POST/PATCH/DELETE calendars/ID/events[/ID]?sendUpdates=none` **only** when
  method, URL and body equal the call of the request being approved, while `--approval` runs. No `quickAdd`,
  `import`, `move`, `watch`, ACLs, settings or calendars. Redirects aren't followed (`ra_common/google.py`).
- **Times.** Input and output are in the owner's zone (`America/Los_Angeles`, the same as the chat config's
  `timezone` default and the trace files); new events are written as local time + that `timeZone`. Output never
  shows UTC.
- **Untrusted text.** Anyone can put events on the owner's calendar by inviting them. Titles, places,
  descriptions and names are printed one line each (hidden, bidi and control characters, newlines too, become
  `U+FFFD`; descriptions as `  | ` lines) between `<<< untrusted calendar data TAG …>>>` and
  `<<< end of untrusted calendar data TAG >>>`, with a fresh random TAG per run, so data can't close the block.
- **Requests.** `add` freezes the new event (`summary`, `start`, `end`, optional `location`, `description`; never
  attendees: `--attendee` is refused), `move` the event (ID, etag, title, place, old times) and the new
  `start`/`end`, `delete` the event, in `calendar-pending/<id>.json` (12 hex id, 128-bit hash of the canonical
  JSON), and invoke the Lambda with `{"calendar_proposal": {id, hash, text}}`; the Lambda posts it with
  **Approve / Discard** (`calendar:<a|d>:<id>:<hash>`). `move`/`delete` refuse events that are cancelled, a whole
  recurring series, special types (out of office, focus time, birthdays …), organised by someone else, or with
  other guests. A tap is checked like a Drive tap (webhook secret, your user ID, no hidden formatting, the
  button's own label), signed over `ra-calendar-event/v1\nid\nh\na\nexp\np\nu` and queued as
  `{"calendar_approval": …}`; the bridge (`email_relay.py`) runs `sudo -n ra-calendar --approval`. Root checks
  shape, signature, expiry, that the request is pending, unchanged and unexpired (24 h) and that the text you saw
  is its own preview, uses it up (`<id>.used.json`), re-reads a moved/deleted event and refuses if its etag changed
  or it now has guests, makes the call (a PATCH/DELETE carries `If-Match: <etag>`, so Google refuses it with 412
  if the event changed in between) and reports through `{"calendar_notice"}`. Description lines longer than the
  preview shows (1000 characters) are refused, so nothing is written that you didn't see. At most 10 wait, 30 a day.
- **Shared code.** The approval plumbing (lock, rate slot, token check, preview hash, Lambda invoke) is
  `ra_common/approval.py` and the OAuth/HTTP pieces `ra_common/google.py`, the same code as the other tools.
- **Audit.** `calendar.log`: a `request` line before any work (no line, nothing done), then `ok` / `refused` /
  `failed`, plus `proposed` (action, title, local time, event ID for move/delete, expiry), `approved`, `changed`
  (the resulting event ID), `change-failed` / `change-refused`, `discarded`, `approval-refused`, `expired`.
  `sudo ra-calendar --history [N]` / `--status ID` print each request's outcome from it (read-only; expired
  requests are pruned first, so they show as expired; a refused tap never overwrites a final outcome). The same
  lines go to the [activity log](activity-log.md#activity-log).

Threat model: the agent (or an injected instruction it follows) can read everything the owner's calendars show,
which is the point, and can propose any number of changes, but can't make the signature, so nothing changes in
the calendar that you didn't see and tap. With `sendUpdates=none`, no guests on new events and no changes to
events with guests, even an approved change never emails anyone. The token can't reach Gmail, Drive or calendar
sharing settings.
