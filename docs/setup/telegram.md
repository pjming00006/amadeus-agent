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

- Send text to continue the current conversation. Reply to an earlier message to continue its conversation.
- Use `/new PROFILE` to switch by name or ID. Bare `/new` keeps the profile. Use
  `/new pro -- summarize this` to send the first message in the same command.
- When replying, `/here` keeps the quoted message as context for this conversation. `/new` uses the quote in
  the new conversation. If you omit the message, the next one carries the quote.
- `/where` shows the current conversation. `/chats` lists the five most recent conversations. Tap a number
  or send `/chats 2` to switch.
- `/agent` shows the current profile, the chat fallback order and readiness. Tap **View Capabilities** for
  the current profile's details. `/profiles` lists profiles and lets you request a create or rename.
- `/host` shows host status. `/usage` shows quota and reset times. Groups only show usage for the current login.
- `/devchat here|off` sets where dev jobs send updates. `/overview on|off` sets the pinned overview.

[Profiles](agent-profiles.md) · [Routing](routing.md)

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
> Profile: claude-main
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
period: "💤 Idle 35 min · context ~170k · last reply $0.62", under the reply's New Conversation, New +
Summary and Switch model ▸ buttons. It edits that
reply instead of sending a message, so your phone gets no notification at all. Only when the reply can't be
edited (it's over 48 h old, the line wouldn't fit, or Telegram refuses) does it send a silent "💤 Conversation
idle" message with the same buttons. The next reply starts a new idle period. No idle notice while a reply
runs, before the first reply, or when the last turn's context was
under 50k tokens (the numbers come from the last turn's metrics; when the agent doesn't report them they're left
out: Codex reports neither cost nor its number of model calls, so its notices have no numbers and aren't skipped
for small conversations).

**New Conversation / New + Summary / Switch model ▸.** Every agent answer has these three buttons on its last
message. They act on whatever conversation is current when you tap, wherever the answer is: **New Conversation**
does exactly what `/new` does; **New + Summary** waits for a running answer to finish, has the agent summarize the
current conversation, then starts a new one that gets the summary with your next message (with nothing to
summarize yet it just says so). **Switch model ▸** turns the answer's buttons into a menu of the profiles `/new`
takes (the current one marked ▶) and **◂ Back**. Tapping a profile (owner only) switches to it right away, without
running anything: the bot starts a new conversation on that profile, says how many turns it carries, and the
menu closes back to the three buttons. Your next
message there goes to the new profile with the earlier messages and replies (from the protected transcripts, no tool
output) quoted before it, as an ordinary turn with the usual tools. If the bot can't switch (nothing to carry over,
or the transcripts can't be read) it says "❌ Not switched" or "❌ Nothing to carry over", the chat stays where it
was and the menu stays open for another pick. Buttons from before this change (on old idle notices) only
say they are out of date.

**Long conversations.** `chat_compact_at_tokens` (default 200,000) sets the requested compaction point, capped
at 2/3 of the model's window when known. Change it with `/settings set chat_compact_at_tokens 150000`.
Claude Code may compact later. The bot adds the same line to a reply at 25% above the requested point and at
each additional 80,000 tokens, once per level in each conversation. It skips size nudges when the context
size is unknown. `agent_settings.chat_context_nudge_tokens` is no longer used.
Details: [Chat compaction](../architecture/chat-compaction.md#chat-compaction).

**Carried history.** `handoff_history_tokens` (default 100,000) caps the earlier turns that **Switch model ▸** and the
usage-limit fallback carry, counted as characters / 4, oldest cut first. Change it with
`/settings set handoff_history_tokens 150000`. A value above the new profile's compaction point
(`chat_compact_at_tokens`, at most 2/3 of its window) makes that first turn compact soon.

- **New Conversation** starts fresh on the same agent and account.
- **New + Summary** asks the current agent for a short summary. The first message you send in the new
  conversation gets it as context. If the summary fails, the bot tells you why and the chat stays in the
  current conversation.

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
- **File support:** If the current profile can't read a file, the file stays saved and the bot suggests
  a profile that can read it when one is available.

#### Chat fallback

Set the order with `/routes set chain PROFILE …` and the chat mode with `/routes set chat down|top|none`.
When a profile hits its usage limit (or refuses another way that is safe to retry), the bot switches to the next
profile in the chain by itself and answers the same message there, in a new conversation that carries the earlier
turns, on any login. The switch notice says why and includes a `/new PROFILE` command to go back. With no profile
left, you get a "⏳ Usage limit reached" notice with the reset time; send the message again later.
[Fallback settings](routing.md#chat-fallback)
