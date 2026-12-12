"""ra_common: code shared by the root-owned ra-* tools (ra-email, ra-mail, ra-drive, ra-calendar,
ra-app, ra-repo, ra-github, ra-turn, ra-gpu).

They run as root through sudo with `python3 -I`, so they never import host/lib. `agentctl install` copies
this package to /usr/local/lib/remote-agent/ra_common (root:root, dirs 0755, files 0644) before it
installs the tools; each tool imports it only after checking that path (the "shared root library" block
at the top of every tool). Stdlib only (approval.aws, for invoke_bot/chat_config, imports the system boto3
lazily). Modules:
  trace   the metadata-only action event every run writes (docs/ARCHITECTURE.md "Tracing")
  files   root-only files under the secrets dir, the sudo caller's identity, dropping to it, the audit log
  text    hidden characters in untrusted text, the untrusted-data block, sizes for people
  approval  requests the owner approves in Telegram: lock, rate slot, signed tap check, Lambda invoke
  google  Google OAuth setup (PKCE, exact scopes) and HTTP without redirects
  history the read-only approval history (--history) folded from a tool's audit log
  activity  the owner's activity log: record() for every root tool, its reader (`activity`, ra-repo --history)
  activity_event  its schema (byte-identical with the wake-bot Lambda's src/activity_event.py)
  owner_tz  the owner's runtime time zone and installed offline fallback
  user_settings  owner-level registry and shared S3 storage
  sealed  laptop-to-root secrets over SSM: Diffie-Hellman + an HMAC keystream (ra-homeline --setup)
  turn    which bridge turn a process is (recorded by ra-turn, read from /proc): read-only turns refuse side effects
  signed  root-signed agent-tasks requests and dev jobs (ra-turn sign/check): what a turn may ask for, enforced
  sent_ids  Gmail ids of the bot's own sends: ra-email records them, ra-mail skips exactly those (not incoming)
Installed next to them, not kept here: sandbox_net (host/lib/sandbox_net.py, ra-app's egress proxy) and
sandbox_relay (host/lib/sandbox_relay.py, run inside an egress run's sandbox); agentctl install copies both
from host/lib, the one source ra-sandbox and the browser use too.
"""


EMAIL_QUOTA_FOOTER = "❌ Email not sent · "


class Refused(Exception):
    """A policy refusal (allowlist, limits, bad input): exit 3, nothing done."""


class Failed(Exception):
    """Setup, file or API trouble: exit 1."""
