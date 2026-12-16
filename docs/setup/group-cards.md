## Group conversation card

1. Add the bot as a regular member. Then make it an administrator and grant **Pin Messages**.
2. The bridge pins a **Current conversation** card silently. In an existing group, interact with the bot
   as the owner or send `/overview on` to set it up.
3. Tap **Conversations** to see up to five recent dialogues in this group and select one. Tap **Usage**
   for the current agent and account's quota and reset times. **Back** returns to the main card.

### To-dos

A fired to-do (see [Scheduled tasks](scheduled-tasks.md)) shows as **To-dos: N open** on the card. Tap **To-dos**
for the list (5 per page), then an item for its text and due time. **Clear** removes it from the card and marks its
**⏰ To-do** message `✅ Cleared`. **Resend** posts its card again (with **Clear**) if the message is gone. Either
one, once it works, returns the card to its main view; a Resend that fails keeps the to-do open for another tap. The
card's own **Clear** works the same; a tap while the host sleeps waits and starts the host. A recurring to-do lists
each firing separately; clearing one doesn't stop the next. Uncleared to-dos never expire.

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
- To-dos: ask the agent in the group for a to-do a few minutes ahead, tap **Confirm**, and wait for the
  **⏰ To-do** card. Check the pinned card shows **To-dos: 1 open**. Tap **Clear** on the to-do card: it gets
  `✅ Cleared` and leaves the pinned card. Make a second one; when it fires, open **To-dos**, tap it, tap
  **Resend** (a new card with **Clear** arrives and the pinned card returns to its main view), then open the to-do
  again and tap **Clear** in the menu: both cards get `✅ Cleared` and the card returns to its main view. Tap
  the old **Clear** again and confirm nothing changes.
- Send `/overview off` and confirm the card is unpinned and the other pin stays in place.
