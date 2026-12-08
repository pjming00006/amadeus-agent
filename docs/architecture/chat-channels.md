# Chat channels

Part of the architecture reference. See the [architecture index](../ARCHITECTURE.md).

This is a proposed design. Telegram serves the personal install. Slack is the first additional
channel, on a separate always-on work install with its own data, credentials and settings.
Start with owner DMs, then enable mentions in selected work channels. Discord and other
customer channels can use the same contract. GCP provisioning, Pulumi and cloud portability
are outside this design.

## What runs today

Checked against `main` at `a6ca1a4`. Telegram updates go to the wake-bot Lambda
(`terraform/modules/wake-bot/src/handler.py`). The Lambda authenticates the webhook,
handles some commands and taps itself, and queues host work in SQS.
`host/lib/chat/telegram_bridge.py` long polls SQS, runs turns and replies via the Bot API.
Telegram assumptions also reach conversation state, delivery routes, dev-job cards, root
tools and `tg-send`. See [Telegram message routing](telegram.md) and the [code map](code-map.md).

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

## Telegram feature inventory and Slack v1

**Do** ships in the pilot. **Degrade** ships a smaller form. **Later** leaves the corresponding
Slack surface off. Slack v1 covers the owner DM and the subsequent mention jobs below.

### Messages and conversations

- **Do** → Owner DM text and explicit mentions in allowed channels, with DM or thread replies.
  Telegram text ingress carries group identity, sender and forwarded-origin metadata
  (`handler.py`, `chat_titles.py`, `telegram_reply.py`).
- **Degrade** → A small Markdown subset, plain notices, split replies and agent/account labels.
  Omit typing pulses, silent idle edits and context nudges. Telegram uses HTML, link preview
  controls, callback answers and quiet cards (`telegram_api.py`, `telegram_format.py`, `chat_idle.py`).
- **Degrade** → Thread roots provide reply continuity. Leave Telegram's selected quotes,
  reply-to-switch and Stay undo, `/here`, `/where`, `/chats`, and idle New Conversation
  and Summarize actions for later (`telegram_reply.py`, `chat_selection.py`,
  `conversations.py`, `bridge_controls.py`, `chat_idle.py`).
- **Degrade** → In the Slack owner DM, send `agent help` for help and `agent new` to reset
  the conversation with the default provider. These cover Telegram's `/start`, `/help` and
  `/new`. Keep automatic provider fallback where configured. Explain usage limits where no
  automatic route exists. Defer `/agent`, provider/account selection, capability cards and
  Continue/Wait buttons (`telegram_bridge.py`, `bridge_controls.py`, `capability_card.py`,
  `chat_turn.py`).
- **Degrade** → Use allowlisted channels and threads for topic groups. Stop shared delivery
  if permission is lost. Telegram tracks group membership, pin rights, migration and stale
  events and resolves titles and private fallbacks (`handler.py`, `chat_titles.py`,
  `group_cards.py`, `chat_delivery.py`).
- **Later** → Reaction-triggered turns and emoji changes. Accept typed feedback
  (`handler.py`, `chat_reactions.py`).
- **Later** → Photo/document download, captions, albums, provider file checks and file delivery
  through `tg-send`. Report skipped attachments and accept pasted text. Other media may
  appear as quote context in Telegram (`handler.py`, `telegram_files.py`, `chat_album.py`,
  `host/bin/tg-send`).
- **Later** → Private `/overview` and group pins, live conversation and quota menus,
  to-do lists with paging, Clear and Resend. App Home could later host the private view.
  A bookmark could point to a shared overview limited to that audience
  (`overview.py`, `group_cards.py`, `pinned_card.py`, `todos.py`).

### Approvals and operations

- **Do, subject to the trust decision** → One root-tool workflow in the owner DM.
  Proposed first workflow is calendar Approve/Discard with an execution result.
  **Later** → Email Send/Send + allow/Discard, Drive shares, app requests, correspondent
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
  decision continuations (`--notify-agent`) and catch-up on other work. Slack v1 can report
  a calendar result without starting a follow-up turn
  (`mail_turns.py`, `email_relay.py`, `chat_decisions.py`, `chat_elsewhere.py`).
- **Later** → Host administration and notices. Telegram uses `/wake` (`/up`, `/on`),
  `/sleep` (`/stop`, `/off`), `/status` (`/state`), `/host`, `/usage`, `/bill`,
  `/deploy` including immediate restart, and `/laptop`. Slack v1 starts without these
  and without host, deploy, gateway or GPU notices
  (`handler.py`, `commands.py`, `bill.py`, `deploy.py`, `gateway_budget_notice.py`,
  `gpu_wake.py`, `gpu_idle_notice.py`).

Inventory paths are under `terraform/modules/wake-bot/src/` or `host/lib/chat/` unless
qualified. The command tables in `handler.py` and `telegram_bridge.py` and the callback
table in `handler.py` are the coverage lists for commands and actions.

## Approval trust

Today Telegram's webhook secret authenticates ingress. The Lambda checks the enrolled
numeric Telegram user ID, tapped preview and button label. The signing key lives in a
Lambda-only SSM parameter and a root-only host copy.
Root tools freeze the request and verify the per-tool HMAC,
expiry, request hash and preview digest before execution. The digest normalizes Unicode and
whitespace. Root owns the pending state and consumes decisions under a lock.
`host/rootlib/ra_common/approval.py` implements the common checks.
`host/rootlib/ra_common/signed.py` covers a different direction, where root stamps certain
agent proposals and job records. Those stamps carry no owner authority. Task Confirm,
repo creation, deploy and PR Sync have their own trusted callback and execution paths.
Each needs a port that preserves its specific policy.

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

Treat shared-channel messages as untrusted input, including owner mentions. Accept explicit
mentions from people in approved internal channels. Answer from the supplied text and
isolated thread state. Every channel turn uses a restricted runner with no tools, private
history, owner memory, host files, sudo, MCP access or ambient credentials. Give it only the
model access required for the reply. Block access to privileged proposal endpoints at the
launch boundary. If isolation is unavailable, return fixed help or decline before invoking a
model. Keep approvals and owner commands in the enrolled DM. Ignore bot messages and edits.
Limit replies per actor and channel. Keep replies in the originating thread and omit file
processing from the pilot.

Require a fresh `conversations.info` lookup before accepting a mention and again immediately
before each reply post, including split replies and retries. Confirm the destination is still
allowlisted in the enrolled workspace and both `is_ext_shared` and `is_pending_ext_shared`
are explicitly false. If either flag is true or status is unknown, decline the mention before
dispatch or withhold the reply. Drop pending replies when either flag is true. Missing fields
and API errors count as unknown. Any retry must pass a fresh check. Never reroute the reply.
Slack exposes the lookup and the post as separate calls, so the channel can still change
between them. A successful post cannot establish who could read it.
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
   current entry point. Main paths are `host/lib/chat/telegram_bridge.py`, `telegram_*.py`,
   `bridge_workers.py`, `conversations.py` and wake-bot `handler.py`. Done when old
   messages, callbacks, saved conversations and wakes still take the same routes and reply.
2. **Capability-based delivery.** Route messages and cards through capability declarations.
   Main paths are `host/lib/chat/chat_delivery.py`, the card modules and chat API wrappers.
   Done when Telegram output matches and a text-only test adapter exercises menu choices,
   edit fallback, skipped files and approval refusal. Ship the contract tests and guard below.
3. **Slack owner DM chat.** Add `host/lib/chat/slack_*.py` and a service under `host/systemd/`.
   Done when the enrolled owner can send `agent help` and `agent new` from the Slack client,
   see help and reset the conversation without AWS. Verify retries run once and a reconnect
   resumes intake. Live-check installation, DM access and delivery. Keep privileged tools gated.
4. **Slack calendar approvals.** Add the trusted interaction path, versioned verifier and
   proposal delivery in `host/rootlib/ra_common/approval.py` and `host/bin/ra-calendar`.
   Done when Approve and Discard work on a test calendar, and forged, wrong-user,
   wrong-install, altered-preview and replayed requests make no changes. If the trust
   decision is deferred, the mention jobs can ship with approvals off.
5. **Owner mentions and thread replies.** Extend the Slack adapter and conversation routing.
   Add the restricted runner in `host/lib/chat/chat_turn.py` and enforce isolation at the
   provider launch boundary for every channel turn. Done when an allowlisted owner mention
   gets a reply in the right thread and tests show that the turn cannot read private history,
   memory or files, use tools, MCP, sudo or ambient credentials, or submit a privileged proposal. Test
   that pending external sharing blocks intake and that a channel becoming externally shared
   during a turn blocks its reply. Test that an unknown status blocks posting. Follow-up
   turns still require an explicit mention in v1.
6. **Coworker mentions.** Extend eligibility in the Slack adapter and reuse the restricted
   runner and channel checks from job 5. Done when a second alt account can get a scoped
   answer and tests show that requests cannot reach owner state, tools or other destinations.

After the pilot, schedule files, private overview and each new approval workflow as separate
jobs. Files use `telegram_files.py`, `tg-send` and the Slack adapter, with a round-trip under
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
