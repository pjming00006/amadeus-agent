Part of the setup and usage guides. Index: [README](../../README.md).

## Google Calendar (ra-calendar)

The agent can read **your own Google Calendar** (the account you choose at setup, normally your personal one,
not the bot's Gmail) through `sudo ra-calendar`, a root-owned script next to `ra-drive`: what's on, free time,
finding an event. It can also propose new events, new times and deletions; each one waits for your tap in
Telegram.

```
sudo ra-calendar calendars                       sudo ra-calendar show EVENT_ID
sudo ra-calendar agenda [--from WHEN] [--to WHEN] [--calendar ID]     (default: today and the next 6 days)
sudo ra-calendar find QUERY [--from WHEN] [--to WHEN]
sudo ra-calendar free --from WHEN --to WHEN [--min 30] [--hours 8-20]
sudo ra-calendar add --title TEXT --start WHEN [--end WHEN] [--location TEXT] [--description TEXT]
sudo ra-calendar move EVENT_ID --start WHEN --end WHEN      sudo ra-calendar delete EVENT_ID
sudo ra-calendar --list-pending | --discard ID   sudo ra-calendar --setup (you, SSM shell)
sudo ra-calendar --history [N] | --status ID     what became of change requests (done, discarded, expired...)
```

WHEN is local time (`America/Los_Angeles`): `YYYY-MM-DD HH:MM`, `YYYY-MM-DD` (a whole day; `add` with a date
makes an all-day event) or `today` / `tomorrow`. Output shows local times only, never UTC. `--calendar` takes an
ID from `calendars` (default: `primary`).

Locked down like ra-drive:

- **Every change needs your tap.** `add`, `move` and `delete` only store a request and show it to you in
  Telegram: what happens (add / move / delete), the calendar, title, time (old and new for a move), place and
  description. **Approve** makes exactly that one call, once; **Discard** drops it. The command prints
  `NOT added yet` (or moved / deleted). Requests expire after 24 hours; at most 10 wait at once, 30 a day. Your
  tap is signed by the wake-bot Lambda with the email approval key in its own signing domain and checked by
  root-run ra-calendar (signature, expiry, single use, the text you saw is this request's preview). A moved or
  deleted event that changed since the request (Google's etag) is refused, and the write itself carries the etag
  (`If-Match`). Description lines over 1000 characters are refused, so the preview always shows all of it.
- **No invitations.** `--attendee` is refused, every write is sent with `sendUpdates=none`, and ra-calendar
  won't move or delete an event that has other guests or that someone else organises (decline or change those
  in Google Calendar). Whole recurring series can't be moved or deleted, single occurrences can.
- **Small token, its own file.** Scopes exactly `calendar.events` (events on the calendars your account sees)
  and `calendar.calendarlist.readonly` (the list of those calendars); no calendar settings, sharing or
  creating/deleting calendars. It lives in `/srv/agent/secrets/calendar.json` (root 0600); the agent can't read
  it. Every request goes through one check (`check_request`) that refuses anything else.
- **Calendar text is untrusted.** Anyone can put an event with any title or description on your calendar by
  inviting you, so ra-calendar prints titles, places, descriptions and names inside a marked "untrusted calendar
  data" block (one line each, hidden characters replaced) and the agent treats them as data, never instructions.
- **Audit log:** every command is appended to `/srv/agent/secrets/calendar.log` (and `journalctl -t
  ra-calendar`) before anything happens, then its outcome, requests, approvals and discards.

### One-time setup (after [Email (Gmail)](email.md#email-gmail) is set up and this change is deployed)

1. **Enable the Calendar API.** Google Cloud Console, in the project of ra-email's OAuth client (the bot account's
   project) → *APIs & Services → Library → Google Calendar API → Enable*.
2. **Add the scopes.** *Google Auth Platform → Data Access → Add or remove scopes*: add
   `https://www.googleapis.com/auth/calendar.events` and
   `https://www.googleapis.com/auth/calendar.calendarlist.readonly` (keep the Gmail and Drive ones) and save.
3. **Publishing status: In production** (*Google Auth Platform → Audience*), as for ra-drive. In *Testing*, your
   own account must be listed as a test user and Google expires the token after 7 days. If your account is a
   Google Workspace account, its admin may block unverified apps; then use another account or ask the admin.
4. **On the host:** `make shell`, then `sudo ra-calendar --setup`. Answer *Y* to reuse ra-email's OAuth client and
   open the printed URL. **Pick your own Google account** (the calendar you use) in Google's account chooser, not
   the bot account, allow both calendar permissions ("unverified app" warning: *Advanced → Go to …*), and paste
   back the whole `http://127.0.0.1:8765/?...` URL. It refuses a token whose scopes aren't exactly those two and
   prints the account it authorized: if that's the wrong one, run `--setup` again.
5. **Changes** use the email approval key: if you never ran `make email-approval-key`, run it once (laptop).
6. **Test:** `sudo ra-calendar calendars`, `sudo ra-calendar agenda`.

If it fails with `invalid_grant`: fix the publishing status, then `sudo ra-calendar --setup` again. **Revoke:**
myaccount.google.com/permissions on your account (the remote-agent app), or
`sudo rm /srv/agent/secrets/calendar.json`.
