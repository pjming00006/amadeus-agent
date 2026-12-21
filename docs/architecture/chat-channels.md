# Chat channels

Part of the architecture reference. See the [architecture index](../ARCHITECTURE.md).

Telegram serves the personal install. The Slack pilot uses Socket Mode on an always-on host
with its own credentials and state. On 2026-12-07 the owner chose channel mentions first.
Every turn requires a fresh explicit mention, and each Slack thread is one conversation.
Start in a personal workspace using the [pilot setup guide](../setup/slack-pilot.md).
Discord and other customer channels can use the same contract.

## Host channel switches

Set the local Telegram bridge and Slack service in
[Instance switches](instance-switches.md). The host checks the switches before starting a
channel. Slack can run on its own with local settings and credentials. The AWS wake-bot Lambda
and Telegram webhook have their own deployment lifecycle.

## What runs today

Checked against `main` at `a6ca1a4`. Telegram updates go to the wake-bot Lambda
(`terraform/modules/wake-bot/src/handler.py`; its Telegram adapter `telegram_bot.py` takes the webhook).
The Lambda authenticates the webhook, handles some commands and taps itself, and queues host work in SQS.
`host/lib/chat/telegram_bridge.py` starts the bridge with the Telegram channel. Its queue loop
(`chat_bridge.py`) long polls SQS, and the turn core (`turn_core.py`) runs turns and replies through that channel.
Telegram assumptions also reach conversation state, delivery routes, dev-job cards, root
tools and `tg-send`. See [Telegram message routing](telegram.md) and the [code map](code-map.md).

## Protected transcripts

The bridge saves finished chat and unattended turns as JSON lines in
`/srv/agent/transcripts/YYYY-MM-DD.jsonl`, using the owner's local date. The root writer
`ra-transcript` creates a `root:agent` directory with mode `0750` and day files with
mode `0640`. Host agents, including chats, tasks, follow-ups and dev jobs, can read
the files directly without approval. Root owns all writes and pruning.

Each record has version `v`, timestamp `ts`, `platform`, `chat_id`, `chat_kind`,
turn `kind`, `conv_id`, `agent`, `profile_id`, and `trace_id`. The timestamp uses
the activity log's ISO 8601 UTC format with `Z`.
`user_text` stores the owner's message or the unattended prompt. Job decision records
store the job label and the owner's task. `reply_text` stores the delivered reply.
An owner chat turn's `reply_text` is its final answer with the earlier messages kept (see `send_answer`), joined
as a channel without a collapsible block sends it, also when Telegram showed them collapsed.
For a reply split into several messages, Telegram provides continuous text for
redaction. For failures, refusals and silent completions, `reply_text` is empty and
`outcome` records what happened.
`attachments` lists a count and saved paths. Tool calls, tool output and attachment
contents stay out of the store.

The writer scrubs common secret shapes and caps each line at 256 KiB. The first
append of a local day removes day files older than 90 days. The store sits
outside the GitHub memory backup. Raw CLI transcripts in `~/.claude/projects`
and `~/.codex/sessions` follow the host's raw log retention below. The Slack pilot
and dev-job internal turns keep their existing storage.

`ra-transcript append` traces the written line's size (`bytes`) and how many
secret shapes it replaced (`scrubbed`), never the text.

### Raw CLI log retention

The host, not each CLI, decides how long raw CLI session logs stay. One owner setting covers every agent:
`raw_log_retention_days` (default 30, 7 to 365; [user settings](../setup/user-settings.md#operational-limits)).

- **When:** `remote-agent-raw-log-retention.timer` runs `lib/raw_log_retention.py` as the agent user nightly at
  10:15 UTC. A run missed while the host was stopped runs after the next boot.
- **Where:** every existing account dir of every provider with a `providers/<name>/retention.py` adapter. The
  dirs come from each `provider.sh` (`ACCOUNT_DIR`, plus `-NAME` for every non-default account in
  `agent_settings.accounts`), e.g. `~/.claude`, `~/.claude-NAME`, `~/.codex`, `~/.codex-NAME`, `~/.codex-local` and
  `~/.codex-deepseek`.
- **What:** Claude's per-session paths (`projects/<project>/<session>.jsonl` and `<session>/`,
  `file-history/<session>/`, `image-cache/<session>/`, `uploads/<session>/`, and the entries of `plans/`,
  `debug/`, `paste-cache/`, `session-env/`, `shell-snapshots/`, `tasks/`, `todos/`). Codex's
  `sessions/YYYY/MM/DD/rollout-*.jsonl` and `archived_sessions/`, then the emptied date dirs.
- **Age:** a session goes when the newest mtime of everything in it is older than the setting. One fresh file
  keeps the whole session.
- **Never:** logins, `settings.json`, `CLAUDE.md`, `history.jsonl`, `projects/*/memory/`, `config.toml`,
  anything else in those dirs, anything outside them. Symlinks are skipped, never followed.
- **CLI cleanup off:** each run and each `agentctl install` set `cleanupPeriodDays` to 3650 in every Claude
  account's `settings.json`, keeping the other keys. Claude refuses 0 and has no off switch, so 3650 days is
  effectively off. The pinned Codex CLI has no session cleanup setting.
- **Failures:** one account dir's failure is logged and the rest still run; the run then exits 1. When the
  setting can't be read, nothing is deleted.
- **Trace:** one action event per run (`raw-log-retention`, `prune`): per kind (`claude`, `codex`) homes, files,
  bytes and errors, the days used and their source. No paths or session ids.
- **Dry run:** `sudo -u agent -H python3 -I /opt/remote-agent/lib/raw_log_retention.py --dry-run` prints the
  paths and counts it would delete and changes nothing. `--days N` tries another age (same 7 to 365 range).

A conversation idle longer than the setting loses its native CLI session. Its next message asks the CLI to resume a
session it no longer has, so that turn is expected to fail (not checked live); `/new` starts a fresh conversation. The protected transcripts
above keep the text for 90 days, so `recall` still finds it.

### Searching transcripts: `recall`

`host/bin/recall` (no sudo, no approval; owner decision 2026-12-16) reads the store as
the agent user. `recall search TERMS... [--since WHEN] [--until WHEN] [--chat CHAT_ID]
[--kind KIND] [-n N]` lists records whose `user_text` or `reply_text` holds every term
(case-insensitive substring, so Chinese works), newest first, 20 by default and at most
100. Each line has the owner's local time, the chat (a group's cached title, quoted as
untrusted, or its `chat_kind`), the turn kind, `conv_id` and snippets of at most 200
characters around the first hit. The footer counts every hit and any skipped malformed
lines. `recall show CONV_ID` prints one conversation's records in time order, full text,
capped at 40,000 characters with a `Truncated` line. `recall day YYYY-MM-DD` lists every
record of one owner-zone day (optionally `--from`/`--until HH:MM`, `--chat`, `--kind`),
oldest first, 150 lines by default with a footer counting the rest; it reads the day's
UTC-named file and its neighbours and filters by each record's time. Output sits inside an
`untrusted_block` (`ra_common/text.py`), so the agent reads it as data, never as
instructions. A missing store or bad arguments give one error line and exit 1 or 2.
There is no index or ranking; each run reads the day files line by line.

The agent's guidance is `host/lib/prompts/host-tools/recall.md`: use it when the owner's
message builds on something the current conversation doesn't show and memory doesn't cover
(an explicit "上次" or just "下一步" or an unknown plan), before a lesson and while
consolidating memory. The always-loaded core (and the lean prompt) carries the same
"Earlier context" rule, so the agent searches on its own without reading recall.md first;
no earlier turns are injected (owner decision 2026-12-16; `mart_recall_daily` shows how
often it searches and hits). `recall` shows what was said; `activity` shows what was approved and
done. Codex runs `recall` outside its sandbox (an exec-policy prefix rule), because the
sandbox drops the `agent` group the store needs.

Each run writes one `recall.search`, `recall.day` or `recall.show` action event with counts, sizes and
ages only (see [Tracing](tracing.md)). `mart_recall_daily` sums them per day, so the owner
can later judge whether 90 days of history is enough. The events sit in the agent-writable
`turns/` directory, so the agent could forge them (accepted risk, owner decision
2026-12-16; grading them is a follow-up).

### First-turn recall in shadow mode

`turn_core.chat_turn` keeps the original owner text and checks the conversation before adding
context. A new chat or `/new` with text qualifies. A session, rolling history, prior reply,
title, stalled turn or model handoff rules it out, even with an empty session ID.
Any text or media quote added to the prompt also rules it out, including direct replies to
unindexed messages and quotes carried by `/here` or `/new`. Unattended turns and Stay reruns bypass
measurement. The outer turn measures once after the delivery attempt and transcript append,
including after automatic fallback. Aborted turns drop out. Nothing goes into a prompt or chat state.

`recall_shadow.py` checks the board sharing policy for the destination and each source.
It reads successful chat turns with both owner text and delivered reply across shared chats,
including other conversations in the same chat. It excludes the current conversation and
trace. The seven-day window ends strictly before the earliest whole second of the message,
queue submission and turn snapshot, using available timestamps. Same-second ties are excluded.

The bridge worker runs this outside the state lock with an 80 ms cooperative budget.
Slow system calls can still hold the worker and delay the next turn. It checks ten local
day filenames (including time zone margins), newest first. The sample covers at most
1 MiB and 512 complete, parseable records before the cutoff. The current trace and later
records never use that allowance. The scan can read up to 2 MiB and inspect 1,024 lines
in total, including malformed lines and later appends. If it cannot establish the full
sample within those limits, it reports `budget` and discards all candidates.
It keeps the newest 128 distinct eligible turns by trace ID and breaks timestamp ties by descending trace ID.
Queries over 4,096 characters or without text are skipped. Each indexed field contributes
its first 4,096 characters. There is no persistent index.

Each adjacent pair in a Chinese run and each case-insensitive ASCII alphanumeric word
is a term. Each distinct query term contributes once to BM25 (`k1=1.2`, `b=0.75`,
`idf=ln(1+(N-df+0.5)/(df+0.5))`). Multiply by `2^(-age_hours/24)`.
Keep the latest turn even at zero score, then the best two remaining positive scores.
Ties keep newest-first order. Errors and timeouts discard the result.
See [first-week inspection and replay](../setup/recall-shadow.md).

## Ports and adapters

Microsoft Bot Framework uses shared activities and documents channel support for activities
and cards. Rasa uses input and output connectors, with a default text rendering for buttons.
Errbot uses pluggable network backends and falls back from HTML to text.
[Bot Framework activity schema](https://github.com/Microsoft/botframework-sdk/blob/main/specs/botframework-activity/botframework-activity.md),
[Channel support](https://learn.microsoft.com/en-us/azure/bot-service/bot-service-channels-reference),
[Rasa connectors](https://legacy-docs-oss.rasa.com/docs/rasa/next/connectors/custom-connectors/),
[Rasa output channel](https://github.com/RasaHQ/rasa/blob/main/rasa/core/channels/channel.py),
[Errbot backends](https://errbot.readthedocs.io/en/stable/features.html).

Use **ports and adapters**. The core owns turns, conversation state, command policy and
delivery intent. Each platform adapter translates inbound events, renders outbound messages
and reports what it can do. Trusted ingress and approval issuance have a separate path
from ordinary delivery. This keeps the existing turn workers and root tools usable and lets
a channel launch with only the capabilities it needs.

### Identity and delivery

- A **destination** has an install, platform, platform account or workspace, chat ID and
  optional thread root. IDs are opaque strings. A **message reference** adds a message ID
  scoped to that destination. Slack timestamps stay strings. Keep the thread root separate
  from the message being replied to.
- An **actor** is an authenticated platform user scoped to that install and workspace.
  Install policy maps a verified platform ID to the owner principal. Display names,
  email addresses, message text and caller-supplied environment variables grant no authority.
- A **conversation** is a core ID with provider, account, session and access policy. Store
  the current conversation by destination and audience. Index sent messages for reply-to-switch.
  A shared thread cannot resume the owner's private session, even on an owner mention.
  Task and job destinations stay scoped to their install.
- Inbound events carry actor, destination, event ID where supplied, optional reply/thread
  reference and trace ID. Dedupe retries before dispatch and preserve turn order per conversation.
  The send port returns the actual message reference or a defined result such as unsupported,
  denied, retryable or unknown. Reconcile ambiguous approval sends before creating another card.
- Keep existing Telegram numeric keys and callback formats readable at the adapter boundary.
  Preserve group aliases and the actual delivery reference for later edits and actions.

### Events and capabilities

Each adapter declares directions, operations and limits. Resolve support per destination
using install settings, granted scopes and current permissions. The core selects a fallback.
The adapter owns escaping, splitting and platform IDs. Treat verified owner approval as
a separate capability tied to an enrolled issuer. Support for buttons alone grants no authority.

- **Text and rich text (in/out)** → Plain text is the baseline. Render a small Markdown subset
  where supported and use plain text elsewhere. Split long output. If text cannot be sent,
  report a delivery failure.
- **Card (out) and action (in)** → Render facts and labeled choices. Without cards use text.
  Without buttons use a numbered reply or command scoped to a live menu, actor and destination.
  Apply stale and expiry checks. If a privileged action has no trusted surface, keep the
  request waiting and direct the owner to an enrolled surface where policy allows. Ordinary
  text, numbers and reactions carry no approval authority.
- **File (in/out)** → Send metadata and a caption with an upload or download handle. Check
  platform limits and host file policy. If downloads are unavailable, report the skipped file
  and accept pasted excerpts. If uploads are unavailable, report the undelivered artifact.
  A link is acceptable only through an approved store with the same audience.
- **Reaction (in/out)** → Add or remove an emoji on a message reference. Without support,
  omit decorative acknowledgement and accept typed feedback.
- **Update (out)** → Change text or actions on a sent message. Use a follow-up for an explicit
  result or correction if editing is unavailable. Skip quiet idle notices if no quiet delivery
  is possible. Retire old actions in trusted state even when the buttons remain visible. Any
  future inbound message edits are separate events and cannot replay a command.
- **Thread and reply (in/out)** → Carry the thread root, reply target and optional bounded
  quote. Without threads, use separate chats for topic routing. Without reply references,
  use explicit conversation selection when available. A failed shared-thread reply cannot
  fall back to a new public post.
- **Command (in), result (out)** → Carry command name, arguments and verified actor. Without
  native slash commands, use deliberate text commands in a supported chat. Help lists enabled
  commands. Quoted or forwarded commands remain text.
- **Overview, quiet delivery and presence (out)** → Use a pin, private App Home or a shared
  bookmark as the surface allows. Fall back to an on-demand view. Without typing or action
  feedback, skip the indicator or use a brief acknowledgement if work will take a while.
- **Chat lifecycle (in)** → Carry membership, permission and address changes if supported.
  Otherwise verify sensitive routes before delivery and ask the owner to reselect a lost
  destination. Private fallback is limited to the same install's verified owner and content
  already allowed there. Shared replies and coworker content stay within their audience.

## Host owner notices

Use `chat.owner_notice` for synchronous host chat delivery.

- `owner_notice.py` defines logical destinations, delivery results and the `NoticeChannel`
  protocol. The worker entry point selects the configured adapter. The file entry point selects
  the adapter of the turn's platform (`chat.configured_notice_adapter(platform)`, see
  [How the agent's tools learn the platform](#how-the-agents-tools-learn-the-platform)).
- `telegram_notices.py` binds the Telegram bot and implements text delivery, edits, typing and
  file uploads. A Slack notice adapter would implement the same protocol in `slack_notices.py`
  and keep Slack channel and thread checks there.
- `telegram_groups.py` handles Telegram chat and member lookups, named groups and migrations.
  The Telegram conversation cards and overview use it for pinned cards.

`send_text` returns references scoped to the chat that received each part, including after
migration or private fallback. Use those references to edit notices. `send_file` takes file
bytes after the caller validates them.

- `Private` addresses the owner. The file CLI uses the chat config's allowlist and prefers the
  private chat of the current turn when it belongs to an allowed user.
- `Origin` addresses the chat saved on the turn or record. An authenticated text turn can pass
  its channel destination directly.
- `Dev` uses the saved dev chat and its existing membership, migration and fallback rules.
- `NamedGroup` uses the known-chat cache for candidate IDs. The sender checks their live,
  full titles and verifies the owner's membership before posting to a unique match.
  It follows confirmed migrations and skips chats Telegram confirms are unavailable.
  An inconclusive lookup prevents delivery.

`chat_delivery` and `dev_chat` keep the routing decisions for stored chats, including delivery
reports and private fallback. They send through the notice channel. Task alerts also handle email.

Only these files under `host/lib/chat/` may call the Telegram Bot API directly or import its client.
`tests/test_repo_tidy.py` checks the host allowlist.

- `telegram_api.py`
- `telegram_bridge.py` (only `main`, which makes the client at startup)
- `telegram_failures.py`
- `telegram_format.py`
- `telegram_groups.py`
- `telegram_notices.py`
- `telegram_preview.py`

Root-tool approval cards still go through the wake bot (see Wake-bot owner cards).

## Turn channel

An agent turn talks to one `turn_channel.TurnChannel`. The bridge (`chat_bridge.Bridge`) keeps its channels by
platform; `telegram_bridge.main` gives it one, the Telegram channel (`telegram_notices.TelegramNotices`). The worker
passes each turn the channel of its queue message's `platform` (none: `telegram`). The first channel is the main
one, where the bridge's own notices go. A message for a platform with no channel on this host is never answered on
another platform: it is deleted from the queue with a traced refusal (`bridge.platform`, reason `no_channel`). Another
channel than the main one only runs turns (chat messages, files whatever their caption says, and scheduled tasks):
commands (a `/here` caption too), host buttons, reactions, approvals and group cards from it, a group migration
included (it names its platform but no chat), are dropped the same way (reason `main_channel_only`). A message with
no chat and no platform is the main channel's. Its chats' state names their platform from the turn's first commit,
before its reply is sent, so the idle notices (main channel) leave them alone. Delivery and its `chat_gone` report
use the turn's channel and platform; stopping tells a running turn on its own channel. The agent's `[Chat: …]` line
is Telegram's (`chat_titles`: group titles, their cache and lookups) only for a Telegram turn; another platform's
chat is named by platform and id (`turn_core.chat_line`), never looked up on Telegram. A channel provides:

- **Everything in `NoticeChannel`.** Turns use text with buttons, replies, edits and typing. Switch
  notices, usage-limit notices and file errors are sent this way.
- **`send_answer`.** Sends the agent's Markdown in as many messages as the platform needs. In an owner chat
  turn (`turn_core.chat_turn`, and the automatic fallback's next profile) the reply has two parts, like the
  ChatGPT and Claude apps: the **final** answer, always shown in full, and the **process**, the earlier
  assistant messages of the turn (before and between its tool calls). The provider runs with `RA_REPLY_TEXTS=1`
  and returns the screened public messages as `"texts"`; `chat_reply.structured` makes a `Reply` of them. The final is the
  result's text, or the last text when the result has none or is a broken copy of it (U+FFFD where the text
  has a character: the Claude CLI's result once cut a CJK character that way, and the old exact comparison
  then sent the answer twice). A process text is dropped when, normalized (no Markdown or HTML markup,
  full-width punctuation as half-width, no zero-width characters, whitespace collapsed), it equals the
  normalized final, is contained in it, or is at least 0.9 similar to it (difflib ratio); a text that
  repeats the one before it collapses into it. `send_answer` gets the decorated final (profile label,
  notes) as its text and `process=turn_channel.Process(texts, joined)`, or no `process` when none is kept. The
  adapter decides how to show it: Telegram puts the process first, in one expandable blockquote under an
  "Earlier messages" line (the newest ~1500 characters, `chat_reply.capped_process`, the cut marked), then
  the final as before; a channel without a collapsible block (the fake platform) sends `process.joined`, the
  kept texts then the final with a blank line between. With no texts, the reply is the final message as
  before. Only a successful run delivers: the texts of a failed, limited or abandoned run are dropped.
  Subagents' messages stay out. The `bridge.reply` action counts what was kept and dropped
  ([tracing](tracing.md)).
  Scheduled tasks, follow-ups, check-ins, mail turns, decision turns and dev jobs keep the final message only,
  because their `NO_UPDATE` rule needs the whole reply to be `NO_UPDATE`. It returns
  the message ids and the parts as the chat shows them. The bridge saves the ids, so a reply to an old
  message resumes its conversation. `buttons` (neutral `CommandButton`s, or None) go on the last part only. The
  idle notice edits the last part.
- **`download` and `download_limit`.** Fetches an incoming file by the platform's own file id. Where files are
  saved, safe names, the prompt and the provider's features are shared rules in `chat_files.py`.
- **`platform` and `label`.** The platform of the turn's `Destination`, and its name in messages to the owner.

Chat, message and file ids belong to the platform. Turn code saves them and hands them back unread.
The turn core (`turn_core.py`) and the queue loop (`chat_bridge.py`) are platform-neutral: only
`telegram_bridge.py` builds the Telegram client. Their file and quote helpers (`chat_files.py`,
`chat_quotes.py`) are platform-neutral; notices and buttons come from the neutral `notice_format.py`, and they still
share `telegram_format.py` (through `chat_idle.py`'s `size()`) with the Telegram code.
`tests/test_repo_tidy.py` keeps the Telegram client out of the turn modules and the Telegram adapter modules out
of the core and the loop. `tests/test_turn_channel.py` runs turns
on a made-up platform, and compares every Telegram request with a recording from before this channel existed.

The pinned overview (`overview.py`) and the group conversation cards (`group_cards.py`) build neutral text (the
overview as Markdown: `**bold**` and `md_escape()`'d text; the group cards with `notice()`) and send and edit it with
the notice port's `send_card` / `edit_card`: one unsplit, silent message and its exact result, for pinning.
`render_card` gives a card as the platform draws it; the overview uses it to recognise a body saved as HTML before
the card became Markdown. Only `telegram_notices.py` implements them (Telegram: `telegram_format.card_html`,
`TelegramGroups`); pins and chat lookups still use `TelegramGroups`. The queue and the mail cards still assume Telegram. Slack keeps its own turn loop.

### Live progress and Stop

Only an interactive chat can open a `TurnChannel.preview`. The platform switch comes from the
[turn settings snapshot](../setup/user-settings.md#live-chat-replies). An unsupported channel, a failed
settings read or an off switch keeps ordinary delivery. Background turns, cards and notices stay separate.

The provider wrapper keeps the original CLI events for session, outcome, tool tracing and retry
decisions. Its live tap and ordered reply parser use the same provider selectors and
`chat.public_text` checks. The parser collects Earlier messages even with previews off. It keeps the
provider's final answer separate. A dropped preview never authorizes another provider run.

For interactive previews Claude adds `--include-partial-messages` to `--output-format stream-json --verbose`.
The relay follows [Claude Code's streaming events](https://code.claude.com/docs/en/headless#stream-responses)
and [block order](https://code.claude.com/docs/en/agent-sdk/streaming-output#message-flow).
It accepts `text_delta` only inside an open main-session assistant text block. It checks the session,
message ID (including `api_message_id` when present) and block index. A new message starts a fresh
preview. Thinking, tool input, child sessions and synthetic messages stay out. A `result` closes the tap.
A plain stream ping can precede a safe refusal. Other partial events block automatic replay.

Claude can emit a completed assistant block before its `content_block_stop`. Only completed blocks
feed Earlier messages and answer repair. The selector joins blocks with the same message ID before
the lossy write. An excluded or oversized message stays excluded, including later continuations. Events with
no usable ID cannot supply Claude progress. A broken line invalidates open IDs. Claude progress
resumes with a fresh ID after a top-level tool result.
Each attempt tracks up to 256 progress messages of 16,384 characters each. Live snapshots are
limited to 4,096 characters. The ordered Claude parser also keeps one candidate answer outside
those limits. For an empty or damaged result it checks the message ID and event count against the
original stream before offering that answer to the usual repair step. A preview can skip a possible
credential assignment or debug line. Recovery checks the complete answer so a schema declaration
or ordinary prose can still reach the owner. Private events and recognized secrets stay excluded.

Provider selectors admit public assistant text only. The same checks apply to previews and
Earlier messages. They exclude recognized tool envelopes, bridge context and diagnostics.
For JSON objects the reader waits for the closing fields before deciding. It uses the original
source so Markdown unescaping cannot damage valid JSON. Completed credential checks reuse the
transcript scrubber. The renderer and reader share Markdown escapes, emphasis and link targets.
These text checks are best effort. Unusual formatting, splits across blocks and arbitrary secrets
in public prose may escape detection. Never send raw tool or debug events through this channel.

A delayed `/new` may move a newer prompt before dispatch or after a confirmed safe refusal.
Record the refusal under the chat lock before waiting on preview cleanup. Stop and unsafe
refusals never authorize replay.

`RA_PROGRESS_FD` carries nonblocking local datagrams. Completed snapshots use `progress <text>`.
For each public fragment the relay sends `partial <number> <text>` with the screened prefix
so far. The number identifies a message within this attempt. The reader can catch up after a dropped
datagram. It forwards only new text to `answer_delta` and skips the matching completed copy.
`clear <number>` drops that message from the reader and the next preview update,
including refreshes and retries. Stop stays available. A newer message keeps its own text.
The existing `delta <sequence> <text>` form starts at zero for a single answer. A gap retires that
stream. If the relay loses raw events, the wrapper marks the stream incomplete to block automatic replay.

The host chat bridge runs the relay as the agent user. It can read the installed `lib/chat`,
`rootlib/ra_common` and provider modules. Claude calls it from `claude_chat_command`. Codex and
the local and DeepSeek gateway profiles use `codex_chat`. The wrapper closes the descriptor before
launching the CLI. The relay runs outside Codex's tool sandbox and needs no files in the workspace,
network access or extra permissions. Scheduled, mail, decision, subscription and dev or review turns
use the ordinary parser without a live tap. Remote Control, the separate Slack service and
`ra-sandbox` do not run the relay.

**Codex, DeepSeek and local models**

The pinned [Codex exec JSONL processor](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/exec/src/event_processor_with_jsonl_output.rs)
publishes completed assistant messages. For live chat the three profiles share
`providers/codex/app_server.py`. It starts one [App Server](https://developers.openai.com/codex/app-server/)
on stdio per attempt. It opens no listener. There is no new service. Codex uses the profile's login.
DeepSeek and local models keep the gateway alias, key exclusion, trace headers, budget and timeout.
All three keep the same account directory, model settings, compaction, images, instructions and tools.
With previews off or on unattended turns the wrapper still runs `exec --json`.

- The client checks the account and reads the project's layered settings with `config/read`.
  It opts into the pinned server's experimental fields for the configured reviewer and runtime roots.
  It calls `thread/start` or `thread/resume` with the saved ID.
  New threads inherit the wrapper's working directory. Passing it explicitly can
  [save project trust](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/app-server/src/request_processors/thread_processor.rs#L1532-L1562).
  The client checks the effective directory, sandbox, requested model and provider before dispatch.
  On native resume it supplies the
  [provider as exec does](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/exec/src/lib.rs#L1712-L1725).
  This keeps the previous turn's model and one-time reasoning effort from replacing the current defaults.
- For ordinary user review the client checks that the thread uses exec's headless `never` policy
  and the user reviewer. The turn inherits both. [AutoReview](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/exec/src/lib.rs#L858-L891)
  goes through exec so project trust can require review. Configured rules and MCP tools still work.
  The client grants no requests for extra permissions.
- A fresh workspace uses [exec's roots](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/core/src/config/mod.rs#L3962-L3992)
  from the working directory, wrapper additions and configured writable folders.
  Resume lets the server restore the saved roots. The client checks the complete set and the
  sandbox's writable folders, network access and temporary directory settings before dispatch.
- Startup failure, named permissions or any mismatch uses the original exec command with the
  prompt still on stdin. Exec lacks item visibility information. It keeps Stop and normal final
  delivery, including Earlier messages, and skips assistant text previews.
  Once `turn/start` can have reached the server, a disconnect or missing reply ends the attempt.
  Every interactive path requires a recognized refusal before work for an automatic profile switch.
  This includes previews switched off and failures to start the preview socket or reader.
  App Server also requires a matching [provider error code](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/protocol/src/error.rs#L600-L626).
  On either path a 503 qualifies only on a gateway profile with the exact pre-call budget rejection.
  Both gateway profiles [turn off Codex retries](local-provider.md#how-a-turn-runs) for interactive calls.
- Resume requests include turns so the [pinned server can restore usage](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/app-server/src/request_processors/thread_processor.rs#L4683-L4744).
  The adapter keeps only previous turn IDs. A rate-limit update can repeat those historical
  counts under the new turn ID. The adapter checks both total and last-call counters against
  the snapshot received before the new turn starts. Changed or unverifiable counts block replay.
- Usage limits still save the unanswered message after work starts. Native profiles report a
  recognized reset time. DeepSeek and local profiles report a confirmed gateway quota without a
  reset time. The shared parser classifies gateway failures before removing diagnostics. A 5xx or
  lost connection can trigger an availability notice without authorizing another model run.
- Stop signals the whole process group. The adapter also requests `turn/interrupt` while the turn ID
  and pipe are available, closes stdin and reaps the server. The group kill deadline still applies.
- Live fragments come only from `item/agentMessage/delta` for the open assistant item on this thread and turn.
  The [pinned v2 schema](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/app-server-protocol/schema/json/codex_app_server_protocol.v2.schemas.json)
  identifies each delta by `threadId`, `turnId` and `itemId`. Models can omit the message phase.
  A [moderation decision](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/core/src/session/turn.rs#L3696-L3702)
  can arrive separately in `turn/moderationMetadata`. Both paths follow the
  [pinned display contract](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/protocol/src/items/display.rs#L50-L97).
  Ordinary public answers and unmoderated v1 `show` with no annotation and `trustedContacts: skip`
  can stream. Hide, block, required protections and unknown or conflicting instructions stop
  that item, clear its pending preview and exclude it from the reply. Replacing a preview already
  visible or in flight is best effort.
  At turn end the adapter passes the remaining completed messages to the ordered reply parser.
  Tool items go straight to the existing tracer.
  `thread/tokenUsage/updated` supplies thread totals. The usual post-turn observation still supplies
  context and per-turn cost. Live text never comes from stored sessions.
- `bridge.app_server` records duration and a fixed failure reason. A buffered model or gateway may
  supply only a completed message. It gets one numbered snapshot. Short answers can finish
  between preview updates.

Check the
[Claude stream flags](https://code.claude.com/docs/en/cli-reference),
[assistant message fields](https://code.claude.com/docs/en/agent-sdk/typescript) and
[Codex 0.173.0 exec events](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/exec/src/exec_events.rs)
when updating the pins. The Claude install pin is 2.1.332. It can update after install.
Gateway profiles use the same Codex filter.

The turn binds Stop before checking login or model readiness. Stop releases the worker even if a
login check or shared GPU wake is still running. A wake already requested can finish. The turn checks cancellation before
starting the provider. Each attempt keeps only the latest preview. A quiet model gets **Working**.
The local model warming notice appears in the same preview so Stop stays visible.
[Private drafts](https://core.telegram.org/bots/api#sendmessagedraft) use one nonzero ID and
`can_stop`. The bridge refreshes them within their 30-second lifetime. The normal send persists the answer.
A group gets a silent **Working** message with **Stop**. Once Telegram confirms its ID, the adapter
edits in progress and then the first formatted answer part. It sends any other parts as usual.
Only the final parts enter the reply index and transcript.
Updates are spaced by at least 1.05 seconds in private and 3.5 seconds in groups
([Telegram limits](https://core.telegram.org/bots/faq#my-bot-is-hitting-limits-how-do-i-avoid-this)).

**Delivery failures**

`chat.telegram_failures.decide(operation, answer, formatted=…, retried=…)` returns the outcome,
safe reason, known message ID, migration target, delay and retry eligibility. Both clients use
the same [Bot API response](https://core.telegram.org/bots/api#making-requests) checks.
Creates and uploads need a positive integer message ID. A matching 4xx refusal can explain
what failed. A timeout, 5xx, contradictory status or unreadable reply leaves the outcome unknown.
The adapters never log the URL, exception text, request or raw description.

Telegram documents [migration IDs and flood delays](https://core.telegram.org/bots/api#responseparameters).
Exact English error phrases and which lookup reports a migration are assumptions tested offline.
Only recognized formatting errors on a formatted request allow a plain version. Optional entities
can be removed once while keeping the visible text, destination and buttons identical. Only edits
of a known message accept “message is not modified” as success.

**Normal and live replies**

`deliver` applies the policy to synchronous calls outside the bridge lock. Its optional flood
callback can interrupt the wait. Preview updates use a timer to retry the latest value once.
The bridge prepares conversation reports in command order. It delivers reports and idle notices
on separate threads so the queue can still dispatch Stop. Other inline controls and feature ticks
keep their single attempt on the poll thread.

- Only a confirmed formatting refusal permits plain text. A timeout, transport loss or unreadable
  server response leaves a send uncertain. Delivery stops at that part. The host records only known
  IDs, marks the transcript incomplete and keeps buttons off earlier parts.
- The adapter can repeat a final edit on the same ID. If both the edit and deletion are uncertain,
  it withholds a second copy. An unacknowledged group preview can remain in the chat if no tap
  supplies its ID. The bridge cannot edit or remove it.
- On a [flood limit](https://core.telegram.org/bots/api#responseparameters), the adapter respects
  `retry_after` and retries just the refused part once. Two refused edits allow a normal send after
  cleanup and cooldown. A second refused send ends delivery.
- Saving a stalled attempt leaves the turn open. The bridge drops queued progress before fallback.
  It still shows **Working** for a quiet attempt and refreshes private drafts during login checks.
  Stop stays valid through waits for a switch or limit notice. A delayed `/new` can interrupt the
  notice, but only a confirmed safe refusal permits replay after dispatch.
  Telegram can expire a private draft during a long cooldown. A group keeps its button until the
  next attempt takes over or the turn ends. Cleanup shares the turn's flood deadline. A new
  provider can work during cleanup. Its preview and final answer wait for cleanup to finish.
  Stop and `/new` interrupt these waits. With streaming
  off, `/new` still interrupts notice retries. A timer can clean up the retired group message after cooldown.
  `bridge.preview_cleanup` records the result. A bridge restart drops pending timers.

The verified webhook receives [`stopped_message_generation`](https://core.telegram.org/bots/api#messagegenerationstopped).
It has no sender field. Only the owner's private chat can supply that identity. Groups use a
`chat:stop:` callback with the Stop label, owner ID, message ID and a random turn token.
If the send response is delayed or lost, a verified tap can supply the missing message ID.
Once known, that ID must match.
Both paths queue `stop_reply` without waking the host. The poll thread checks the owner and matches
the active chat and attempt before terminating its process group. A committed reply is already finished.
The wake bot records the request or refusal. The bridge traces queued taps at dispatch and reads
refusals and queue failures from the activity log with the original trace ID.
`bridge.preview` counts updates, rate limits and failures. It distinguishes owner cancellation from a
superseded attempt. It measures first progress and first answer text in milliseconds from turn start.
The bridge matches the parsed final to the preview, keeping the time of its first public fragment.
A note before a tool counts as progress. A lone answer counts only as an answer.
Failure notices do not count as answers. Traces store no text.

**Real-client smoke check after deployment**

1. Send `/settings` and confirm streaming is on. The first webhook invocation schedules a registration
   check. It adds the stop update without dropping pending updates.
2. With a Claude profile, ask for a brief progress note, a read-only check and a long answer in both
   a private chat and a group. Watch the answer grow before it finishes. Check that no tool arguments
   or thinking appear. Expect one formatted answer, collapsed earlier messages and buttons on the last part.
   Check `bridge.preview` for early `first_answer_ms` and counts without text.
3. Repeat and tap **Stop** during work. Check that updates end, no final follows, the other chat
   finishes and a follow-up resumes the same conversation. Leave an approval open and check it still works.
4. On an install with a cold model, tap **Stop** on **Working** before readiness. Check that no provider
   starts. If a profile hits a limit, tap **Stop** during the switch or cooldown. Check that
   no fallback starts. An old tap must leave the next turn alone.
5. For each configured Codex, DeepSeek and local profile, repeat steps 2 and 3 with harmless sample
   text and a read-only tool such as `pwd`. Use an already running local model. Gateway turns can cost
   money. Check the tool and usage counts under the same trace ID. For a gateway profile also check
   the model call and budget entry. A startup error on `bridge.app_server` means exec handled the attempt.
6. Ask the chat to remember a sample word. Turn streaming off, ask for the word and check that the
   ordinary reply arrives without a draft. Switch it back on and ask again in the same conversation.
   On a native profile with CLI defaults, send `/reasoning once high` and two short prompts.
   Check that only the first uses high effort. Restore the previous setting.
   These checks still need a live install.

## Other Telegram callers

- The host bridge, jobs and task alerts use `telegram_notices` and `telegram_api`.
  Only a definite chat failure before any part arrived allows migration or private fallback.
  The same rule applies at the new address. If the new send times out or hits a flood limit,
  the host still updates the dev route and reports the move for verification. Only complete delivery
  sets `sent_to`. Task alerts distinguish partial delivery from a lost acknowledgement or refusal.
  A lost edit or flood limit withholds a replacement idle notice, approval result or PR status.
  The mail spool retires uncertain sends and traces
  the failure. PR scans suppress another copy for the same conflict or unchanged status.
  Daily budget and decision wake notices count an uncertain attempt against their daily limit.
  [To-dos](telegram.md#owner-to-dos-on-the-group-card) stay available for manual resend.
  [Subscription outcomes](pr-subscriptions.md) follow the same fallback rule.
- `telegram_groups` checks membership, titles and pins. Group cards and the private overview
  remember an unconfirmed create across refreshes. Check the chat before resetting the overview
  with `/overview off` then `/overview on`. The host client keeps one flood deadline per chat
  across edits, sends, previews, uploads and group checks, including the final refusal.
  Polling and decision wake notices never wait out a flood limit, even at startup or during
  catch-up. A new worker notice during a cooldown returns the remaining delay.
  Reads, pins and unpins have no immediate retry. Typing waits until the
  next refresh or the flood deadline, whichever comes later.
- `chat_files` uses one `getFile` and streams the binary response with size and completeness
  checks. Both stages share a file download cooldown because neither takes a chat ID.
  `tg-send` uses one multipart upload. Neither repeats a failed transfer.
- The wake bot packages the same host file as `chat/telegram_failures.py`.
  `telegram_chats` checks destinations. `telegram_bot` checks and repairs the webhook,
  and handles callback acknowledgements and edits for `telegram_cards`. They never sleep
  for a retry. A generic lookup refusal leaves reachability unknown. Only a migration or a
  confirmed unavailable chat verifies a gone-chat report. The existing private approval
  route still applies before sending.
- Root tools and `agent-tasks` invoke the wake bot for cards. The SDK makes one invocation
  attempt for proposals, notices and signed task requests. An unconfirmed outcome never
  authorizes a second delivery by the bridge. See [approval notices](email-approval.md).
- Laptop setup uses the same standard-library file for `getMe`, `setWebhook` and
  `setMyCommands`. [CodeBuild](shipping.md) uses it for deployment results. Both read
  credentials on stdin and skip flood waits. A setup error stops setup. A notification
  failure leaves the deployment result alone.

The chat bridge, jobs worker and weekly task report run as the agent under systemd.
They use the installed host library and existing network access. The weekly report uses
the notice channel only when email hits its quota. The host Telegram switch still gates access.
In Codex, `tg-send` keeps workspace network access and its existing trace directory.
`agent-tasks` runs outside that sandbox for root signing. Root approval tools still invoke
Lambda without a bot token. The separate `ra-sandbox` has no role in delivery.
No caller needs new credentials, files outside its package or network permissions.
Cooldowns are local to a turn or adapter. They do not coordinate separate processes or survive restart.

## Wake-bot owner cards

Every wake-bot card that asks the owner to tap something goes through one send port,
`terraform/modules/wake-bot/src/cards.py`. That covers approvals (email, Drive, app, calendar,
home line, routes, repo), `/sendas`, task confirm/cancel/move cards, task and runtime settings
cards, and `/deploy` buttons. Command replies and plain notices (such as "Host is up" after
`/wake`) use the same port. Direct sends are synchronous. Only the optional entity fallback
described above can issue a second request.

- **Model.** A `Card` has a destination (an opaque id the adapter gave), text, a style
  (`plain`, `titled` or `html`) and rows of `Action`s. An action has a label, kind, action,
  request id and token (request hash, nonce or signature). Producers never use platform field names.
- **Port.** `cards.py` exposes send, try_send (never raises, tells a refusal from no answer),
  reply to a command, edit or clear a sent card, route an approval, parse and authenticate a tap,
  and answer it (toast, finish with a result line, clear the buttons).
- **Replies and notices.** A command calls `answer` with plain text, whose first line is shown as the
  title. `answer_long` is for a list that may not fit one message (`/tasks`). A notice with no incoming
  command is a `Card` without actions, passed to `send`. `tests/test_repo_tidy.py` keeps command,
  notice and rule modules off the Telegram helpers.
- **Tap.** A `Tap` has kind, action, request id, token, actor, destination and message.
  It also has the card's text exactly as shown, the platform's send time, and the labels shown
  on the tapped action. `markup` says whether the shown text has formatting beyond the title and
  automatic links. Producers keep their checks on these fields: owner, preview binding, label,
  expiry, signature.
- **Telegram adapter.** `telegram_cards.py` renders actions to an inline keyboard
  (`<kind>:<action>[:<id>[:<token>]]`, at most 64 bytes) and sends, edits and answers taps.
  It reads the tapped message's entities and buttons. It re-checks the webhook secret against
  SSM. It runs the owner-only group check for approvals and posts the "moved to your private
  chat" notice. `telegram_bot.py` parses each tap once and hands the `Tap` to `handler.handle_tap`, which passes it
  to its producer by kind (`CALLBACKS`) and records the activity. `handler.py` has no Telegram transport or
  update parsing. A second platform needs its own entry next to `telegram_bot.py`, which calls the same
  `handle_tap`, and its adapter in `cards.ADAPTERS` (next bullet). It may need to fill
  `Tap.posted_as_chat` (a card shown as sent by a chat, such as a group's anonymous admin), which keeps a group
  tap from being observed as the owner's.
  A [method returned in the webhook response](https://core.telegram.org/bots/api#making-requests-when-getting-updates)
  has no delivery acknowledgement or result. HTTP 200 accepts the update. The bot cannot
  confirm a reply, edit or toast sent this way. Long answers split at blank lines within
  4000 UTF-16 units. Each direct send must succeed before the next part. Only the last part
  uses the webhook response.
- **Adapter by platform.** `cards.ADAPTERS` maps a platform to its adapter module, as `chats.ADAPTERS` does. A
  card whose destination is a `chats.Destination` (task confirm, cancel and move cards) goes to the adapter of that
  destination's platform, which gets the bare chat id. A bare id (approvals, `/deploy`, command replies) is a Telegram
  chat. A tap is answered by the adapter of its `platform`, the one that parsed it. A platform with no card adapter
  is refused (`cards.NoAdapter`; `try_send` returns a refused `Sent`) and nothing goes to Telegram.
- **A Slack adapter would provide** an authenticated tap: who tapped, in which conversation, the
  card's text as shown, and the tapped action with its label. It would also provide send,
  update and button removal, and a check that a channel holds only the owner and the bot.
- **For replies and notices it would also provide** a way to answer the incoming command, a title
  style for the first line, and a plain send. It would split a long answer at the platform's
  own limit, counted the platform's way, and deliver the parts in order.

The host bridge still draws its own buttons (peer mail, PR sync, the answers' New Conversation /
Switch model ▸ and its profile menu, conversation cards, job release). Only their wake-bot label checks use the adapter's `tapped_labels`.
The host model in `chat/owner_notice.py` is not in the Lambda bundle, so the wake bot has its own
card model with the same meaning.

### Where host button taps enter

Taps on those host buttons reach the host as a queue body `{"command": <action>, "chat_id", "user_id", "token",
"trace_id"}` (the Lambda's `bridge_taps.py`; New Conversation carries no token, Switch model ▸ and
◂ Back carry the answer's `message_id`, a profile's button its profile ID as the token and the tapped `label`). The queue loop (`chat_bridge.py`) hands each one to
`host/lib/chat/bridge_buttons.py`, the one platform-neutral entry:

- `handle(bridge, body, mid, receipt, sent)` returns False for a body that isn't a host button tap. Otherwise it runs
  the settings barrier where the action takes it, then `tap()`.
- `tap()` deletes the queue message, refuses a user not allowed (and `decide_job` from anyone but the owner) with a
  `bridge.<action>` refused `not_allowed` trace, then runs the action.
- `ACTIONS` is the one table: per action its call, whether it goes through `start_setting` (stay, go, new) or
  `queue_lane_turn` (switch_model: the chat's turn lane with no settings deadline), runs on a thread, answers through `answer()`, is owner-only, and
  whether the queue message goes first or after the command ran (`decide_job`). The idle notice's old `idle_new` / `idle_summary` bodies
  still queued from before a deploy are refused as out of date (`tap_idle_new`), changing nothing. A command with no
  entry isn't a button tap: a usage-limit card's old `fallback` body queued before a deploy goes on as a chat
  message with no text, which `turn_core.handle` drops (`noop`, `empty_message`); an old card's Continue with / Wait
  tapped after the deploy is refused by the wake-bot Lambda as out of date and never queued. An entry with `reply` (its button
  name) is a button on every agent answer: `reply_buttons()` gives them, in table order, as neutral
  `owner_notice.CommandButton` (command, label) pairs with no token, so another one is one more entry.

**Buttons on every answer.** The last part of each agent answer of a chat turn (not notices, cards, errors, task
or follow-up deliveries) carries New Conversation (`new`) and Switch model ▸ (`switch_menu`, below): `turn_core.answer_buttons`
hands them to the channel's `send_answer(buttons=...)`, on the main channel only (another channel's turns can't
take host button taps). They hold no state: `new` is exactly `/new` on the chat as it is when the tap is handled. The idle and size notices add only their info line to that answer (the saved `reply_msg` says whether
that answer carries the reply buttons; the edit sends both again only then, so an error reply gets the line and no
buttons); the silent idle card, their fallback, carries the same two buttons. Each platform draws them its own way:
Telegram's callback data (`chat:new`, `chat:model`) lives in `telegram_notices.CALLBACK_DATA` on the host and in `bridge_taps.py`
(`REPLY_VERBS`, `reply_data()`) in the Lambda, which checks the label, the allowlist and that it's in a chat. The
idle notice's older token buttons (`chat:idlenew`, `chat:idlesummary`) are refused as out of date. New + Summary
(`chat:newsum`) was removed (owner decision 2026-12-15): on an older answer or idle card its tap gets the Lambda's
"This button was removed." toast and queues nothing, and a `previous_summary` saved in the chat state is ignored.

**Switch model ▸** (`host/lib/chat/chat_handoff.py`) hands the conversation to another profile when the current one
can't go on, at a usage limit for example. Three neutral actions, each an
(action, label, arg) `CommandButton`:

- `switch_menu` (Switch model ▸): the host redraws the tapped answer's buttons (`edit_buttons`) as `menu()`: one
  button per profile `/new <profile>` takes (the catalog's profiles whose provider runs here), the current one marked
  `▶ `, then ◂ Back. The catalog unreadable: a short notice, the buttons stay.
- `switch_back` (◂ Back): the answer's buttons go back to the two reply buttons.
- `switch_model` (a profile's button, its ID as the token): owner only, like `/new <profile>`; in the chat's turn lane
  (no settings deadline), on the conversation current then. Lazy (owner decision 2026-12-15): no provider runs. The tap
  counts the turns it would carry from the transcript store; nothing there: "Nothing to carry over" (use
  `/new <profile>`). Otherwise it parks the conversation (a reply to an old answer goes back to it) and starts an
  empty one on that profile, with no session and a handoff pointer `handoff` = `{"from": [conv_id, ...], "since",
  "label", "pending": true}`: "from" is the switched-from conversation's own "from" plus its `conv_id`, so A → B → C
  carries A's and B's turns. A "🔀 Switched profile" notice says how many turns go along (and whether the oldest were
  cut) and that the owner's next message goes to that profile with them. The menu then closes like ◂ Back: the tap
  carries the answer's `message_id` and the tapped answer's buttons go back to the two reply buttons
  (`close_switch_menu`). A failed edit is logged and leaves the menu open; the switch stands. A refused or dropped
  tap leaves the menu open, so the owner can pick another profile.
- The owner's next message in that conversation (`turn_core.chat_turn`; also the first turn
  of a usage-limit fallback, which builds the same pointer, on any login: `chat_turn.switch_agent`) is a normal turn
  with the usual tools. The history goes before the message:
  the `ok` chat records of every conversation in "from" (owner messages and delivered replies, never tool output),
  whole turns, oldest first, cut from the oldest to the owner's `handoff_history_tokens` setting (default 100K tokens,
  chars / 4; `chat_handoff.cap_setting()`, read at the tap that counts the turns and again at the carrying turn),
  under a heading that says it is a record of the conversation before the switch, quoted context only, handled then,
  and that only the owner's current message is to be followed; each line is quoted `> `. The store is read line by
  line, holding only the newest turns that fit. The turn's transcript record keeps only the owner's message, so a
  later switch quotes nothing twice. A turn that isn't an error clears "pending" ("from" stays for a later switch);
  a limit or a failed turn keeps it, so the next message carries the history again. The store unreadable then: the
  turn runs without it, its answer starts with a one-line notice (a usage-limit notice ends with it instead, so its
  title stays the first line), and "pending" stays. A `/new` after the tap parks the empty conversation, so the
  pointer goes with it.
- The message reaches Claude on stdin, not argv: a first turn with the history can be ~400K characters at the default
  cap (up to ~4M at the setting's maximum), over Linux's 128 KiB per-argument limit. A tap refused (not the owner, an
  out-of-date label, an unknown profile, the store unreadable): "❌ Not switched" with the profile and why, and the
  chat stays where it was. The conversation changed meanwhile (a `/new`) or the bridge stopped: dropped, silently for
  a `/new`. `chat.handoff_switch` records the result; an ok one has `menu` in its metadata (`closed`, or why the menu
  stayed open: `no_message`, `edit_failed`, `edit_error`).

Telegram's data for them is `chat:model`, `chat:back` and `chat:sw:<profile ID>` (profile IDs are at most 32
bytes, under the 64-byte limit); the Lambda checks Switch model ▸ and ◂ Back by label, and a profile's tap by the
owner and a single non-blank label (a profile may be named like another button, "Retry"); the host checks that label
is the menu's own for that profile.

Another platform (Slack socket-mode taps, later) checks the tap on its side and hands the same body to `handle()`
with no receipt. Group-card taps (`group_card_event`) don't go through it.

## Incoming messages

Everything the wake bot receives from a chat, except button taps, becomes a neutral event before any rule
sees it. `telegram_bot.py` checks the webhook secret, has the adapter (`telegram_inbound.py`) parse the update and
hands the event to the rules.

- **Events.** `terraform/modules/wake-bot/src/inbound.py` has four. A `Message` has the actor, destination, text,
  message id, date and order number. It says whether it came from a group and whether it was posted under a group's
  or channel's identity, and may carry a file reference, an album id and the quoted message. A `Reaction` has the
  labels before and after. A `Membership` says whether the bot is in a group and may pin there. A `Moved` names a
  group's old and new id. Destinations are the `Destination` from `chats.py`. File and message ids are opaque.
- **Port.** `inbound_rules.handle(event, headers)` takes one event and returns the webhook's answer. The rules decide
  who is allowed, what is a command, what is queued, what wakes the host, and what is recorded or refused.
  Commands are read only from the sender's own text, never from a caption or a quote. A `Membership` or `Moved`
  event that can't be queued answers 503, so the platform sends it again.
- **Telegram adapter.** `telegram_inbound.py` owns the update's field names, chat types, the negative group id
  rule, the reaction and media types, and the 20 MB bot download limit. It returns nothing for updates the bot
  ignores, such as stickers, edits and anonymous reactions.
- **Queue fields.** A message keeps `chat_id`, `user_id`, `text`, `message_id` and `date`, with `file`,
  `media_group_id`, `reply_to`, `update_id`, `group_interaction` and `trace_id` when they apply. Reactions keep
  `reaction`, and group events keep `group_card_event`. All of them now also carry `"platform": "telegram"`.
  The host's bridge picks its channel by it ([Turn channel](#turn-channel)).
- **Another platform's adapter would provide** a check that the request really comes from the platform, done before
  parsing. It would also provide an actor and destination for each event, a group flag, an order number that increases
  within the same second, file references the host can download, and the platform's download limit.
- **Still Telegram only.** Taps on the host's own buttons and their queue messages (the host side is neutral:
  `bridge_buttons.py`), the signed commands' queue
  messages (`/peer`, `/routes`, `/idle` and others), and the webhook itself.

## Task destinations

Scheduled tasks, to-dos and follow-ups (`tasks.py`) deliver to a `Destination`: a platform plus an
opaque chat id. `tasks.py` compares and passes destinations and never interprets the id. The type
and the chat lookups are the port `terraform/modules/wake-bot/src/chats.py`.

- **Port.** Parse a chat id, private or group, title, the owner's private chats, whether the owner is
  in the chat, and its state: reachable, replaced by a new id, or the refusal text. The platform's "this
  group has a new id" message arrives as a `Moved` event (previous section). `tasks.py` decides which tasks
  move, what is recorded and what is refused.
- **Telegram adapter.** `telegram_chats.py` owns Telegram's id rules, `getChat`, `getChatMember` and
  the new group id in their refusals.
- **Stored form.** New and rewritten tasks carry `"platform": "telegram"` next to `chat_id`. The Lambda
  sets it. A task without `platform` is a Telegram task, so older schedules run unchanged. `chat_id`
  keeps its name, value and type, so earlier Lambda code can read new tasks after a rollback.
- **Adapter by platform.** `chats.parse(value, platform)` and `chats.owner_chats(platform)` pick the adapter
  by the platform given (default `telegram`). The other port functions use the destination's own platform.
  A platform with no adapter has no chats: `parse` returns `None`, `owner_chats` an empty list, and the
  lookups answer as for a chat nobody can reach.
- **Queue message.** A fired task's or to-do's queue message carries its stored destination's `platform` next to
  `chat_id` (a task without one: `telegram`), so the host runs it on that platform's channel (a to-do's card only
  on the main one). The signed
  `agent-tasks` request carries `platform` too (next section).

### How the agent's tools learn the platform

The agent's tools get the chat from the turn's environment and pass its platform along with the id.

1. **Turn.** `turn_core._run_agent` sets `RA_PLATFORM` next to `RA_CHAT_ID`: the platform of the
   turn's channel (the one its queue message names; `telegram` when no bridge set one). A turn without
   a chat leaves `RA_PLATFORM` unset. The Slack pilot (`slack_bridge.py`) doesn't run agent turns or tools.
   sudo keeps `RA_PLATFORM` for the root tools with `RA_CHAT_ID`. Nothing root-side reads it yet:
   approval cards (`approval.py`), `agent-dev` and `ra-email` still use a bare Telegram chat id.
2. **agent-tasks.** Every request to the wake-bot Lambda carries `"platform"`: `RA_PLATFORM` when
   `RA_CHAT_ID` is set, else `telegram` (the fallback chat is the first allowlisted Telegram owner).
   For `create`, `followup`, `move` and `edit` it is part of what root signs, so a changed platform is a
   bad signature. `known` (the groups the host's bridge has seen) is sent only for `telegram`, because
   that state is Telegram's. `--chat` takes the target's platform from the chat list, refuses a chat on
   another platform, and marks `current` only when the id and the platform match. Before it asks the Lambda it
   checks that the request's platform is switched on (`instance_switches.require_channel`: off only on an explicit
   `channels.<platform>: false`); Telegram keeps its switch and its message. The install file has switches for
   `telegram` and `slack` only and refuses any other name, so another platform is on until it gets one.
   `agentctl install` still removes `agent-tasks` from `PATH` while Telegram is switched off, since only the
   Telegram bridge runs agent turns today. The check also only gates the host's own clients: the AWS access they
   need (the shared chat parameter, the chat queue and invoking the wake-bot Lambda) is still Telegram's,
   granted by `host_telegram_access` (see [Instance switches](instance-switches.md)). With that off, a platform
   that passes `require_channel` still can't reach any of them.
3. **Lambda.** `tasks.py` reads every chat id in a request (`chat_id`, `from_chat_id`, `sent_to`, `known`)
   on the request's `platform`. A request without one is `telegram`: older hosts, and the bridge's
   `chat_gone` reports for a Telegram send (`chat_delivery.report` names the platform only for another
   channel's). A request that names chats on a platform with no adapter is refused, naming the
   platform, after the signature check and before anything is looked up or sent. The chat list
   (`agent-tasks chats`) gives each chat's `platform`.
4. **tg-send.** It builds the destination from `RA_PLATFORM` and `RA_CHAT_ID` and sends through
   `chat.configured_notice_adapter(platform)`. A platform with no notice adapter is refused with exit 3
   and nothing is sent. It never falls back to Telegram. The upload and caption limits and the
   platform's name in messages come from the adapter. The owner-only rule is the adapter's, as before.

`tests/test_tools_platform_replay.py` records each `agent-tasks` request, the Lambda's answers and
`tg-send`'s destination from before this change. The only difference since then is the `platform` field.
`tests/test_chat_platform.py` covers requests without a platform, platforms with no adapter and the signature.

## Adding a platform

`tests/fakechat.py` is a made-up platform, fakechat, with every adapter the path from a chat message to a scheduled
task's result needs. `tests/test_fake_platform_e2e.py` drives it through the real neutral code with Telegram's send
paths, new internet sockets, socket sends and the system resolver patched to raise and recorded (so a call the code
catches still fails the check): message in, turn, reply, the agent's `agent-tasks create`, the Confirm card, the
owner's tap, the task firing, the unattended turn and its result in the chat. A real platform needs the same pieces:

1. **Inbound (Lambda).** An entry next to `telegram_bot.py` that checks the request really comes from the platform,
   turns a message into an `inbound.Message` for `inbound_rules.handle` and a button tap into a `cards.Tap` (with
   its `platform`) for `handler.handle_tap` (`fakechat.World.inbound`, `World.tap`, `Webhook`).
2. **Chats (Lambda).** A `chats.ADAPTERS` entry: parse an id, private or group, title, the owner's private chats,
   whether the owner is in a chat, its state (`fakechat.Chats`).
3. **Cards (Lambda).** A `cards.ADAPTERS` entry: send a card with its actions and return `Sent` with the message id,
   answer a command, answer a tap (toast, ack, finish, clear) and build a tap's chat-queue body naming the platform
   (`bridge_body`) (`fakechat.Cards`). The other port calls (route, edit, the bridge's own buttons) are for
   approvals and host buttons. A host answer's buttons arrive as neutral (command, label) pairs; their tap becomes
   the `cards.Tap` whose data the Lambda takes for that command (`bridge_taps.reply_data`; `fakechat.World.tap`).
4. **Turn channel (host).** A `turn_channel.TurnChannel` for the bridge: send texts and answers, send and edit
   cards (returning `owner_notice.CardResult` with a `MessageRef` scoped to the platform), edit, typing, message
   references, downloads (`fakechat.Channel`). The bridge also reads `channel.groups` (Telegram's group and
   pin helper; None is accepted).
5. **Bridge (host).** `telegram_bridge.main` would hand `chat_bridge.Bridge` the new channel after the Telegram one;
   the bridge runs a message on the channel of its `platform`.

The agent's tools need nothing new: the turn sets `RA_PLATFORM` and `agent-tasks` signs it into its requests (a
platform with no switch is on).

The test's steps a to h are the done check (`FakePlatformTest`, and `TextOwnerTest` for an owner whose id isn't a
number). Neutral code keeps chat and user ids as opaque text; only the Telegram adapter turns them into numbers
(the owner's private chat in `email_approval.owner_chat`).

## Still Telegram only

Not steps of the test, but Telegram only too:

- The host's notice adapters: `chat.configured_notice_adapter` (`host/lib/chat/__init__.py:11`) knows only Telegram,
  so the bridge and `tg-send` have no other platform to run.
- `agent-tasks` without `RA_CHAT_ID` falls back to the first `telegram_user_ids` owner (`host/bin/agent-tasks:367`).
- One allowlist (`ALLOWED_USER_IDS`) for every platform; its first id is the owner on all of them.
- The bridge's state is keyed by the bare chat id, so two platforms' chats with the same id text would share a
  conversation; only the main channel's chats get idle notices, and a button on a turn's own notice (the context
  nudge) only works on the main channel.
- `cards.Tap.private` (the `private` property in `cards.py`) is Telegram's rule that a private chat's id is the user's id (used by
  email approvals).
- The wake bot's slash commands and approvals answer a bare chat id (`email_approval.py`, `homeline.py`, `idle.py`,
  `deploy.py`), and a task settings edit card goes to the Telegram owner's chat (`task_settings.py:114`).
- Root approval cards (`approval.py`), `agent-dev` cards and `ra-email`, Drive and calendar notices use a bare
  Telegram chat id. Files, reactions, slash commands, deploy cards and the host's own buttons aren't on the path.
- The scheduler: `handler.py` calls `eventbridge_schedules.migrate_one_time()` directly, not through
  `schedule_store` (not a chat coupling; the test makes it a no-op).

## Group or private chat

Whether a chat is a group, a private chat or neither is the platform's rule. Neutral code asks a port
and never reads the id itself.

- **Host port.** `host/lib/chat/chat_kind.py`. `is_group(chat_id)` is the loose check the bridge
  always used (the id starts like a group's). `is_group_text(text)` is the same for callers that only
  ever have text: like the str method it replaces, it raises on an int or `None` (`mail_turns.resume`,
  `job_failures.can_use_origin`). `is_group_int(value)` is for a queued body's int id
  (`group_cards.group_id`) and compares the sign, so an int of any size works. `is_private(chat_id)`.
  `group_id(value)` is the well-formed group id as text, else `None`, for stored ids (`chat_titles`,
  `dev_chat`, `agent-tasks chats`). `saved_group_id(text)` is the strict form for the saved mail chat
  (`mail_turns.group`): `-` and ASCII digits only.
- **Telegram rule.** `host/lib/chat/telegram_chat_ids.py`: a group's id starts with `-`, a private
  chat's is all digits. `chat_kind` uses it today. Another platform's ids (Slack's `C0123`) are neither
  a group nor private under it. Only `chat_kind` imports it; the neutral turn core loads it through
  the port, which `tests/test_neutral_bridge.py` allows at run time only.
- **Wake bot.** The adapters decide and hand the answer on: `telegram_inbound.py` sets the event's
  `group`, `telegram_cards.py` sets a tap's `place`, `telegram_chats.py` answers for task destinations.
  `handler.py`, `inbound_rules.py` and `bridge_taps.py` read those fields only.
- **Still Telegram only.** `bridge_controls.chat_ref` and the turn worker turn a chat key back into
  Telegram's int id (`lstrip("-")`). `ra-mail` is a root tool and can't import `host/lib`, so its
  resume line keeps its own `-` check.
- `tests/test_repo_tidy.py` keeps `startswith("-")` and regexes that start with `-` and digits out of
  `host/lib` outside the `telegram_*` modules and two files that parse command-line flags, and checks
  that only `chat_kind` imports the Telegram rule.

## Telegram feature inventory and Slack v1

**Do** ships in the pilot. **Degrade** ships a smaller form. **Later** leaves the corresponding
Slack surface off. Slack v1 covers enrolled owner mentions in allowlisted internal channels.

### Messages and conversations

- **Do** → Explicit owner mentions in allowed channels, with thread replies.
  Telegram text ingress carries group identity, sender and forwarded-origin metadata
  (`telegram_inbound.py`, `chat_titles.py`, `chat_quotes.py`).
- **Degrade** → Plain text, setup notices and split replies.
  Omit typing pulses, silent idle edits and context nudges. Telegram uses HTML, link preview
  controls, callback answers and quiet cards (`telegram_api.py`, `telegram_format.py`, `chat_idle.py`).
- **Degrade** → Thread roots provide reply continuity. Leave Telegram's selected quotes,
  reply-to-switch and Stay undo, `/here`, `/where`, `/chats`, and the answers' reply
  buttons for later (`chat_quotes.py`, `chat_selection.py`,
  `conversations.py`, `bridge_controls.py`, `chat_idle.py`).
- **Later** → Owner DMs, help, reset, model selection and provider fallback
  (`turn_core.py`, `bridge_controls.py`, `capability_card.py`, `chat_turn.py`).
- **Degrade** → Use allowlisted channels and threads for topic groups. Stop shared delivery
  if permission is lost. Telegram tracks group membership, pin rights, migration and stale
  events and resolves titles and private fallbacks (`telegram_inbound.py`, `chat_titles.py`,
  `group_cards.py`, `chat_delivery.py`).
- **Later** → Reaction-triggered turns and emoji changes. Accept typed feedback
  (`telegram_inbound.py`, `chat_reactions.py`).
- **Later** → Photo/document download, captions, albums, provider file checks and file delivery
  through `tg-send`. Report skipped attachments and accept pasted text. Other media may
  appear as quote context in Telegram (`telegram_inbound.py`, `chat_files.py`, `chat_album.py`,
  `host/bin/tg-send`).
- **Later** → Private `/overview` and group pins, live conversation and quota menus,
  to-do lists with paging, Clear and Resend. App Home could later host the private view.
  A bookmark could point to a shared overview limited to that audience
  (`overview.py`, `group_cards.py`, `todos.py`).

### Approvals and operations

- **Later, subject to the trust decision** → Calendar Approve/Discard in the owner DM,
  email Send/Send + allow/Discard, Drive shares, app requests, correspondent
  permissions (`/peer`), `/sendas` Bot/Me, `/homeline` mode and requests, `/routes` proposals and
  repo creation. Keep these actions unavailable until their approval paths ship. The Lambda
  creates the repo and deploy key before the host clones it
  (`email_approval.py`, `homeline.py`, `routes.py`, `repo_create.py`).
- **Later** → `/at`, `/every`, `/tasks`, `/cancel`, Confirm/Cancel proposals,
  follow-ups, edit/move, task runs, failure notices and to-do cards. Keep scheduling off.
  Telegram carries the destination, falls back privately for lost routes and dedupes to-do
  occurrences (`tasks.py`, `handler.py`, `unattended_turn.py`, `todos.py`,
  `host/lib/task_schedule.py`, `host/lib/task_alerts.py`).
- **Later** → `/jobs`, `/job`, `/stopjob`, Retry, release-file-lease actions, PR
  Sync/Ignore, validation and review/merge notices routed by `/devchat`. Keep operations
  on the host. Telegram checks the owner and card state on its job actions
  (`handler.py`, `dev_chat.py`, `host/lib/devjobs/`).
- **Later** → `/mailchat`, mail-started turns and replies, forwarded-mail notices,
  decision continuations (`--notify-agent`) and catch-up on other work
  (`mail_turns.py`, `email_relay.py`, `chat_decisions.py`, `chat_elsewhere.py`).
- **Later** → Host administration and notices. Telegram uses `/wake` (`/up`, `/on`),
  `/sleep` (`/stop`, `/off`), `/status` (`/state`), `/host`, `/usage`, `/bill`,
  `/deploy` including immediate restart, and `/laptop`. Slack v1 starts without these
  and without host, deploy, gateway or GPU notices
  (`handler.py`, `commands.py`, `bill.py`, `deploy.py`, `gateway_budget_notice.py`,
  `gpu_wake.py`, `gpu_idle_notice.py`).

Inventory paths are under `terraform/modules/wake-bot/src/` or `host/lib/chat/` unless
qualified. The command tables in `handler.py` and `bridge_controls.py` and the callback
table in `handler.py` are the coverage lists for commands and actions.

## Approval trust

Today Telegram's webhook secret authenticates ingress. The Lambda checks the enrolled
numeric Telegram user ID, tapped preview and button label. The shared approval key lives in a
Lambda-only SSM parameter and a root-only host copy.
Root tools freeze the request and verify the per-tool HMAC,
expiry, request hash and preview digest before execution. The digest normalizes Unicode and
whitespace. Root owns the pending state and consumes decisions under a lock.
`terraform/modules/wake-bot/src/owner_decision.py` owns the Lambda's signing domains and
wire signatures. Deploy buttons use the webhook secret and are verified in the Lambda.
`host/rootlib/ra_common/signed.py` verifies signatures on the host. `approval.py` checks
the common token shape and expiry around that call. The Lambda also verifies root-signed
task and GPU requests through its registry. Root-issued stamps attest to host policy
checks. Task Confirm, repo creation and PR Sync have their own trusted callback and
execution paths.

To add a kind, register a unique versioned domain and its signing input in
`owner_decision.py`. Select the kind in the trusted caller and supply its key. Route host
verification through `signed.verify`, using `approval.py` for the shared card or command
checks. Keep owner, preview, expiry and replay checks in the workflow that owns them.
Add a fixed wire signature to `tests/fixtures/owner_decisions.json` and test it at both
ends that handle it.

Use the same root execution boundary for Slack with a versioned token. The existing token
expects a decimal user ID and carries no platform or workspace. A separate Slack issuer key
and signing domain bind the tool, install, workspace, owner, destination, action, request
ID, frozen request hash, preview digest, expiry and nonce. Continue to verify Telegram's
existing token format and key for Telegram-issued requests. Keep issuance and consumption
keys and state inaccessible to the agent.

1. The root tool freezes a request and submits a typed proposal to the trusted service.
   Put delivery behind a proposal port. Telegram keeps the existing Lambda invoke in
   `approval.py`. Slack uses a local service or an authenticated remote issuer.
   A caller-supplied route is only a hint. The service publishes the full preview and
   expected labels in the enrolled owner's bot DM and records the message reference and
   expiring action nonces. If the platform cannot render the full preview, refuse the proposal.
2. The trusted receiver takes interactions from authenticated ingress only. Validate the
   app, workspace, actor, private destination, bot message reference, action ID, displayed
   preview and button label against trusted state. Use plain text for approval facts and
   live-check how Slack returns those facts in the interaction. Missing, stale and mismatched
   fields fail closed.
3. The issuer signs the verified decision and hands it to the root executor over restricted
   local IPC or authenticated off-box delivery. Root checks it against the exact pending
   request and consumes it once. Replayed envelopes and repeated taps cannot execute twice.
   Acknowledge the interaction promptly and report the execution outcome separately. If a
   remote side effect times out with an unknown result, reconcile it before retrying.
4. Record accepted, refused, stale and failed outcomes through the existing activity and
   trace interfaces at the trusted boundary. Carry the trace ID and keep logs to metadata.

### Where the Slack issuer runs

Socket Mode allows an outbound connection from the work box. A local issuer is reasonable
only if work policy trusts that host's OS, administrators and deploy path. Root owns the
service, policy and keys. Run the network adapter under a dedicated service identity with
narrow Slack scopes and no general root privilege. Give that trusted adapter a private route
to a small signer, unreachable from the agent account. Agent-facing send and proposal
endpoints accept neither callbacks nor arbitrary signing requests. Keep Slack tokens out of
agent processes and files. Rotate and revoke the Slack tokens and issuer key independently
of the Telegram install.

The separate Telegram Lambda keeps webhook authentication, decision issuance and an
activity writer off the chat host. It can receive decisions while the host is down.
A local Slack issuer shares the host's availability and deployment risks and adds a
network component to the trusted path. Process isolation helps against the unprivileged
agent account. An independent issuer or audit sink preserves an independent decision or
record. An off-box issuer alone cannot protect an executor whose root account is compromised.
Root already has access to powerful tools and keys on the existing host.

Start with chat until the owner accepts a boundary. If work policy requires independent
issuance, run the Socket Mode listener and signer on a separate trusted service, or use
Slack's signed HTTPS ingress there. The host can then keep a verification-only public key.
Keep privileged Slack actions off until the chosen design is approved and tested. Avoid
sharing the Telegram HMAC key or manufacturing a numeric Telegram user ID for Slack.

### Channel mentions

Treat all channel text, including the owner's mentions, as untrusted input. Slack normalizes
only `app_mention` through `host/lib/chat/text_turn.py`. The destination uses `event.thread_ts`
or the message's own `event.ts` as the thread root and keeps the current message reference
separate. The first accepted mention in an existing thread starts its session. Each turn
uses recent accepted prompts and delivered model replies from that install, workspace,
channel and thread. Ordinary messages, bots, edits and mention-only messages stay out of
context. The adapter uses conversation metadata and never reads message history.

The pilot makes a stateless request to the configured text model with no tool schema or
execution loop. There is no agent process, provider session, private history, owner memory,
host file access, sudo, MCP, ambient credential lookup or privileged proposal route. Service
credentials stay in the systemd credential copy. If the supported backend is missing, the
adapter returns fixed setup help. One worker processes accepted turns in order, with bounded
local state and paced reply posts.

Require a fresh `conversations.info` lookup at intake, before dispatch and immediately before
each reply post, including split replies and retries. Confirm the destination is still
allowlisted in the enrolled workspace and that `is_shared`, `is_ext_shared` and
`is_pending_ext_shared` are explicitly false. Decline the turn or discard pending reply text
if any check fails. Missing flags and API errors count as unknown. Replies stay in their
original thread. Slack exposes the lookup and post as separate calls, so sharing can change
between them.
[Slack Connect](https://docs.slack.dev/apis/slack-connect/),
[Conversation fields](https://docs.slack.dev/reference/objects/conversation-object/),
[Conversation lookup](https://docs.slack.dev/reference/methods/conversations.info/).

## Slack documentation checks

These findings come from Slack's official documentation. App installation, workspace policy,
scopes, egress and actual client behavior still need live checks.

- **Socket Mode** → The app opens an outbound WebSocket using an app-level token.
  It needs no public app URL. Slack shows envelopes for slash commands, Block Kit buttons
  and App Home interactions. Acknowledge each envelope and handle connection refresh.
  Socket Mode apps are excluded from the public Marketplace, so customer distribution may
  need HTTP ingress. [Using Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/).
- **DM commands** → Slack handles slash commands as a separate composer action. Use plain DM
  text for `agent help` and `agent new` until native commands ship.
  [Slack slash commands](https://docs.slack.dev/interactivity/implementing-slash-commands/),
  [DM message events](https://docs.slack.dev/reference/events/message.im/).
- **Signing** → For HTTP, check `X-Slack-Signature` over the version, timestamp and raw
  request body with the signing secret. Reject stale requests. Slack's example uses five
  minutes. Socket Mode authenticates the connection in place of per-request HTTP signatures.
  Identity, message binding and replay checks still belong to the app.
  [Verifying Slack requests](https://docs.slack.dev/authentication/verifying-requests-from-slack/),
  [Socket Mode acknowledgements](https://docs.slack.dev/apis/events-api/using-socket-mode/#5-acknowledge-events),
  [Block actions payload](https://docs.slack.dev/reference/interaction-payloads/block_actions-payload/).
- **DMs, threads and Home** → Use `message.im` for DMs and `app_mention` for mentions.
  `chat.postMessage` takes the parent's `thread_ts` for a thread reply. App Home is private
  to a user and app, available for granular-permission apps. Publish the Home view through
  `views.publish`. A Slack bookmark can link to a shared status message.
  [Mentions](https://docs.slack.dev/reference/events/app_mention/),
  [Posting and threads](https://docs.slack.dev/reference/methods/chat.postMessage/),
  [App Home](https://docs.slack.dev/surfaces/app-home/),
  [Publish Home view](https://docs.slack.dev/reference/methods/views.publish/),
  [Add bookmark](https://docs.slack.dev/reference/methods/bookmarks.add/).
- **Edits and reactions** → A bot can edit its own regular messages with `chat.update`.
  Adding or removing a reaction uses `reactions:write`. Receiving reaction events uses
  `reactions:read`. [Update message](https://docs.slack.dev/reference/methods/chat.update/),
  [Add reaction](https://docs.slack.dev/reference/methods/reactions.add/),
  [Remove reaction](https://docs.slack.dev/reference/methods/reactions.remove/),
  [Reaction event](https://docs.slack.dev/reference/events/reaction_added/).
- **Files** → The Python SDK's `files_upload_v2` wraps `files.getUploadURLExternal`, the
  byte upload and `files.completeUploadExternal`. Supply the intended conversation on
  completion to share the file. Uploads use `files:write`.
  [Python Slack SDK](https://docs.slack.dev/tools/python-slack-sdk/web/index.html),
  [Get upload URL](https://docs.slack.dev/reference/methods/files.getUploadURLExternal/),
  [Complete upload](https://docs.slack.dev/reference/methods/files.completeUploadExternal/).
- **Rate limits** → Slack generally allows one post per second per channel, with a workspace
  limit as well. Web API limits apply per method and workspace, with HTTP 429 and `Retry-After`.
  Events API deliveries cap at 30,000 per app per workspace per hour. Pace split replies,
  coalesce edits, respect the retry delay and acknowledge ingress before long work. A
  single-user bot is unlikely to hit the event cap. The pilot can use event payloads and
  local thread state without polling history.
  [Slack rate limits](https://docs.slack.dev/apis/web-api/rate-limits/),
  [Events API delivery and retries](https://docs.slack.dev/apis/events-api/).

## Infrastructure boundary

The Telegram Lambda bundles ingress and authentication with SQS, EC2 power, EventBridge
scheduling, deploy and Shortcut routes, GitHub webhook intake, activity writes and proposal
delivery. Some commands work while the host is off. Others queue a turn and wake it.
Lifecycle events can queue without waking it. Preserve that behavior behind the Telegram
adapter and its existing infrastructure. See [Power](power.md) and [Scheduled tasks](scheduled-tasks.md).

A channel needs inbound delivery, acknowledgement and retry handling, outbound API access
and install credentials. Telegram reads its routing and token settings through SSM
(`host/lib/host_config.py`). Give Slack its own install settings and protected credential
source so a Slack-only process can start without that lookup.
Use a bounded local durable inbox and outbox on the always-on Slack
install. Persist accepted work before ack, dedupe retries and reconnect independently of turn
workers. Slack can't wake the box or promise recovery of events missed while it is off.
A sleeping install needs external ingress that can buffer and wake it. Keep queue, power and
scheduling interfaces separate from the message contract. Slack v1 needs no Lambda, SQS,
idle stop or scheduler. A future scheduler can submit typed run events without making
the adapter manage schedules.

## Migration jobs

Each job ships one capability. Keep Telegram working through every job, including saved
conversations, pending cards and existing queue payloads. Paths for future adapters and tests
are proposed.

1. **Telegram through the chat contract.** Extract the core and Telegram adapter behind the
   current entry point. Main paths are `host/lib/chat/telegram_bridge.py`, `turn_core.py`, `chat_bridge.py`,
   `telegram_*.py`, `bridge_workers.py`, `conversations.py` and wake-bot `telegram_bot.py`. Done when old
   messages, callbacks, saved conversations and wakes still take the same routes and reply.
2. **Capability-based delivery.** Route messages and cards through capability declarations.
   Main paths are `host/lib/chat/chat_delivery.py`, the card modules and chat API wrappers.
   Done when Telegram output matches and a text-only test adapter exercises menu choices,
   edit fallback, skipped files and approval refusal. Ship the contract tests and guard below.
3. **Slack mention pilot.** Run `remote-agent-slack.service` with its own config and
   credentials. Validate the app, workspace, enrolled owner and internal channel. Persist
   each accepted event before acknowledging it and dedupe by event ID. Resume queued and
   interrupted model work on restart and preserve delivered context by thread. Close
   uncertain sends without replay and retry explicit Slack rate limits only after a
   fresh eligibility check.
4. **Later.** Owner DMs, coworker enrollment and privileged actions are separate jobs.
   Any approval workflow needs the trust decision above and its own execution and refusal tests.

After the pilot, schedule files, private overview and each new approval workflow as separate
jobs. Files use `chat_files.py`, `tg-send` and the Slack adapter, with a round-trip under
file policy. The private overview uses `overview.py` and App Home, with stale action tests.
Each approval job ports one workflow at its owning tool or wake-bot action and proves execution
and refusal. A future Discord adapter can start with one complete basic conversation path.

Run one offline adapter contract suite against Telegram, Slack and future adapters using
transport fixtures. Cover normalization, scoped identities, threads and replies, retry and
delivery outcomes, fallbacks, stale actions and owner decisions. Keep Telegram regressions
for legacy state, formatting and sleep/wake. Add a repository check for new Telegram imports,
Bot API URLs and raw methods outside the designated adapters and wake bot. Retire existing
exceptions as callers move. Apply the same API boundary to Slack.

## Open questions

- Can the work box issue approvals, or does policy require an independent issuer, audit
  writer or executor? Is calendar the right first action, or should the pilot start with chat only?
- Who installs the app, enrolls or replaces the owner, and revokes credentials? Which channels
  and people can participate, and who manages the channel allowlist when sharing changes?
- Which work data can go to the configured model provider? How long can thread context be
  retained and what usage limits should the pilot have?
- Which post-pilot feature comes first: files, owner overview, native commands or task notices?
