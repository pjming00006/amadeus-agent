# User settings

The owner can change runtime preferences for the whole install. The registry in
`ra_common/user_settings.py` defines each setting's type, validation, default source and approval risk.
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

The Telegram adapter checks the owner on commands and taps. A root-signed proposal only stages a change.
A signed Apply or Discard button binds the proposal, action and preview to the owner's private chat.
Apply consumes the proposal in the same conditional write that updates the setting. Settings events
record the setting name, outcome and trace IDs in activity without recording the values.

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
