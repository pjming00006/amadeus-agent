Part of the setup and usage guides. Index: [README](../../README.md).

### Scheduled tasks

Ask the bot in plain words, e.g. *"every weekday at 9 summarize new commits in the project, until
Christmas"* or *"tomorrow at 6pm check whether CI passed"*. The agent turns that into a schedule, and you get
a message with the parsed schedule and **Confirm / Cancel** buttons. Nothing runs until you tap Confirm.
You can also ask *"what's scheduled?"* or *"cancel the commit summary"*.

When a task is due, EventBridge Scheduler wakes the host if needed, the task's agent runs the prompt in a
fresh conversation, and the result arrives as **⏰ ID · summary**.

- **Profile:** a task starts on its pin, its kind default or the global chain. If a profile is named in the
  request, the agent can pin it with `--profile NAME_OR_ID`. See [routing](routing.md) for fallback.
  Telegram task cards keep the name recorded when the pin was proposed. Older pins may show their ID.
  `agent-tasks list` shows the current name.
- **Times** use your [current time zone](user-settings.md) when the task is created. The Confirm message shows the next run
  in plain local time, e.g. *Next run: Tue Nov 24 20:30 PST (in 1h 2m)*, and warns with ⚠️ when a one-time task's summary says
  "today"/"tonight"/"tomorrow" but the time is on another day. Check that line before tapping Confirm.

| Command | Does |
|---|---|
| `/tasks` | lists tasks (active or pending confirmation) |
| `/cancel ID` | deletes a task |
| `/at in 2h: PROMPT` | one-time task; also `/at tomorrow 18:00: …`, `/at 2026-12-01 09:00: …` |
| `/every weekday 09:00 until 2026-12-31: PROMPT` | recurring; also `day`, `weekend`, `mon,thu`, `hourly`, `6h` |

`/at` and `/every` are handled by the Lambda alone (no agent, active right away), so they work even when
the host is broken. They use the task routing default at run time. Set the zone for new tasks with
`/settings set timezone IANA_NAME`. Existing tasks keep their saved zone.
Limits: 20 tasks, 15 minutes between runs. When a task wakes the host and nothing else happens, the host stops again `task_idle_stop_minutes`
(10) after it instead of `idle_stop_minutes` (see "Waking from your phone"), so a daily task costs about
$0.30/month (about $1.35 with `task_idle_stop_minutes = 0`).

Any agent with a `provider_chat` adapter can run tasks, and any that can run shell commands can create
them (it gets the `agent-tasks` instructions through `RA_INSTRUCTIONS`).

**Topic groups.** Besides the private chat you can use groups with just you and the bot, one per topic (learning,
reminders, maintenance reports, dev). Each agent turn knows which chat it's in (a `[Chat: private]` or
`[Chat: group (untrusted title) "<title>"]` line), and `agent-tasks chats` lists the chats the bot knows with how many tasks deliver
to each. A group that Telegram upgraded to a supergroup (it gets a new id) is listed once, under its new id, with
the old one as "was"; its tasks move to the new id on their own. If another group fits a task better (a reminder asked for in the dev group, say), or you name one, the
agent creates it there with `agent-tasks create … --chat "Reminders"`: the **⏰ New task: confirm?** card arrives in
that group, not where you asked, and only your Confirm there switches it on (the chat you asked in gets a one-line
"Confirm card sent to "Reminders""). The bot must already be in that group; say "here is fine" to keep a task where
you are. To move a task, ask for it in the chat it should move to: the agent runs `agent-tasks move ID`, you get
**⏰ Move task here?** with Confirm / Cancel in that chat, and only your Confirm moves it. The agent can't name
another chat.

Emoji reactions in a group reach the agent (as context for that group's next turn) only if the bot is an
**administrator** of the group: Telegram sends reaction updates to group bots only then. Make it an admin once per
group (group settings → Administrators → add the bot; no rights need to be ticked). Your private chat needs nothing.

**To-dos.** For something you must do yourself (*"remind me at 3 to call the dentist"*, *"every Monday 9:00: pay
the cleaner"*) the agent creates a to-do (`agent-tasks create --todo`): **⏰ New to-do: confirm?**, then at the time a
**⏰ To-do** card with the text, its due time and **Clear**. No agent runs for it. It stays on that group's pinned card
under **To-dos** until you tap **Clear** there or on the card; a recurring to-do's every firing is its own item.
See [Group conversation card](group-cards.md#to-dos).

**Follow-ups.** The agent can also set itself a one-time check-back (*"I'll check tomorrow whether the hotel
replied"*) with `agent-tasks followup`. These need no Confirm: you get **⏰ Follow-up set** (Next run: Wed Nov 25
09:00 PST (in 14h 32m), Reason: ...) with a **Cancel** button. The card and result go to the current chat
by default. Use `--chat` to pick another group you're in or use `--chat private`.
Follow-ups run once, 15 minutes to 7 days ahead, with at most 5 waiting and 10 set per day. A run can
read, check and report. It can suggest email, Drive shares, dev jobs or new tasks, and it can't set
another follow-up.
Over a limit the agent falls back to a normal task you confirm. Follow-ups show in `/tasks` as
"Follow-up: …"; `/cancel ID` works too.

**NO_UPDATE.** A scheduled run (follow-up or task) whose whole reply is `NO_UPDATE` sends nothing (the
bridge logs it), so "tell me only if something changed" stays quiet. Follow-ups are told to use it; for a
task, ask for it in plain words (*"…only message me if the price dropped"*).

**Failure emails.** When a scheduled task or follow-up doesn't succeed (any **❌ Not run**: agent not
available, usage limit with no fallback, fallback limited too; or the agent couldn't start, timed out, or
returned an error such as a logged-out account), you also get an email after the Telegram message:
*[remote-agent] ❌ Task t1a2b failed: Daily digest*, one `Label: value` line each for Task, Summary, Kind,
Schedule (raw + plain words + time zone), Scheduled for, Started, Agent, Account, Fallback, Reason, Next run,
Trace ID and Host. No prompt or reply text. At most one email per task per hour and five a day (the rest are
counted in the weekly report); the Telegram message always goes out, even when email fails. Needs
[Email (Gmail)](email.md#email-gmail) set up; it goes to the first allowlisted address.

**Weekly report.** Mondays at 08:00 in the owner's time zone (or at the next boot, after 10 minutes of uptime,
if the host was stopped) `remote-agent-task-report.timer` emails *Scheduled tasks weekly: all OK* or
*⚠️ N issue(s)*: for last Monday–Sunday, one block per task (issues first) with its schedule, profile,
`expected 7 · ok 6 · failed 1 · missing 0` and the date and reason of each run that failed or never happened.
It's plain Python over the trace files and `agent-tasks list` (no agent turn). Preview it any time:
`python3 /opt/remote-agent/lib/tracing/task_report.py --dry-run --no-wait` (as the agent user), or send it now with
`sudo systemctl start remote-agent-task-report.service`. Logs: `journalctl -u remote-agent-task-report`.

#### Execution settings

Ask the agent to set a preferred reasoning effort or a shorter timeout when creating a scheduled task.
To update an active task, ask for the change by task ID. The bot sends a card to your private chat
with the current and proposed values. Tap **Confirm** to apply them to future firings.
The task keeps its schedule and delivery chat.

- **Reasoning effort** → Codex accepts low, medium, high, xhigh, max and ultra. Claude Code accepts the
  levels its selected model reports, up to max. The result shows the CLI override. A model's internal
  reasoning effort may be unknown. The gateway currently skips this preference.
- **Timeout** → seconds. The bridge enforces the requested timeout up to the lower of its own
  limit and the provider's known limit.
- **Require reasoning control** → eligible destinations must expose a per-invocation reasoning effort control.

Use `/tasks` to see saved preferences. Ask the agent for the task's recent execution settings and outcomes,
including silent runs. On the host, use `agent-tasks results ID`.
