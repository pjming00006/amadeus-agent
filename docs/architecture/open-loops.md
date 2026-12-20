# Open loops

Part of the [architecture reference](../ARCHITECTURE.md).

Open loops is one list of what's in progress, waiting, off limits or unfinished. Each owner chat turn
sees the top items. For example, a request to wait for review before deploying applies across conversations.

## Parts

- **Store** (`host/lib/board/store.py`): one global JSON list in the agent user's state dir
  (`~/.local/state/remote-agent/open-loops.json`, `0600`), not one per chat. Writes take an `flock` and replace the
  file atomically, so two turns that write at once keep both changes. At most 60 live items: past that an add is
  refused until something is closed or expires.
- **Command** (`host/bin/loops`, no sudo, JSON out): `loops list|add|update|close`. The agent's rules are in
  `host/lib/prompts/host-tools/loops.md`, named by one line in the core prompt.
- **Turn-context provider** (`host/lib/board/context.py`): the block an owner turn gets in front of its message.
- **Share seam** (`host/lib/chat/board_share.py`): the chat bridge asks the turn's chat platform adapter "does this
  conversation share the board?" and passes the answer to the provider. The board itself knows no platform,
  chat type or group.

## Items

`id` (6 hex), `text` (one line, at most 200 characters, whitespace collapsed, hidden characters dropped),
`author` (`owner`, `agent` or `system`), optional `space` (a neutral label of a space or chat key, shown only: it
never decides who sees the item), `created`, `updated`, and `expires` (computed, see below).

- `loops add TEXT --by owner` only when the text records the owner's own words; anything else is `agent`. The
  command never writes `system`; that author is for host code. The agent chooses the label itself (owner
  decision 2026-12-18: graded as a follow-up).
- `loops update ID` changes the text (and its author, default `agent`) or the space; with nothing else it only
  restarts the item's expiry.
- `loops close ID` removes it.
- Agent items never quote third-party text (email, web pages, files, PR or issue comments, tool output): the
  rule is in loops.md, the same layer as the other untrusted-data rules.

### What to write

Agent items keep only what the host doesn't know. Record the owner's next action or decision, a wait or
do-not-touch instruction, or a promise to come back. Leave out dev job IDs, job states and PR review states.
For a job or PR without a Subscription, say who must do what next. If a system item covers the same PR,
keep only the next action in the agent item. The agent follows this rule through the prompt.

The host adds a `system` item for each active [Subscription](pr-subscriptions.md). It shows the repo, PR
number when known, short state, Subscription ID and chat label. The Subscription stores the item's `loop_id`.
The board checks the linked Subscription ID on edits and closes, so `loops` cannot change these items.
They count toward the same 60-item cap. A full board leaves the Subscription running without an item.

## Expiry

Subscription items stay open until the Subscription ends. Other items expire after their last update.
`board_owner_ttl_days` defaults to `never` and `board_agent_ttl_days` to 3 days. Both take 1 to 365 days or
`never`. They are [user settings](user-settings.md) (`ra_common/user_settings.py`), so the agent proposes a
change with `sudo ra-settings propose` and the owner taps Apply, or the owner sends `/settings set`.

`expires` isn't stored: it is computed on every read from `updated` and the current settings, so a settings change
applies to every item at once. Expired items are hidden on read and dropped at the next write. When the settings
can't be read, the defaults are used and nothing expires or is dropped, so an outage never deletes an item.

## The block

```
[Open loops, shared by the owner's chats (owner items first, 3 of 11; `loops list` for all):
- a1b2c3 · owner · 12/18 22:10 · wait until the review is done before deploying
- d4e5f6 · agent · 08:02 · [ops] Ask the owner before merging PR #331
- 0a1b2c · agent · 07:45 · Ask the owner to approve the draft for the landlord]
```

Owner items first, then the rest, each most recently updated first, at most `board_items_per_turn` (default 8,
`0` turns the block off); the rest via `loops list`. Times are the owner's zone (`HH:MM` today, `MM/DD HH:MM`
otherwise). Each line is at most 200 characters of text plus a short head, so the default block stays under
about 2,600 characters (`context.block_limit()`). An empty board adds nothing and reads no settings; the settings
are read once per turn (`host_config.turn_value`).

In v1 the block goes only into owner chat turns (`lib/chat/turn_core.py` `chat_turn`), first in the prompt, in
front of the "[Feed since …]" line. The owner's own email turns, scheduled tasks, job-failure, check-in and
decision turns, Remote Control sessions and dev jobs don't see it; they can still read it with `loops list`. It never
fails a turn: a problem is logged and traced (`board.context`, outcome `error`), and the turn goes on without the
block.

## Which conversations share it

The chat platform's adapter answers through `board_share.ADAPTERS`:

- **Telegram** (`lib/chat/telegram_board.py`): every owner chat (the private chat and the groups the bridge runs
  turns in) shares it.
- **A platform without an adapter** (Slack today) shares nothing. A later adapter can map its own rule, e.g. "all
  threads" or "all but DMs with other people", without touching the board.

## Who may write

The kind of turn comes from root's turn record (`lib/tracing/turn_record.current()`,
[read-only turns](dev-jobs.md#read-only-turns)), never from `RA_TASK_KIND` or another variable the agent can set:

- an owner chat turn (no record, and the process runs under one of the chat bridge's turns:
  `turn_record.in_bridge_turn()`, from `/proc`) and `mail` (the owner's own email): all verbs;
- no record outside a chat bridge turn (`outside`: a dev or review job, which reads third-party repo and PR content,
  a Remote Control session, any other process): no writes (refused `not_owner_turn`);
- scheduled runs (`task`, `followup`): `close` only;
- `jobfail`, `checkin` (read-only kinds) and `peer_mail` (a turn started by someone else's email): no writes;
- records that can't be read: no writes (fail closed); inside Codex's sandbox the command says to rerun it as one
  plain command (an exec-policy rule in `providers/codex/provider.sh` runs `loops` outside the sandbox, like
  `recall`).

A refusal changes nothing and returns `{"ok": false, "error": "Not changed: …"}` with exit code 3. `list` is never
refused. This is the same layer as the other turn-kind checks: the agent user owns the board file, so the rule
keeps honest turns in their lane; it isn't a sandbox.

## Traces

One action event per `loops` run (`loops.list|add|update|close`, tool `loops`) and one per turn with a block
(`board.context`, tool `bridge`), metadata only: the turn kind, author, text length and counts, never the text,
ID or space. Host writes record the action, outcome, Subscription and item IDs in [traces](tracing.md).
The agent can't write the activity log, so the board has no activity events.
