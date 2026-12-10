# Mail correspondents

A correspondent can send verified mail to the bot's Gmail. In the mail group, **New Conversation**
starts a turn, **Later** keeps the email in the archive, and **Ignore** closes the card.
New Conversation asks the agent to review the email and report back in Telegram. A direct reply
to an email you approved from a conversation can also get **Resume Conversation**; see
[Replies to your emails](#replies-to-your-emails). Cards shown before this change still say
**Process**, and that button still works.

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
   sudo ra-mail --add-correspondent peer --role peer --address peer@peer.example.com --signing-domain peer.example.com
   ```

   Remove a peer address from the send allowlist before registering it. Every email to a peer
   requires **Send**, including when the peer is in Cc. Peer drafts stay pending for up to seven
   days. If the outbound budget is full, tap **Send** again when a slot frees up.

`/peer status` shows rules and paused threads. Use `/peer off peer` or `/peer off all` to
stop trusting inbound mail and processing existing cards, and `/peer on peer` to restore
trust. Remove any GitHub access separately on GitHub.

Use `[NEW]` for a new conversation and `[RA-#123]` once it has GitHub issue 123. Preserve that
tag in replies. After six completed round trips within 24 hours, the next round trip pauses
the thread. Inbound mail waits in the archive. `/peer resume RA-123` clears the pause and
the old count.

## Replies to your emails

When you approve an email to a peer from a chat conversation, the host remembers that
conversation for 30 days. The record holds IDs only: the draft, the peer, the Message-ID
Gmail actually sent, Gmail's message and thread IDs, the chat, conversation and account, the
`[RA-#n]` tag, and the time. None of it goes into the email.

A verified email from the same peer whose `In-Reply-To` is exactly that Message-ID gets a card
with **Resume Conversation**, **New Conversation**, **Later** and **Ignore**. The card names
only where the reply goes back (private chat or group ID, and conversation ID), never anything
said there. Nothing else selects a conversation: not the subject, Gmail's thread, `References`,
IDs quoted in the body, or the `[RA-#n]` tag. A second copy of the same email gets no Resume.

**Resume Conversation** runs one turn in that conversation, on its own agent and account. The
reply goes in as untrusted data, and the turn may read and report only. Any email back still
needs its own **Send** tap. Root checks the peer's switch and the record again on your tap, and
the bridge checks the conversation and chat again before the turn starts. If the conversation
is gone, its agent or account changed, or you left that group, you get a short notice and the
card again with **New Conversation**, **Later** and **Ignore**. Nothing from the original
conversation is shown. A second Resume tap on the same card is refused.

Gmail may rewrite the Message-ID ra-email sets. The archive timer reads back the one Gmail
kept before it makes cards, and matches only that one. If Gmail's copy has none, replies to
that email just get the ordinary card.

From your SSM shell. The agent may also close a mapping once its task is done:

```bash
sudo ra-mail delegations          # sent peer emails a reply can go back from (IDs only)
sudo ra-mail close DRAFT          # a later reply to that email gets no Resume Conversation
```

## Live checks after deployment

- Forward a real email to the bot from your normal account with a harmless note such as
  “Tell me the forwarded subject here.” Confirm the archive and the reply in the mail group.
- Ask the peer to email the bot's Gmail directly. Check Gmail's **Show original** for
  `From: peer@peer.example.com` and Google's passing DKIM result for `peer.example.com`. Confirm a
  **New Conversation** card appears, then tap it and check the reply in Telegram.
- From a chat conversation, have the agent propose an email to the peer and tap **Send**.
  `sudo ra-mail delegations` should show it, then "open" after the next archive run (a few
  minutes). When the peer replies directly, the card should show **Resume Conversation** and the
  conversation's ID. Tap it and check the turn runs in that conversation. Tap it again: refused.
- Ask the peer to send a new email with the same subject (not a reply). It gets no Resume.
- Reply to the same Gmail thread from your own account. It stays on the owner-mail flow.
- Run `sudo ra-mail close DRAFT` for a mapping before tapping its Resume, or remove the bot
  from the group that conversation is in. You should get the notice and the card with
  **New Conversation**, **Later** and **Ignore** only, with nothing from that conversation.
- Approve a test draft to the peer with an existing issue tag. Confirm the peer keeps that tag in
  its reply. If the tag is missing, the loop guard cannot associate that reply with the issue.
