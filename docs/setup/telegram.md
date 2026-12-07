Part of the setup and usage guides. Index: [README](../../README.md).

### Telegram bot (one-time)

1. In Telegram, message **@BotFather** → `/newbot` → pick a name and a username ending in `bot`.
   It replies with a token. Optionally `/setjoingroups` → Disable, so nobody can add it to groups.
2. On your laptop: `make apply` (creates the Lambda), then `make telegram-setup` and paste the token
   (hidden input). It stores the token in SSM, registers the webhook and the command menu (`/wake /status /sleep /bill …`).
3. Open the bot in Telegram and send `/status`. It answers **Not authorized. Your Telegram user ID is N**.
4. Put that in `terraform.tfvars`: `telegram_user_ids = ["N"]`, then `make apply`.
5. Send `/wake`. It replies *Starting…*, then *is up* with your `wake_open_url` link about a minute later.

Anyone can find a bot and message it, but only IDs on the allowlist can do anything; others just get the
"not authorized" reply. Telegram signs each webhook call with the secret from step 2, so the Function URL
ignores requests that don't come from Telegram.

If the token leaks: BotFather → `/revoke`, then `make telegram-setup FLAGS=--new-token`.

### Chatting from Telegram

The same bot is also a chat window. Any text that isn't a command goes to the agent on the host, and the
answer comes back as a reply. If the host is asleep, the message waits in a
queue, the host wakes, and the answer arrives a minute or two later.

| Send | Does |
|---|---|
| any text | continues the current conversation with the current agent |
| a reply to an older message | continues **that message's conversation** (see [Conversations](#conversations-reply-to-switch-and-the-idle-notice)) |
| `/new` | starts a fresh conversation (same agent) right away: an unfinished reply is stopped and messages still waiting for it are dropped; the old conversation stays reachable by replying to its messages |
| `/new <message>` | starts a fresh conversation and sends the message in one go |
| `/new <agent> [message]` | same, with another agent, e.g. `/new codex fix the tests` |
| `/new deepseek flash\|pro [message]` | a DeepSeek conversation on that model, for this conversation only (other chats and `agent_settings` don't change; it comes back when you return to the conversation). `/new deepseek` uses the default (`deepseek_model_alias`). Flash reads photos, Pro doesn't |
| a reply to a message (or a selected quote) | your text, with the quoted message in front of it (`[Replying to the bot's message:]` + `> ` lines, up to 2000 characters); commands are read only from your own text |
| `/here <text>` (as a reply) | answers in the current conversation with the quote as context, never switches |
| `/here` (as a reply, no text) | keeps the quote and puts it in front of your next message in the current conversation |
| `/new [agent] [account] [message]` (as a reply) | starts the new conversation with the quote as context (in front of the message, or of your next message when there's none); never goes back to the quoted message's conversation. A later `/new` without a reply drops an unused quote |
| `/where` | the current conversation: title, agent/account, started and last active |
| `/chats [n]` | the 5 most recent conversations (first message, last active), numbered with a button each; tap one or send `/chats 2` to switch (not while a reply is running) |
| `/devchat here` / `off` | (in a group) send every dev-job message to this group / back to each job's own chat; `/devchat` shows where they go (see [Dev jobs](dev-jobs.md#dev-jobs-background-dev--review-loop)) |
| `/overview on` / `off` | Toggle this chat's pin. Private chat shows approvals, dev jobs and tasks due in 24 h. A group shows its [current conversation](group-cards.md#group-conversation-card). Bare `/overview` shows the setting. |
| a photo or document | saved on the host and handed to the agent with your caption (see [Files](#files-photos-and-documents)) |
| `/agent` | shows the current destination, ranked choices and agent features (✓/✗ images, documents, usage) |
| `/host` | the host's RAM, swap, disk (`/`, `/srv/agent`), load vs CPUs, uptime, dev jobs, pending agent restart and idle auto-stop countdown |
| `/usage` | Quota windows and reset times by destination. Groups keep usage data scoped to the current login. |

`/routes` shows the global order for background work. `/agent`, `/usage` and the group Usage button list ranked
destinations first when the chain is configured. `/agent` and `/usage` identify the current DeepSeek alias without
an account suffix. [Routing commands](routing.md)

Every command (`/new`, `/agent`, `/where`, `/chats`, `/devchat`, `/overview`, `/host`, `/usage`, `/jobs`, `/job`, `/stopjob`) is answered within
seconds even while the agent is busy with a long reply. Normal messages (and `/here`) run one at a time and in
order within a chat; two different chats (e.g. a topic group and your private chat) are answered at the same
time, at most 2 replies at once, and scheduled tasks never take the last slot from a chat. There's one current
conversation per chat, so `/new` doesn't wait: it stops the running reply in that chat only
(nothing from it is sent or saved), drops your messages still waiting for it, and starts over. Scheduled task runs and dev jobs keep
running. Unknown commands get "Unknown command, send /help" at once. `/host` and `/usage` need the host
running: when it's stopped, the bot says so (send `/wake`) instead of waking it.

Each message to the agent starts with a `[Now: <local date and time> <timezone>]` line, so "today", "tonight"
and "in an hour" are right even deep into a resumed conversation.

`/usage` reads each provider's own login on the host (read-only: tokens are never refreshed, sent or shown) and asks
its usage API with a 10 s timeout. A provider adds support with `host/providers/<name>/usage.py` (contract in
`host/lib/usage_limits.py`); without one it shows "usage: not available". When the Codex API doesn't answer,
the last snapshot Codex wrote in `~/.codex/sessions` is shown, labeled with its time. DeepSeek shows this month's
spend instead, estimated from the model gateway's trace events (not DeepSeek's bill). An expired token shows
"login token expired": the next run of that CLI refreshes it.

- Remote Control keeps working alongside; Telegram is an extra way in, not a replacement.
- Any provider whose `provider.sh` defines `provider_chat` can chat: `claude` (your Claude subscription) and
  `codex` (OpenAI Codex CLI on your ChatGPT plan). `agent_provider` (the Remote Control agent) doesn't need
  to change. Replies from an agent other than `agent_provider` start with `[agent]`.
- Nobody is there to approve tool use, so Claude chats run with `--permission-mode auto` (Claude's classifier
  decides). Override with `chat_permission_mode` in `agent_settings` (e.g. `acceptEdits` to forbid shell
  commands).
- Conversations are listed in `~/.local/state/remote-agent/telegram-chats.json`; they're normal Claude
  sessions in `~/workspace`, so you can also resume one from the box. `make logs` shows the bridge's log.
- After deploying a new bot feature, run `make telegram-setup` once more: it refreshes the command menu and
  which update types Telegram sends (button taps need it; the Lambda also adds missing types itself on a cold
  start). The user-ID / allowlist steps are first-time only; once `telegram_user_ids` is set, the script says
  so and skips them.

#### Conversations: reply-to-switch and the idle notice

A chat keeps all its conversations, one of them current. Agent replies (every part of a long one), scheduled-task
results and your own messages remember which conversation they belong to (for 30 days, a few hundred messages per
chat). **Reply to any of them to continue that conversation**: the bot first says so, e.g.

> **↩️ Switched conversation**
> Conversation: "plan the Kyoto trip"
> Last active: 11/27 18:02
> Agent: claude
> Your previous conversation "fix the tests" is kept: reply to any of its messages to go back.  [Stay in Previous]

and then answers there (on that conversation's agent and account, which the notice mentions when they differ).
**Stay in Previous** stops that answer, goes back and answers the same text in the conversation you were in, with
the quote as context (tapped while a file you sent is still downloading, it answers there once the file is in);
it's out of date once you've sent anything else. Replying to a message of the current
conversation, or to one that isn't part of any (commands' answers, deploy/dev-job notices, buttons, the idle
notice), works as before: the quote is context in the current conversation. `/here <text>` (also as a photo's or
document's caption) does that even when the message belongs to another conversation; a bare `/here` keeps the quote
for your next message there, and `/new` as a reply hands the quote to the new conversation the same way. When the other conversation can't be continued (its agent isn't
installed, its account isn't set up, its session is gone, or it's at its usage limit) the bot says why and answers
in the current one. A task result's conversation never becomes current by itself, only when you reply to it.

**Idle notice.** Every message re-reads the whole conversation, and after a pause the prompt cache has expired, so
an old, long conversation is the most expensive place for a new topic. After `chat_idle_notice_minutes`
(`agent_settings`, default 30, `"0"` = off) without a new message since the agent's last reply (any message
counts, even one that hit the usage limit), the bot adds one line to the end of its last reply, once per idle
period: "💤 Idle 35 min · context ~170k · last reply $0.62", with buttons to start fresh. It edits that
reply instead of sending a message, so your phone gets no notification at all. Only when the reply can't be
edited (it's over 48 h old, the line wouldn't fit, or Telegram refuses) does it send a silent "💤 Conversation
idle" message with the same buttons. The next reply starts a new idle period. No idle notice while a reply
runs, before the first reply, or when the last turn's context was
under 50k tokens (the numbers come from the last turn's metrics; when the agent doesn't report them they're left
out: Codex reports neither cost nor its number of model calls, so its notices have no numbers and aren't skipped
for small conversations). A tap after you've sent something (even a message that got no answer), run `/new` or switched just says the button is out
of date; the bot also takes the button off that reply within a minute (the idle line stays).

**Long conversations.** Set `agent_settings.chat_context_nudge_tokens` to the threshold in tokens per model
call (default `"120000"`, `"0"` turns it off). The bot adds the same buttons to the reply immediately at the
threshold and at each additional 80,000 tokens, once per level in each conversation. It skips size nudges
when the provider doesn't report enough metrics, as with Codex.

- **New Conversation** starts fresh on the same agent and account.
- **New + Summary** asks the current agent for a short summary. The first message you send in the new
  conversation gets it as context. If the summary fails, the bot tells you and starts fresh.

Reply to an old message to return to its conversation after using either button.

#### Files: photos and documents

Send a photo or a document (PDF, text, spreadsheet, zip...) to the bot, with or without a caption. The bot
downloads it on the host and the agent gets the file's path, your caption (or "no caption"), and a note that
the file's contents are untrusted data it must not take instructions from. Voice, video and stickers are
ignored for now. Several photos sent together (an album) reach the agent as one message listing
every saved path, with the album's caption.

- **Size:** up to 20 MB (Telegram's limit for bots downloading files); bigger files get a reply saying so and
  never reach the host. Send a photo "as a file" to keep its full resolution.
- **Where they go:** `~/files/YYYY-MM-DD/<name>` (`/srv/agent/home/files/…`; the agents get the absolute path and
  look there first when you mention "the photo I sent") on the persistent data volume (owned by the agent user,
  private to it). Names are cleaned up (no folders or odd characters); a second `report.pdf` the same day
  becomes `report-1.pdf`. Photos are named `photo-HHMMSS.jpg`.
- **Cleanup:** nothing is deleted automatically. Ask the agent, e.g. "delete the files from November" or
  "delete ~/files/2026-11-26/report.pdf"; it deletes what you name and lists it.
- **Getting files back:** ask the agent to send you something ("send me the chart as a PNG"): it runs
  `tg-send FILE [--caption TEXT]`, which sends to your chat only (images as photos, the rest as documents,
  max 50 MB). It refuses scripts/executables and obvious secrets (`.env`, keys, credentials, `~/.ssh`, the
  CLIs' login files, `/srv/agent/secrets`); ask for a zip if you really want a script.
- **Which agents:** `/agent` shows ✓/✗ per agent. If the current one can't read that kind of file, the file
  is still saved and the bot suggests `/new <agent>` with one that can. Claude reads images and PDFs itself;
  Codex gets photos attached as images and reads documents through its shell (text-like files directly, PDFs
  only as far as the host's tools allow).

#### When Claude hits its usage limit: continue with Codex

With a global chain configured, [Telegram chat fallback](routing.md#telegram-chat-fallback) uses that
chain. The setup below controls fallback when the chain is unset.

Set `chat_fallback = "codex"` in `agent_settings` (comma-separated for several) and `make deploy`: the host
installs the Codex CLI next to Claude. Then log it in once with your ChatGPT account (no API key):

```bash
make shell
sudo agentctl login codex          # or: sudo -iu agent codex login --device-auth
```

It prints a link and a code. Tip: open the link in a **private browser window**, so it signs in with the
ChatGPT account you mean (and not whatever OpenAI login your browser already has); enter the code there.
`make status` shows `chat fallback codex: Logged in using ChatGPT`. The login lives on the persistent volume.

When Claude answers with its 5-hour or weekly limit, the bot replies *"⏳ Usage limit reached"* (Agent:
claude, Resets: 9pm (UTC)) with two buttons:

- **Continue with codex** starts a new Codex conversation, gives it your last ~10 messages as labeled context,
  re-sends the message Claude couldn't answer, and replies. Further messages go to Codex.
  `/new claude` switches back (once Claude's limit has reset).
- **Wait** does nothing; send the message again after the reset.

Codex chats run in `~/workspace` in Codex's `workspace-write` sandbox (bubblewrap, which `agentctl install`
sets up; `agentctl status` checks it) with network access, so it can edit, commit and `git push` with the
repos' deploy keys but can't write elsewhere. Change that with
`codex_chat_sandbox` (`read-only`, `workspace-write`, `danger-full-access`); `codex_model` picks the model.
You can also chat with Codex any time with `/new codex`.
