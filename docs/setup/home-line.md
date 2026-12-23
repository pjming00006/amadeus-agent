Part of the setup and usage guides. Index: [README](../../README.md).

## Browser home line

Many sites block this host's AWS address (Reddit: "blocked by network security"). The home line lets the
browser MCP server retry such a page **once** through a small proxy on your Mac, over Tailscale, so the site
sees your home IP. Direct is always tried first; only a page that came back blocked is retried; never for
logins, forms, typing or buying. Off by default. How it works and its limits:
[docs/MCP.md, Home line](../MCP.md#home-line-optional).

- **Budget**: at most 2 home-line pages per conversation (chat turn or Remote Control session) and 5 per day.
  Beyond that you get `🏠 Open this page via the home line?` in Telegram (Approve / Discard, 1 hour); an
  approved URL opens once and doesn't count against the automatic ones. The agent always tells you when it
  used the home line; every use is in the activity log (`activity --source homeline`).
- **Switch**: `/homeline on`, `/homeline off`, `/homeline status` in Telegram. It stays as set across deploys
  and restarts (a rebuilt host starts off). Quitting Tailscale or `make home-proxy-uninstall` on the Mac also
  turns it off: the host then fails fast (1.5 s) and uses only its AWS address.
- **Only the browser**: each MCP server runs as its own user, none of them can reach your tailnet, and only
  the browser gets the Mac's address and token; its local relay to the Mac takes a new password for every page.
- **Not into your home**: the Mac's proxy refuses your LAN, your home's public IPv4 (it asks
  `checkip.amazonaws.com` at each session, cached 10 minutes) and your home's IPv6 prefixes (router, NAS, the
  Mac), and the browser drops a page that redirected to another site. After updating this checkout, run
  `make home-proxy-install` on the Mac again so it runs the new proxy.
- **Cost**: none beyond Tailscale's free Personal plan.

### One-time setup (after this change is deployed; on the Mac, from this checkout)

1. **Tailscale on the Mac**: install the Tailscale app (Mac App Store or tailscale.com/download), sign in,
   keep it connected. `tailscale ip -4` (or the menu bar icon) shows the Mac's `100.x.y.z` address.
2. **Tailscale ACL** (admin console → Access controls): let the host reach only the Mac's proxy port, and
   nothing reach the host. Merge into your policy (keep your own rules; if it still has the default
   allow-all rule, replace that with rules for your own devices, e.g. `autogroup:member` →
   `autogroup:self:*`, so `tag:ra-host` isn't a destination anywhere):
   ```json
   "tagOwners": {"tag:ra-host": ["autogroup:admin"]},
   "acls": [
     {"action": "accept", "src": ["tag:ra-host"], "dst": ["100.x.y.z:8787"]}
   ]
   ```
   (`100.x.y.z` = the Mac's Tailscale address.) The host also runs with `--shields-up` (no inbound at all).
3. **Auth key** (admin console → Settings → Keys → Generate auth key): one-off (not reusable), not ephemeral,
   pre-approved, tag `tag:ra-host`. Tagged devices don't expire.
4. **Pair the host**: `make home-line-setup` (asks for the auth key, hidden). It agrees on a key with root on
   the host over SSM (Diffie-Hellman: the key and the proxy token never cross in the clear, and nothing goes
   into SSM Parameter Store, which the agent could read), stores them root-only in
   `/srv/agent/secrets/home-line/`, installs Tailscale on the host (its apt repo, keyring sha256-pinned), joins
   your tailnet, deletes the used auth key, gives the browser its config and writes the Mac proxy's config.
   Rerun it to re-pair (e.g. a new Mac address); press Enter at the key prompt if the host already joined.
5. **Start the proxy**: `make home-proxy-install` (a launchd agent that starts at login, from
   `~/Library/Application Support/remote-agent-home-proxy`; macOS may ask once whether Python may accept
   incoming connections: allow it). `make home-proxy-status` shows it; its log is
   `~/Library/Logs/remote-agent-home-proxy.log`. Installation copies the launcher and proxy.
   On each start, the launcher checks this checkout's `.venv/bin/python` against
   [`.python-version`](../../.python-version). If you move the checkout, rerun `make dev` and
   `make home-proxy-install` from its new location.
6. **Switch on**: `/homeline on` in Telegram, then `/homeline status` (`Mac proxy: reachable`).
7. **Check**: ask the agent "open https://www.reddit.com/search/?q=backpacking+tent with the browser". The
   answer should say it used the home line; `activity --source homeline` on the host and the Mac's log show
   the use. With the Mac asleep, the same request says `Home line offline` within a couple of seconds.

Remove: `/homeline off`, `make home-proxy-uninstall` (`PURGE=1` also deletes the token), and remove the host
from the tailnet in the admin console.
