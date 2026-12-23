Part of the setup and usage guides. Index: [README](../../README.md).

## Laptop agent browser

For sites that block this host's browser even through the home line (Zocdoc's DataDome, for example): host
agents read the page in a **separate Chrome on your Mac**, with its own profile. It never touches your own
Chrome profiles, logins or passwords; it's never signed in to Google; it works at the page level (no screen
capture, no taking over your mouse or keyboard). **Off by default: you switch it on and off yourself** with
`/laptop on`, `/laptop off` and `/laptop status` in Telegram. How it works:
[docs/architecture/laptop-browser.md](../architecture/laptop-browser.md).

- **What agents can do**: open public pages, read text and links, click links, tabs, filters and pagination,
  type into search and filter boxes, screenshot that one tab.
- **What it refuses**: logins, passwords, card numbers, email/phone and other personal fields, message boxes,
  and anything that buys, books, sends, submits, posts or deletes. CAPTCHAs and bot checks are never solved:
  the agent tells you.
- **Your switch**: `/laptop on` lets agents use it; `/laptop off` stops it at once (the tools refuse with
  "switched off by the owner" and nothing reaches your Mac; the agent asks you instead). Only you can switch
  it on; an agent may switch it off (`sudo ra-homeline --laptop-off`). It stays as you left it across deploys.
  `/laptop status`: the switch, whether your Mac's agent browser answers, today's page opens.
- **When agents use it**: only while it's on, and last, after plain fetch, the host browser and the home line (the `web-ladder`
  skill). Each site's working level is remembered (`site-ladder list` on the host) so the next task starts there.
- **Mac asleep or daemon stopped**: the agent says `Laptop browser offline` once and stops.
- **Limits**: 40 page opens an hour (12 per site), at a human pace; one conversation at a time.
- **Records**: every switch (`laptop-on`, `laptop-off`) and every session is in the activity log
  (`activity --source homeline`), every call in the traces (site name and result only). The Mac's log: `~/Library/Logs/remote-agent-agent-browser.log`.
- **Cost**: none (Tailscale's free plan, your Mac).

### One-time setup (after this change is deployed; on the Mac, from this checkout)

Needs the [browser home line](home-line.md) pairing (Tailscale on the Mac and the host). Google Chrome must be
in `/Applications`. Installation copies the launcher and daemon. On each start, the launcher checks
this checkout's `.venv/bin/python` against [`.python-version`](../../.python-version).
If you move the checkout, rerun `make dev` and
`make agent-browser-install` from its new location.

1. **Tailscale ACL**: also let the host reach the agent browser's port. Next to the home-line rule, add
   `"100.x.y.z:8788"` (the Mac's Tailscale address) to the `dst` list of the `tag:ra-host` rule.
2. **Pair again**: `make home-line-setup` (press Enter at the auth key prompt if the host already joined). It
   now also derives the agent browser's own token and writes its config to
   `~/Library/Application Support/remote-agent-agent-browser/config.json`.
3. **Start the daemon**: `make agent-browser-install` (a launchd agent that starts at login; Chrome itself starts
   only when an agent opens a page and quits after 15 idle minutes). macOS may ask whether Python may accept
   incoming connections: allow it. Check: `make agent-browser-status`.
4. **Switch it on**: `/laptop on` in Telegram (the host side is already enabled; the tools refuse until then).
   `/laptop status` should say `Mac agent browser: reachable`.
5. **Try it** (the checklist below). `/laptop off` when you're done, if you only want it now and then.

Remove: `/laptop off`, then `make agent-browser-uninstall` (`PURGE=1` also deletes the token and the agent's
Chrome profile); to drop the host side too, set `"enabled": false` in
`host/mcp/servers/laptop-browser/server.json`. `make agent-browser-reset` deletes only the profile (cookies, history).

### Updating the Mac daemon

From your `remote-agent` checkout on the Mac, run `git pull --ff-only origin main` on `main`, then
`make agent-browser-install` and `make agent-browser-status`. Check that launchd reports `running`.
The install reloads the daemon and keeps the existing pairing and Chrome profile.

### Trial checklist (not verified before you run it)

Nobody has tried yet whether a fresh agent profile on your IP gets past Zocdoc's DataDome.

1. `make agent-browser-status` on the Mac: `launchd state = running`, `chrome: … (found)`, `profile: … (signed
   out)`.
2. In Telegram: "open https://www.zocdoc.com and search dermatologist near 94040 with the laptop browser".
   Expect a page of doctors, or `Blocked by site: zocdoc.com showed a DataDome bot check`. A Chrome window
   opens on the Mac: leave it alone, or move it to another Space.
3. If DataDome blocks it: open zocdoc.com yourself once in that agent Chrome window (solve the check by hand
   if it shows one), then ask again. Tell the agent which happened.
4. One other site that blocked the host (e.g. a Reddit search), the same way.
5. Check the records: `activity --source homeline` on the host shows the session; `site-ladder list` shows
   `zocdoc.com: start at laptop` (or `owner` if it stayed blocked); the Mac's log shows `OPEN zocdoc.com -> ok`
   or `-> blocked`.
6. Put the Mac to sleep and ask again: the answer should say `Laptop browser offline` within a few seconds.
7. `/laptop off` and ask again: the agent should say the laptop browser is switched off and ask you, and the
   Mac's log shows no new line.
