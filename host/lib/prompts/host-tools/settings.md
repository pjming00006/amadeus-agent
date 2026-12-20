# User settings

- `sudo ra-settings show` shows the time zone, Feed switches and their sources.
- `sudo ra-settings propose feed_non_private off` asks to turn off the Feed in non-private chats.
  Use `feed_private` for private chats. Both take `on` (default) or `off`.
- `sudo ra-settings propose timezone Asia/Tokyo` asks the owner to approve a new time zone.
- Tell the owner the change is waiting for their tap. It applies to future turns and new tasks after approval.
- `sudo ra-settings propose telegram_streaming off` asks to hide live progress and Stop across Telegram
  chats and profiles. Use `on` to restore them.
- `sudo ra-settings show limits` shows the editable quotas and the read-only ceilings.
- `sudo ra-settings propose SETTING VALUE` proposes a quota change using a key from that view.
