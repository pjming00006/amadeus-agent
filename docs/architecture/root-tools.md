Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Root tools' shared code (ra_common)

`ra-email`, `ra-mail`, `ra-drive`, `ra-calendar`, `ra-app`, `ra-repo`, `ra-github`, `ra-gpu` and `ra-turn` run as root through sudo with `python3 -I`, so they
never import `host/lib` or anything else from the bundle or the agent's home. What they share lives in
`host/rootlib/ra_common/` (stdlib only), and nowhere else:

- `trace.py`: the action event of each run ([Tracing](tracing.md#tracing)).
- `files.py`: root-only files under `/srv/agent/secrets` (owner and mode checks, atomic writes), the sudo
  caller (`SUDO_UID`/`SUDO_GID`), dropping to it for good, owner-only commands, the audit log lines.
- `text.py`: hidden characters in untrusted text, one display-safe line, the "untrusted … data" block with a
  fresh tag (`untrusted_block`, `block_lines`: ra-calendar, ra-github), sizes.
- `approval.py`: requests the owner approves in Telegram (lock, rolling rate slot, request hash, preview hash,
  signed-tap check per signing domain, the chat config and the wake-bot Lambda invoke). The only copy: ra-email,
  ra-drive, ra-app, ra-calendar and ra-homeline check taps with it (each in its own signing domain:
  `ra-email-approval/v1`, `ra-drive-share/v1`, `ra-app-approval/v1`, `ra-calendar-event/v1`,
  `ra-homeline-open/v1`), and they and ra-repo call the Lambda through it. A bot that answers but doesn't take
  a payload is **Refused (exit 3)** in every tool; one that can't be reached is Failed (exit 1). A proposal
  either way leaves nothing pending. ra-email's `/sendas` taps keep their own check (another token shape).
  `tests/test_root_approval.py` fails if a tool grows its own copy again.
- `google.py`: Google OAuth setup (PKCE, loopback redirect, exact scope set with display-safe errors, reusing
  ra-email's client) for ra-email, ra-mail, ra-drive and ra-calendar, and HTTP without redirects (ra-calendar, ra-github;
  ra-drive, ra-email and ra-mail still have their own HTTP helpers).
- `history.py`: the read-only approval history (`--history [N]`, `--status ID` of ra-email, ra-drive, ra-app,
  ra-calendar; ra-repo folds activity events with it): reads the newest 8 MB of the tool's root-only log, folds
  its lines into one entry per request and keeps the outcome rules (a final outcome sticks; a refused tap only
  marks a waiting request). Each tool picks the fields. Times are the owner's zone, never UTC.
- `owner_tz.py`: the owner's time zone for root tools' output: the chat config's `timezone` (SSM `/<name>/chat`,
  read once per run with the instance role and short timeouts, like `approval.invoke_bot`). Host install also
  writes the zone alone to `/var/lib/remote-agent/timezone.json`. Trace writers, calendar, the home line,
  app runs and reports can use this file without AWS access. The gateway units can read this public
  file through their sandbox. The browser receives its zone in the home-line credential.
  `DEFAULT_TZ` applies when the configured and installed values are unavailable.
- `turn.py`: root's turn records ([Read-only turns](dev-jobs.md#read-only-turns)): `ra-turn begin` writes them (only from
  the chat bridge's main process), `kind_of()` / `refuse_side_effect()` read them (the root tools as root;
  `agent-dev`, `agent-tasks` and the bridge through `lib/tracing/turn_record.py`, as the agent).
- `signed.py`: root-signed `agent-tasks` requests and dev jobs (`ra-turn sign|check`): what a turn may ask for,
  enforced where the agent can't skip it ([Read-only turns](dev-jobs.md#read-only-turns), "Signed requests").
- `activity.py` + `activity_event.py`: the [activity log](activity-log.md#activity-log)'s host writer (`record()`,
  `from_audit()` from each tool's `log_event`, a `record` entry point for ra-sleep and agentctl), its reader and
  its schema (`activity_event.py` is byte-identical with the wake-bot Lambda's copy).
- `sandbox_net.py` + `sandbox_relay.py`: not kept in `host/rootlib`. `agentctl install` copies them from
  `host/lib` (the one source; `ra-sandbox` and the browser use the same files) into the package, where the
  loader checks them like the rest. ra-app's `egress` proxy and the relay inside its runs (see
  [Apps with secrets](ra-app.md#apps-with-secrets-ra-app)).

How root gets it:

- **Install.** `agentctl install` copies the package to `/usr/local/lib/remote-agent/ra_common` (root:root,
  dirs 0755, files 0644) before it copies the tools to `/usr/local/bin`. A new copy is staged next to the old
  one and swapped in with one `renameat2(RENAME_EXCHANGE)`, so a tool never sees a missing or half-copied
  package.
- **Load.** Each tool starts with the same small loader block (`tests/test_rootlib.py` keeps them equal). Before
  importing, it checks `/usr/local/lib/remote-agent`, every directory above it up to `/`, and everything in the
  package: owned by root, not a symlink, not group/other-writable (the same rules as the secrets files), and
  only regular files and directories. Then it puts that one fixed path first on `sys.path`. If a check fails, the
  tool stops with exit 1 and says what's wrong. No environment variable changes the path, and `-I` ignores
  `PYTHONPATH`.
- **Trust.** This doesn't move the trust boundary: whoever can write `/usr/local/lib` as root can already
  replace `/usr/local/bin/ra-*`.
- **Tests and the laptop.** Tests (`tests/support.py`) and the laptop scripts that load a tool
  (`scripts/email-approval-key.sh`, `scripts/app-secret.sh`) import the repo's `host/rootlib` copy first. The
  loader then uses the module that's already imported and checks nothing. Under sudo nothing can be imported
  before the tool runs.
