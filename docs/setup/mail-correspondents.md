# Mail correspondents

A correspondent can send verified mail to the bot's Gmail. In the mail group, **Process**
starts a turn, **Later** keeps the email in the archive, and **Ignore** closes the card.
Process asks the agent to review the email and report back in Telegram.

## Set up a correspondent

1. Complete [Gmail setup](mail.md#reading-forwarded-email-ra-mail) and
   [Telegram email approvals](email.md#email-to-anyone-else-you-approve-in-telegram).
2. In a group with just you and the bot, send `/mailchat here`. Use `/mailchat status` to check
   the setting or `/mailchat off` to move mail to your private chat. The private chat is also
   the fallback when the bot cannot use the group.
3. From your SSM shell, register the same owner address you already use for forwards. Until
   you add an explicit owner, the first address on the send allowlist still identifies you.

   ```bash
   sudo ra-mail --add-correspondent owner --role owner --address you@example.com
   ```

4. Add a peer by exact address and required DKIM signing domain. The peer template defaults to
   a card, 20 inbound cards and 20 outbound sends per 24 hours, and the issue ID loop guard.
   Use another name and mailbox to add another peer.

   ```bash
   sudo ra-mail --add-correspondent muse --role peer --address owner@muse.example --signing-domain secretary.example
   ```

   Remove a peer address from the send allowlist before registering it. Every email to a peer
   requires **Send**, including when the peer is in Cc. Peer drafts stay pending for up to seven
   days. If the outbound budget is full, tap **Send** again when a slot frees up.

`/peer status` shows rules and paused threads. Use `/peer off muse` or `/peer off all` to
stop trusting inbound mail and processing existing cards, and `/peer on muse` to restore
trust. Remove any GitHub access separately on GitHub.

Use `[NEW]` for a new conversation and `[RA-#123]` once it has GitHub issue 123. Preserve that
tag in replies. After six completed round trips within 24 hours, the next round trip pauses
the thread. Inbound mail waits in the archive. `/peer resume RA-123` clears the pause and
the old count.

## Live checks after deployment

- Forward a real email to the bot from your normal account with a harmless note such as
  “Tell me the forwarded subject here.” Confirm the archive and the reply in the mail group.
- Ask Muse to email the bot's Gmail directly. Check Gmail's **Show original** for
  `From: owner@muse.example` and Google's passing DKIM result for `secretary.example`. Confirm a
  **Process** card appears, then tap it and check the reply in Telegram.
- Approve a test draft to Muse with an existing issue tag. Confirm Muse keeps that tag in
  its reply. If the tag is missing, the loop guard cannot associate that reply with the issue.
