## Group conversation card

1. Add the bot as a regular member. Then make it an administrator and grant **Pin Messages**.
2. The bridge pins a **Current conversation** card silently. In an existing group, interact with the bot
   as the owner or send `/overview on` to set it up.
3. Tap **Conversations** to see up to five recent dialogues in this group and select one. Tap **Usage**
   for the current agent and account's quota and reset times. **Back** returns to the main card.

Everyone in the group can read the card and its open menu. Only the owner can use its buttons or
change the pin setting. `/overview off` unpins the card in this group. `/usage` in a group also shows
only its current agent and account.

If someone unpins the card, send `/overview on` to pin the same message again. Other pins stay in place.

The card stays on screen while the host sleeps, with the quota snapshot's check time. Membership
updates wait in the chat queue for up to one day. In a sleeping group, send `/wake`, or send a
regular message that already wakes the host. Then tap again. If the queue expired, your next bot
interaction checks the group again. Card refreshes never wake the host.

If `/overview` reports **delivery unconfirmed**, check the group for a **Conversation card** placeholder.
Delete it if it appeared, then send `/overview off` and `/overview on` to retry.

### Post-deploy smoke check

- Send `/status` in private to trigger the webhook subscription check. Wait for the host bridge to be up.
- In a test group, add the bot as a regular member. Confirm it creates no card. Promote it with
  **Pin Messages** and confirm one silent pin appears. Keep an existing unrelated pin in the group.
- Unpin the card, leaving the other pin in place. Send `/overview on` and check that the same
  message is pinned again alongside the other pin.
- Send an ordinary group message and verify the agent replies. Send `/new`, start a second dialogue with
  a different topic, and wait for its reply.
- Open **Conversations** and **Usage**, then use **Back** from each. Open **Conversations** again and
  select the first dialogue. Confirm the same card now shows the first dialogue as current. Try a menu
  tap as a different group member and confirm it is refused.
- Run `/chats` and tap the original numbered button for the second dialogue. Confirm the card now
  shows the second dialogue as current. Check that the private overview still shows its original sections.
- Send `/overview off` and confirm the card is unpinned and the other pin stays in place.
