# User settings

- Send `/settings` to see your time zone and whether it comes from a stored choice or the Terraform default.
- Send `/settings set timezone Asia/Tokyo` to change it. Use an IANA name such as `Europe/Paris`.
- If the agent proposes a change, tap **Apply** or **Discard** in the private chat.

Once confirmed, the new zone applies to the next turn, host tools and newly created reminders. Existing
schedules keep their original zone. Set `timezone` in `terraform.tfvars` to choose the install default.

On the host, `sudo ra-settings show` reads the setting and `sudo ra-settings propose timezone Asia/Tokyo`
asks for your approval. Proposals use the shared approval key. If the install has no key yet, run
`make email-approval-key` from the repo on your laptop once.
