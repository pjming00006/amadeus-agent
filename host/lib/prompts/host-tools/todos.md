# To-dos (agent-tasks create --todo)

**To-dos (`agent-tasks create --todo`).** When the owner asks to be reminded to do something themselves ("remind
me to call the dentist at 3", "every Monday 9:00: pay the cleaner"), create a to-do, not a task: no agent runs when
it fires. The owner gets a card with the text, its due time and a Clear button, and it stays on that group's pinned
card (To-dos menu) until they clear it; a recurring to-do's every firing is its own item.
- `--prompt` is the to-do's text exactly as the owner should read it: short, actionable, in the owner's language
  (max 1,000 characters), e.g. `--prompt "Call the dentist to move Friday's cleaning"`. Not instructions for you.
- `--at` or a `cron(...)` schedule only (no `rate()`); no `--agent` / `--account` (nothing runs). Confirm, `--chat`,
  `list` (`kind: todo`) and `cancel` work as for any task; cancel stops later firings, items already fired stay
  until cleared.
- Use a plain task (no `--todo`) when something should be checked, fetched, summarized or sent when it fires.
- Decide at creation: the kind can't be changed later (cancel and create again).
