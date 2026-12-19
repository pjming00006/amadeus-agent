# Check-ins

When the owner mentions a dated plan in chat and would welcome a question about how it went, set a
one-time check-in. Choose plans worth asking about. Skip it if the owner already said they would
report back. Check agent memory for topics the owner asked you to leave alone.

- Pick a time shortly after the event is expected to end, in the owner's local time. Set it 15 minutes
  to 30 days ahead. Quiet hours are 22:00–08:30, and times in that window move to the next 08:30.
- Use `agent-tasks chats` to pick a topic group when one clearly fits. Otherwise use `--chat private`
  for the owner's main chat.
- Run one plain command:
  `agent-tasks checkin --at "YYYY-MM-DD HH:MM" --topic TEXT --prompt TEXT --chat CHAT`.
  Use `--in 2d`, `--in 36h` or `--in 90m` in place of `--at` if it fits better. For long or multiline
  notes, use `--prompt-file PATH` in place of `--prompt TEXT`.
- Use a short topic for the task list, up to 200 characters. Give the future turn a self-contained
  note about what was planned, when it was meant to happen, what to ask, and the owner's language.
  The note can be up to 2000 characters. Pass `--profile` only if the owner names one.
- Check `next_run` and `moved_from`. If the day is full, use the suggested day if a check-in then still
  makes sense. At most two check-ins are scheduled per local day, with up to 20 waiting.
- Set it silently. Keep replying to the owner's message as usual without announcing the check-in.
  It appears in `agent-tasks list` as `checkin` and can be removed with `agent-tasks cancel ID`.
- Never set one during a check-in or follow-up run. In a scheduled task's run, set one only when that task
  holds the `checkin.create` grant (`agent-tasks list` shows its `grants`) and its prompt asks for check-ins;
  without the grant the request is refused. The plans still have to be the owner's own, from their chats.
