# User settings

The owner can change runtime preferences for the whole install. The registry in
`ra_common/user_settings.py` defines each setting's category, type, bounds or choices, default source,
risk and effective time. Add a domain with a `register({...})` block. Duplicate keys fail at load.
The host and the wake bot package the same file. Numeric bounds drive validation. Time zones
use the installed IANA database. The registry supplies defaults unless a descriptor key names
an install default.
The time zone uses an IANA name. `feed_private` and `feed_non_private` each take `on` (default) or `off`.
The platform adapter selects the switch for each owner conversation. The time header, [Feed](telegram.md#feed)
and [Open loops](open-loops.md) share one settings read per turn. If storage is unavailable, the Feed uses
its default. Both `/settings` and `sudo ra-settings show` show the switches and their sources.
A setting with a `never` text (`Setting.never`, e.g. expiry times for Open loops) also takes the value `never`,
stored as that string and shown as "never (<its text>)" (`limit_text()`).

- **User settings** are applied at runtime. The wake bot owns the state in `user-settings/` in the
  activity bucket. Writes compare the S3 ETag so a stale command or card cannot overwrite a newer change.
- **Instance switches** in root-owned `instance.json` control install capabilities such as channels
  and memory backup. `memory.timezone` remains part of the memory configuration.
- **Terraform defaults** seed unset user settings. The Terraform `timezone` also seeds host maintenance
  timers. Each EventBridge schedule keeps the zone saved when it was created.

The host role can read the settings prefix. The setting descriptor in SSM gives host readers the bucket
and defaults. The bridge reads once through its turn settings snapshot. The wake bot reads lazily per
invocation. Root tools read once per process and pass the resolved zone to app children that need it.
Offline readers, including trace writers, can use the snapshot in `/var/lib/remote-agent/timezone.json`.
Host install refreshes the snapshot.

## Agent requests

Only the [conversation list preferences](../setup/user-settings.md#recent-conversations) and the
[finished job count](../setup/user-settings.md#dev-jobs) declare `DIRECT`. The registry's risk field
controls both set and reset. Unknown policies fail closed.
Time zones affect schedules and quota windows. Feed and streaming
switches affect what appears in chats or prompts. Quotas, resources, costs, retention, board
context, compaction and handoff history all require a tap, including changes back to defaults.

1. Intake matches a whole owner message against `owner_request` and checks the current webhook
   credential. Replies, quotes, forwarded text, files and commands grant no agent authority.
   The bridge queue carries the exact key, value or reset marker, and owner message order for a match.
2. Before sending the prompt, the bridge records that request through `ra-turn begin owner_text`.
   Root checks the live provider process and its bridge parent. Only a matching request from
   that process tree gets the original order and current settings ETag in the signed request.
   Missing or ambiguous evidence leaves the approval path in place. Read-only turns stay blocked.
3. The bot verifies the signature. Both the request and the original message must be less than
   five minutes old for a direct change. The shared store checks the key's risk again,
   validates the value and compares both owner and proposal order. One conditional write saves
   or removes the override, records replay markers and invalidates any older card for that key. The tool reports
   success only on a matching save receipt.

Other signed proposals stage a change. A signed Apply or Discard button binds the proposal, action
and preview to the owner's private chat. Apply consumes the proposal in the same conditional write
that updates the setting. The adapter checks the owner on commands and taps. Settings events record
the setting name, outcome and trace IDs without recording values.

A reset carries no replacement value. The bot resolves the current default and shows it on the
signed card. Apply checks it again and refuses a changed default. Removing the override lets
later defaults take effect even when the saved value matched the default at approval time.

Operational limits use the same registry and conditional settings write. Rolling counters stay
with their tools and keep their original windows. Schedule, follow-up, repo and GPU admission use
conditional leases in the settings prefix. Host approval proposals hold their existing
file lock while fencing admission with the settings ETag. A settings reduction reads the pending
count through a fixed SSM document on that host. The report contains a count and a request nonce.

The isolated model gateway reads its current billed-alias limits and `model_gateway_max_inflight` through a
read-only Unix socket.
The socket service runs as the agent user and reads the shared settings with the host role. The GPU
boot gets its cap from a parameter under its existing GPU-only SSM path. In-flight model requests
settle against their original ledger reservation. Active dev jobs and GPU boots retain their
admitted limit.
