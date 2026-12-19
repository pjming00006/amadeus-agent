# Check-ins

When you mention a dated plan in chat, the agent can ask how it went. It sets the check-in quietly.
Reply to the question to continue that conversation.

Open `/tasks` to see waiting check-ins and use `/cancel ID` to remove one.
`agent-tasks list` and `agent-tasks cancel ID` do the same from the host.

Check-ins run once, 15 minutes to 30 days ahead. The scheduler moves times from 22:00 through
08:29 to the next 08:30 in your time zone. Up to two check-ins can run per local day, with up to
20 waiting.

The agent chooses a topic group when one fits, or your private chat. A manual
`agent-tasks checkin --in 20m --topic "Dentist" --prompt "Ask how the dentist visit went."`
delivers to the current chat by default. Add `--chat` to choose another chat from
`agent-tasks chats`. The check-in uses the `checkin` route, which starts at the top of the global
chain by default and falls back down it.

Scheduled task runs can't set check-ins unless you asked for it when the task was made: ask the agent
for a recurring task "that may set check-ins". Its Confirm card shows `Grants: checkin.create`, and the
grant counts only after you tap Confirm.
