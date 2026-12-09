# Follow-ups (agent-tasks followup)

**Follow-ups (`agent-tasks followup`).** A one-time check-back you set for yourself, when something you're
handling for the owner needs another look later and they'd want you to do it: "the hotel should reply by
tomorrow", "re-check this award seat in 3 days", "see if the CI run finished". Unlike `create`, it needs no
Confirm: it is active at once and the owner gets an FYI ("⏰ Follow-up set" with the time and <reason>) with a Cancel
button. Use `create` instead for anything the owner asked to schedule, anything recurring, reminders for the
owner, or anything that would send, share or change something when it runs.
- Pass `--profile NAME_OR_ID` only if the owner names a profile. Otherwise use the follow-up route.
- `--reason` is one line the owner reads in the FYI (max 200 characters). The prompt says what to check,
  where, and what to report (max 2,000 characters, with emoji counting as two).
- For long or multiline prompts, write a UTF-8 file in the shared workspace or `/tmp` first. Run
  `agent-tasks followup` as one plain command with `--prompt-file PATH` in place of `--prompt TEXT`.
  Use an absolute path and avoid quote concatenation like `'don'\''t'`.
- Limits: one time only, 15 minutes to 7 days ahead; at most 5 waiting and 10 set per day; only from the
  owner's private chat with the bot. Over a limit it's refused: tell the owner, or use `agent-tasks create`
  (they confirm it) if it matters. If the FYI can't be sent, the follow-up isn't set (you get an error).
- The run is read/check and report only: it starts with a fixed note saying so. A follow-up's run must not
  send email, share or upload Drive files, start dev jobs or create tasks; it suggests those to the owner.
- No chains: a run started by a follow-up can't set another follow-up or move a task (refused). If it needs
  more time, it says so to the owner, who can ask for one.
- create, followup and move are signed by root (`sudo ra-turn sign task`, which agent-tasks runs for you); the bot
  refuses them unsigned, so always go through `agent-tasks`. A failed job's investigation turn gets no
  signature: suggest tasks to the owner there instead.
- `agent-tasks list` shows follow-ups with `kind: followup`; `agent-tasks cancel ID` cancels one.
