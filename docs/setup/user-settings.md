# User settings

- Send `/settings` to see your time zone and whether it comes from a stored choice or the Terraform default.
- Send `/settings set timezone Asia/Tokyo` to change it. Use an IANA name such as `Europe/Paris`.
- If the agent proposes a change, tap **Apply** or **Discard** in the private chat.

Once confirmed, the new zone applies to the next turn, host tools and newly created reminders. Existing
schedules keep their original zone. Set `timezone` in `terraform.tfvars` to choose the install default.

On the host, `sudo ra-settings show` reads the setting and `sudo ra-settings propose timezone Asia/Tokyo`
asks for your approval. Proposals use the shared approval key. If the install has no key yet, run
`make email-approval-key` from the repo on your laptop once.

## Operational limits

- Send `/settings limits` or run `sudo ra-settings show limits` on the host. Each quota shows its
  scope, counting window and source. System ceilings are read-only.
- Send `/settings set tasks_max 30` to edit a quota. Use the key shown under its value.
- The agent can run `sudo ra-settings propose tasks_max 30`. Apply the signed card to make the change.

`chat_compact_at_tokens` (default 200,000) is where a chat conversation compacts its context, at most 2/3 of the
model's window. It applies from the next chat turn. See [Chat compaction](../architecture/chat-compaction.md).

A tighter limit is refused when existing commitments exceed it. For example, four live schedules
prevent lowering the task quota to three. Apply checks again in case more work was accepted after
the card was posted. Recent usage remains in its original window. Running dev jobs and GPU boots
keep the limits they started with.

The GPU setup command publishes a local `DAILY_CAP_HOURS` override, including zero to disable the cap, as the
install default. A saved Settings value takes precedence for later starts. If the GPU box cannot read its
boot cap, its local idle and runtime checks still run.
