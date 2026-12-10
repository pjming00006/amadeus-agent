# User settings

The owner can change runtime preferences for the whole install. The registry in
`ra_common/user_settings.py` defines each setting's type, validation, default source and approval risk.
The first setting is `timezone`, an IANA time zone.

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
