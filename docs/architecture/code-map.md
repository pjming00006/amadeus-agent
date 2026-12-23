# Code map

Part of the [architecture reference](../ARCHITECTURE.md). Paths are relative to the repository root.
See the [glossary](../GLOSSARY.md) for shared context and [where to look](../GLOSSARY.md#where-to-look).

```
terraform/bootstrap/        state bucket (local state, run once)
terraform/modules/<name>/   reusable modules: versions.tf, variables.tf, outputs.tf, files split by concern
terraform/envs/<env>/       root modules: backend.tf, providers.tf (local.tags), main.tf, variables.tf, outputs.tf
                            prod = agent host (+ daily DLM snapshots of the data volume) + wake bot (+ optional GPU model
                            box, modules/gpu-model, off by default; envs/prod/tests: offline `terraform test` plans);
                            account = account-wide guardrails (budget alerts);
                            deployer = Telegram /deploy (CodeBuild + boundary for prod roles), laptop-only;
                            modules/deployer/deploy_notice.py: the ✅/❌ deploy result message (reads agentctl's
                            RA_DEPLOY restart lines);
                            modules/deployer/check-commits.sh + web-flow.gpg: deploys only commits GitHub made
                            (web merges), `make deploy-allow` lets others through; fails closed
                            on a rewritten main (`make deploy-mark` after a laptop deploy; ARCHITECTURE §6)
                            modules/deployer/check_host_telegram.py checks saved prod plans in CodeBuild and
                            scripts/apply-prod.sh (laptop) to preserve the host's Telegram IAM restriction
host/bin/agentctl           provider-agnostic control script (runs on the box)
host/providers/<name>/      provider.sh implementing provider_install|login|status|serve
                            (optional: provider_last_activity for idle stop, provider_chat for Telegram,
                            provider_features for images/documents/usage;
                            provider_chat prints {"session_id","text","error"} (+ optional "metrics" for
                            the turn trace event, lib/tracing/tracing.py; "texts" with RA_REPLY_TEXTS=1: owner chat
                            turns, whose reply is all of them, and dev-job reviews) and, on a usage limit,
                            "limited": true + "resets"; see agentctl's header;
                            ACCOUNT_ENV/ACCOUNT_DIR/ACCOUNT_CREDENTIALS + provider_account_setup for a non-default account)
host/providers/<name>/cli-pin.json  the CLI's pinned version + sha256s (scripts/cli-pin.py, make cli-pin; installed
                            only through common.sh pinned_download; .github/workflows/cli-pin.yml checks weekly)
host/providers/<name>/usage.py  optional: usage-limit windows for Telegram /usage (contract in lib/usage_limits.py)
host/providers/<name>/cost.py   optional: how its turns are priced (cost kind, token meaning, own price(); contract in
                            lib/tracing/turn_cost.py)
host/providers/claude/route_trace.py  appends redacted event summaries for Claude's unverified ordered failures
host/providers/<name>/mcp.py    optional: writes MCP servers + tool approvals into the CLI's config (lib/mcp_host/mcp_sync.py)
host/providers/<name>/retention.py  optional: the CLI's raw session logs in one account dir and how to turn its own
                            cleanup off (lib/raw_log_retention.py); local and deepseek load codex's
host/providers/local/       Codex on the model gateway (docs/architecture/local-provider.md): sources codex/provider.sh,
                            own CODEX_HOME (.codex-local), gateway_config.py (the [model_providers.ra-gateway] table),
                            "unavailable" -> the bridge's automatic fallback; USES_MODEL_GATEWAY=1 (agentctl
                            gateway_providers: installed only while model_gateway = on)
host/providers/deepseek/    the local provider under another name (sources it; LOCAL_AGENT/LOCAL_ALIAS_DEFAULT/
                            LOCAL_ALIASES): DeepSeek aliases on the gateway, .codex-deepseek, full prompt
                            (docs/architecture/deepseek-provider.md)
host/lib/                   generic helpers at the top; the rest in packages (`from chat import telegram_api`,
                            host/lib on sys.path): chat/ (bridge + Telegram), devjobs/ (dev jobs, PRs, GitHub),
                            mcp_host/ (MCP servers), tracing/ (traces, turn records, task report), prompts/ (*.md)
host/lib/cli_guard.py        prepares the agent CLI stubs used by dev and review sessions
host/lib/common.sh          shell helpers every provider.sh gets (setting, workdir, memory_dir, files_dir,
                            account_dir, share_into)
host/lib/needrestart.conf   -> /etc/needrestart/conf.d (agentctl install): needrestart never restarts our units;
                            host apt-get runs only via agentctl apt_get / mcp_runtime.apt_get (NEEDRESTART_MODE=l)
host/lib/accounts.py        login accounts (agent_settings.accounts): the one (provider, account) -> env resolver (CLAUDE_CONFIG_DIR,
                            CODEX_HOME via provider.sh ACCOUNT_ENV/ACCOUNT_DIR), pick/from_env, logged_in.
                            No host-wide "active" account: each chat selects a profile (chat_selection.py)
                            Every caller uses it; never hard-code ~/.claude or ~/.codex (a test greps for it).
                            provider_script/start_chat: the one way Python calls provider.sh functions
host/lib/job_routes.py      plans background attempts from stable destination IDs and explicit job selections;
                            preflight checks, route traces and shared Telegram ordering (docs/architecture/routing.md)
host/lib/route_dispatch.py  the one fallback dispatcher: plan() / saved() build each entry's candidate chain, dispatch()
                            walks it and advances only on a replay-safe refusal (tests/test_route_dispatch.py)
host/rootlib/ra_common/destinations.py   built-in destination registry (from the account list) and ID validation, bundled with the wake bot
host/rootlib/ra_common/account_list.py   the install's login account names (agent_settings.accounts in config.json), default first
host/bin/agent-capabilities read-only JSON reports by built-in destination ID, also shown under /agent
host/lib/model_capabilities.py shared typed settings vocabulary and read-only provider adapters; observed context
                            windows per profile and the chat compaction point
host/providers/<name>/capabilities.py capability facts and observed launch settings; chat_launch maps the chat
                            compaction point to the CLI (docs/architecture/chat-compaction.md)
host/providers/codex/rollout.py  the context window, last call size and model from a Codex session's rollout file
host/lib/chat/capability_card.py Telegram capability card backed by the same reports
host/lib/named_profiles.py  root-approved profile catalog for routing, capability reports and launch defaults;
                            ra_common/agent_profiles.py owns the on-disk format and retired IDs
host/lib/chat/chat_selection.py  chat profile resolution, /new selection, legacy state mapping and /agent readiness
host/lib/chat/chat_titles.py     which chat a turn is in: "[Chat: private]" / '[Chat: group "<title>"]' under "[Now: …]"
                            (getChat, cached); known() groups for `agent-tasks chats`
host/lib/chat/chat_kind.py       group or private chat? the neutral port host code asks (is_group, is_group_text,
                            is_group_int, is_private, group_id, saved_group_id); answers with the platform's id rule
                            (Telegram's today)
host/lib/chat/telegram_chat_ids.py  Telegram's chat id rule for chat_kind: a group's id starts with "-", a private chat's
                            is all digits
host/lib/chat/dev_chat.py        /devchat here|off: group for job notices, PR sync cards and failed-job turns.
                            Delivery checks owner membership.
host/lib/devjobs/dev_job_cards.py   /jobs, /job and agent-dev list/show: one card per job (local time, durations, full title)
host/lib/devjobs/dev_job_routing.py   dev profile readiness and replay-safe first-turn fallback
host/lib/chat/chat_reply.py      provider_chat reply parsing (parse_reply, usage_limit, structured: a chat turn's
                            "texts" as a Reply, final + deduped process; capped_process) + the NO_UPDATE rule
host/lib/chat/chat_turn.py       the bridge's running Turns (one per chat, so /new can stop it; current_turn() per worker) + collect()
host/bin/ra-settings             Show settings, apply verified display requests or ask for approval
host/rootlib/ra_common/user_settings.py  Settings registry and conditional S3 storage shared by Lambda and host
wake-bot/src/settings_runtime.py  Read owner settings and guard schedule, repo and GPU admission
wake-bot/src/settings_host.py     Fence host proposal admission and read signed pending counts
wake-bot/src/telegram_settings.py  Settings commands, signed agent requests and owner decisions
wake-bot/src/cards.py           Send port for owner cards, command replies and notices: the neutral card and tap model
                                (adapter picked by platform: cards.ADAPTERS; a bare chat id is Telegram's; none: refused)
wake-bot/src/telegram_cards.py  Telegram adapter for the send port: buttons, taps, replies, long-answer split, group check, moved notice
wake-bot/src/bridge_taps.py     The bridge's own buttons (chat, joblease, gcard, todo) on the neutral tap: checks, queue, wake
wake-bot/src/chats.py           Task destinations: platform + opaque chat id, their stored form and the chat-lookup port
                                (adapter picked by platform; none for a platform without one)
wake-bot/src/telegram_chats.py  Telegram adapter for chat lookups: id rules, title, membership, state, a replaced group's new id
wake-bot/src/inbound.py         Incoming chat events: message, reaction, bot membership, group with a new id
wake-bot/src/inbound_rules.py   Rules for incoming events: who is allowed, command or chat, what is queued, recorded, refused
wake-bot/src/reasoning_control.py  explicit reasoning commands and leading owner requests
wake-bot/src/telegram_inbound.py  Telegram adapter for incoming events: update fields, chat types, media, download limit
wake-bot/src/tasks.py           Rules for tasks, to-dos and follow-ups: limits, confirm, what may fire, cards
host/rootlib/ra_common/loop_events.py  dev job and Subscription lines in the activity log: the details root writes
                                (ra-turn note job|sub, end sub, check job) and the Feed's reading of them
host/rootlib/ra_common/overrides.py  owner overrides on a PR's review findings: root's signed record per clone and PR
host/rootlib/ra_common/grants.py  task grants (checkin.create) and Subscription grants (pr.review, loop.extend), set at creation.
                                Root reads it and Terraform packages it as grants.py in the wake bot
wake-bot/src/schedule_store.py  Stored schedules: the neutral record, the store port and its two errors
wake-bot/src/eventbridge_schedules.py  EventBridge Scheduler adapter for stored schedules, and migrate_one_time
host/lib/chat/settings_barrier.py  Per-chat wait for setting changes, with a 10-second limit
host/lib/chat/chat_album.py      Telegram albums (one update per photo, same media_group_id) -> one bridge turn
host/lib/host_config.py     shared Python helpers: config.json (default agent, settings, chat_fallback),
                            the shared Terraform provider cache (tf_plugin_cache; the Makefile's default),
                            /etc/remote-agent/env defaults for CLIs, boto3 clients + /<name>/chat config (bot_token,
                            chat_users), time zone,
                            log(), atomic JSON state writes. Use it, don't copy (agentctl runs its fallback_providers)
                            (except root-owned ra-* tools and idle_stop.py, which run without host/lib on sys.path)
host/lib/host-tools.json    optional command-line bundles and their Ubuntu packages, read by Terraform and agentctl
host/rootlib/ra_common/instance_switches.py root-owned per-install module policy for host and root tools
host/systemd/remote-agent-channel-check@.service checks channel policy before systemd loads channel credentials
host/lib/prompts/channel-independent.md host tool guidance when Telegram is explicitly off
host/lib/shared-memory.sh   one ~/agent-memory + INSTRUCTIONS.md for all agents (agentctl install; contents stay private)
host/lib/agent_memory.py    memory rules (agent-memory.md) for providers without provider_native_memory
host/lib/prompt_profile.py  full | lean prompt per provider (PROMPT_PROFILE in provider.sh, agent_settings.<agent>_prompt_profile):
                            lean = prompts/agent-tasks-lean.md + agent-memory-lean.md (local: small context window);
                            both load only the core: each tool's rules are prompts/host-tools/<name>.md, read on demand
host/lib/prompts/host-tools/checkins.md guidance for setting a one-time question about the owner's plan
host/lib/prompts/host-tools/recall.md when to search earlier turns with `recall` (vs `activity`)
host/lib/prompts/host-tools/loops.md when to add, update and close Open loops items with `loops`
host/lib/prompts/host-tools/pr-subscriptions.md when to follow a PR from a conversation with `pr-sub`
host/lib/prompts/pr-subscription.md  a read-only PR Subscription Feed turn: -facts.md (note, PR, event, compare
                            range), -data.md (untrusted PR text and findings)
host/lib/prompts/pr-subscription-review.md  the exact reply offered only for an eligible pr.review event
host/lib/prompts/owner-overrides.md  the owner overrides text: the PR comment and the block in dev, review and event turn prompts
host/lib/prompts/dev-job-overrides-changed.md  the follow-up when the overrides changed during a fix round
host/lib/prompts/pr-subscription-extend.md  the EXTEND_LOOP choice offered only for an eligible loop.extend event
host/lib/git-hooks/         pre-push: the guard that refuses pushes to main/master in the owner's clones (agent/* +
                            PRs instead; a guardrail, not a security boundary; a refusal is traced, git.push_refused,
                            via `tracing.py action`); install-pre-push.sh puts it in a clone
                            as the agent (agentctl clone, and every agentctl install for root's repo list), keeps
                            another pre-push as pre-push.local, holds EXEMPT (repos that push main on purpose)
host/lib/raw_log_retention.py  nightly raw CLI log prune (systemd/remote-agent-raw-log-retention.timer, no LLM):
                            sessions older than raw_log_retention_days in every account dir, via
                            providers/<name>/retention.py; sets Claude's cleanupPeriodDays to 3650 (cli-settings)
host/lib/memory-backup.sh   nightly git backup of ~/agent-memory into ~/workspace/remote-agent-memory (push, never
                            force; secret-looking files held back); systemd/remote-agent-memory-backup.timer, no LLM;
                            seeds README.md from agent-memory-readme.md (memory format + boundary, any agent CLI)
host/lib/chat/text_turn.py       authenticated channel text, destination and message reference contract
host/lib/chat/slack_bridge.py    owner mention startup, Socket Mode intake and restricted turn worker
host/lib/chat/slack_api.py       Slack identity, channel eligibility and thread delivery
host/lib/chat/slack_state.py     SQLite mention dedupe, thread context and delivery progress
host/lib/chat/json_http.py       fixed-host HTTPS JSON requests for Slack and the text model
host/providers/openai_text/completions.py  stateless text inference for the Slack pilot
host/systemd/remote-agent-slack.service   opt-in always-on Slack service and private state
host/lib/chat/telegram_bridge.py Telegram chat bridge startup: config checks, the Telegram channel, then the queue loop
host/lib/chat/chat_bridge.py    platform-neutral queue loop (Bridge): SQS poll, dispatch, delete; ticks the chat features
host/lib/chat/turn_core.py      platform-neutral turn core: chat state, run_agent, handle, chat_turn, usage-limit notice, tasks
host/lib/chat/reply_prefix.py   interactive reply labels, launch effort and recognition in quotes
host/lib/chat/markdown_inline.py Markdown escapes and emphasis for reply rendering and screening
host/lib/chat/markdown_table.py Markdown table detection and row splitting for reply labels and rendering
host/lib/chat/reasoning.py      conversation and one-turn reasoning settings, launch status and notices
host/lib/chat/__init__.py        chat package and host notice adapter selection
host/lib/chat/telegram_api.py   outbound Bot API client for the Telegram adapter
host/lib/chat/owner_notice.py   host notice protocol, logical chat destinations and delivery results
host/providers/claude/progress.py  public Claude text from partial and completed assistant blocks
host/providers/codex/app_server.py one interactive Codex App Server turn over stdio, including gateway runs
host/providers/codex/progress.py   public messages from Codex exec and App Server events
host/lib/chat/provider_progress.py  pass CLI output to the final parser and copy public progress to the turn
host/lib/chat/public_text.py    shared screening for previews and Earlier messages
host/lib/chat/live_reply.py     interactive preview lifetime and provider event reader
host/lib/chat/telegram_preview.py  private drafts and editable group previews with Stop
host/lib/chat/turn_channel.py   what a chat platform must do for agent turns: the notice protocol plus answers and downloads
host/lib/chat/telegram_failures.py Bot API response checks and retry rules for the host, wake bot, setup and CodeBuild
host/lib/chat/chat_history.py    rolling chat history (bridge): /chats titles and whether a conversation is worth parking
host/lib/chat/chat_handoff.py    Switch model ▸ on every answer: the profile menu, the handoff pointer, and the history from
                            the transcript store that the next message carries (bridge_handoff, turn_core.chat_turn)
host/lib/chat/chat_delivery.py   stored chat delivery, shared fallback line and reason-code traces
                            (mail, dev, tasks, follow-ups, to-dos, job investigations, decision turns);
                            daily fallback reports to the wake bot and existing migration retries
host/lib/chat/chat_files.py     photos/documents from the chat platform (Telegram for now) -> ~/files/YYYY-MM-DD/ (untrusted, path to the agent);
                            provider_features vocabulary (images documents usage) and the /agent feature table
host/lib/chat/email_relay.py     bridge: hands the Lambda-signed email approval to `sudo ra-email --approval`
                            (and a Drive share approval to `sudo ra-drive --approval`, an app request to
                            `sudo ra-app --approval`, a calendar change to `sudo ra-calendar --approval`,
                            /homeline and home-line taps to `sudo ra-homeline --approval`)
host/lib/file_policy.py     which local files may leave the host (executables, scripts, secrets by name/location):
                            tg-send and ra-drive put share it (ra-drive imports it only after dropping to the caller)
host/lib/web_rules.py       the page safety rules every browser shares (URLs, fields, clicks, bot checks, untrusted
                            page text): the browser server and laptop-browser ("host_lib"), the Mac's agent-browser
                            daemon (copied by its install)
host/lib/browser_trace.py  request-local trace ID and atomic outbox writes for the two browser MCP services
host/lib/trace_id.py       trace ID validator shared by host tracing and the browser MCP bundles
host/lib/laptop_mcp_auth.py   local bearer for the laptop-browser MCP server (install credential, agent headers,
                            HTTP request checks); docs/architecture/laptop-browser.md
host/lib/site_ladder.py     the web ladder's per-site memory (fetch -> browser -> fullbrowser -> home -> laptop -> owner; host names,
                            levels, results only); CLI host/bin/site-ladder, rule host/skills/web-ladder
host/lib/chat/notice_format.py   platform-neutral system-message text: notice(), BUTTON, md_escape(), shorten(),
                            compact_duration() (docs/STYLE.md; mirrored by wake-bot/src/tgfmt.py)
host/lib/chat/telegram_format.py agent replies' Markdown -> Telegram HTML (send(markdown=True); plain-text fallback);
                            title_entities() and card_html() draw notices and Markdown cards for Telegram
host/lib/chat/telegram_groups.py  Telegram pins, chat and member lookups, migration and named groups
host/lib/chat/telegram_notices.py Telegram notice delivery, file uploads, agent answers and file downloads
host/lib/chat/chat_quotes.py     replied-to/quoted message ("reply_to" from the Lambda's telegram_inbound.quote_of) -> prompt prefix
                                queue text intake, reply routing and sending a turn's answer through its channel
host/lib/chat/text_turn.py       scoped text turn identities and message references
host/lib/chat/chat_reactions.py  the owner's emoji reactions (Lambda: message_reaction, private + groups, no wake) -> kept per conversation,
                            context lines in front of its next turn
host/lib/chat/chat_decisions.py  the owner's decisions on the agent's requests (pushed by the Lambda's activity.push(), plus
                            reads of the activity log, and a catch-up read before each chat turn; origin conv in the request's
                            "proposed" details) -> context lines for that conversation (chat_reactions.add_line), or
                            one rate-limited turn for --notify-agent requests / failed deploys (lib/prompts/decision-wake.md)
host/lib/chat/overview.py        the pinned overview in the owner's private chat (/overview on|off): waiting approvals
                            (activity log, no sudo), PR cards, dev jobs, tasks due; edited on change (tick), debounced
host/lib/chat/group_cards.py     owner-authorized group conversation pins: lifecycle, menus and scoped quota cache
host/lib/chat/todos.py           the owner's fired to-dos (agent-tasks create --todo): one occurrence per (task, due) in
                            todos.json until cleared, card text, Clear button; written only by group_cards' worker
host/lib/chat/chat_elsewhere.py  "[Feed since …]": other chats' tasks/jobs/deploys/emails since a conversation's last
                            turn, from activity reads only (dev jobs and Subscriptions included: ra_common/loop_events)
host/lib/board/__init__.py  Open loops (docs/architecture/open-loops.md): one global list of what is in
                            progress, waiting, not to be touched or unfinished, shared by every owner conversation
host/lib/board/store.py     its items (id, text <= 200, author, space label, created/updated), expiry from the last
                            update (board_owner_ttl_days / board_agent_ttl_days), order and cap, which turn kinds may write
host/lib/board/context.py   its one turn-context provider: the "[Open loops …]" block in front of an owner turn
host/lib/chat/board_share.py     asks the adapter about Open loops and the Feed switch for this conversation
host/lib/chat/telegram_board.py  Telegram's answer: every owner chat (private or group) shares it
host/lib/chat/conversations.py   each chat's conversations (current inline + parked) and message_id index: reply-to-switch
host/lib/chat/gpu_wake.py        before a turn of an agent whose provider_features says "local-model": `sudo ra-gpu
                            status`, one warming-up notice, `sudo ra-gpu start --wait` (then RA_GPU_READY=1), or
                            "unavailable" (the same fallback as provider_chat's)
host/lib/chat/gpu_idle_notice.py the GPU box's idle-stop heads-up (bridge tick): last self-hosted model_call (traces/models)
                            + agent_settings.gpu_idle_stop_minutes -> one notice to the owner max(1, idle/5) min
                            before the box stops itself, once per idle period, only while ra-gpu says healthy
host/lib/chat/gateway_budget_notice.py  private Telegram notice on the first hosted model budget refusal each day
host/lib/chat/chat_idle.py       idle-conversation notice (chat_idle_notice_minutes) and size nudge: a line edited onto
                            the last reply, under its New Conversation / Switch model ▸ pair (no notification; silent
                            card with the pair as fallback)
host/lib/chat/bridge_controls.py Bridge mixin: slash commands (/new, /here, /where...), the button handlers, idle_tick
host/lib/chat/bridge_handoff.py  Bridge mixin: Switch model ▸ handlers (the profile menu and Back on the tapped answer,
                            the profile tap that switches with a handoff pointer: lib/chat/chat_handoff.py)
host/lib/chat/bridge_buttons.py  host button taps (stay, go, new, switch_menu/back/model, retry/decide/
                            release job, PR sync, capabilities): one neutral entry (handle) and one ACTIONS table:
                            barrier, thread, answer, owner-only, delete, and reply (the buttons on every answer:
                            reply_buttons())
host/lib/chat/bridge_workers.py  Bridge mixin: MAX_TURNS (2) worker threads: one turn per chat in order, different chats
                            at once, task turns never the last slot, a read-only turn alone; drain() on SIGTERM
host/lib/tracing/__init__.py        tracing package
host/lib/tracing/memory_files.py   names of the shared agent-memory files a tool call touched (memory_files,
                            memory_op in tool events; Claude file tools, shell commands, Codex file changes)
host/lib/tracing/tool_markers.py   tracks Claude tool call starts until they finish or are recorded as unfinished
host/lib/tracing/tracing.py         trace ids (RA_TRACE_ID, kept through sudo for ra-*), turn events + tg-send's action
                            events -> /srv/agent/traces/turns/; the root ra-* tools write actions/ with
                            host/rootlib/ra_common/trace.py; tool events -> tools/ (tool_event, shell_programs),
                            built by providers/claude/tool_hook.py (hooks) and providers/codex/tool_trace.py (exec --json),
                            denied/unfinished calls too (lib/tracing/tool_markers.py: Claude's start markers in tools/.pending,
                            turned into events at Stop/SessionEnd or by `tracing.py flush-pending`);
                            schema + privacy rule (metadata only) in ARCHITECTURE "Tracing"
host/lib/tracing/turn_cost.py      a turn's total_cost_usd, cost_kind and cost_status: the CLI's cost, a provider's cost.py
                            or the price data (gateway/model_prices.json, gateway/models.json); docs/architecture/cost.md
host/lib/tracing/trace_analytics.py `agentctl traces install|build|report|sql`: pinned duckdb venv (agent user),
                            builds host/analytics (models in file order, then checks), weekly summary
                            (bold label -> value, no tables)
host/analytics/             plain DuckDB SQL over the trace JSONL: models/NN_<name>.sql, staging (stg_turns/actions/
                            tool_calls; turns/ actions only from the agent families listed in 02_stg_actions.sql) ->
                            fct_traces -> mart_daily_agent_metrics; mart_recall_daily (recall.* actions);
                            mart_memory_files (memory files in tool events);
                            CI marts read ci.run from the files with a typed meta;
                            checks/NN_<name>.sql: not_null/unique/accepted_values per model;
                            hash-locked requirements.txt (duckdb only);
                            warehouse in /srv/agent/traces/warehouse/ (ARCHITECTURE "Tracing" > "Analytics")
host/lib/idle_stop.py       bridge's last-turn marker: owner activity for idle-check + task_idle_stop_minutes clock
host/lib/awake_holds.py     keep-awake holds of the host's own services (bridge: turns queued/running; jobs worker:
                            running jobs): ra_common/awake.py sync() + a trace event per hold start/end
host/lib/task_preferences.py  scheduled task settings schema and display, shared with the wake-bot zip
host/lib/execution_settings.py  pure per-attempt resolver and versioned execution configuration fingerprint
host/lib/chat/task_execution.py  scheduled launch policy, capability identity and result notes
host/lib/task_alerts.py     scheduled-task failure emails (run_task's Run: Telegram notice first, then `sudo ra-email`
                            on a thread; 1/task/hour, 5/day) + the tasks-seen registry and failure records
host/lib/chat/transcript_record.py builds completed turn records and calls the root append helper
host/lib/chat/recall_shadow.py   samples earlier shared turns and ranks them for first-turn measurements and local replay
host/lib/chat/unattended_turn.py one unattended bridge turn (scheduled task, follow-up, forwarded email, failed-job
                            investigation): walks its chain through route_dispatch, NO_UPDATE, labeled reply, parked conversation
host/lib/chat/mail_turns.py      forwarded email with an owner's note (or the owner's own email) -> one task-like bridge
                            turn: reads ra-mail's spool (/srv/agent/mail-turns, root:agent), done-state, prompt from
                            lib/prompts/mail-turn.md; also sends ra-mail's "❌ Email refused" heads-ups (.notice.json)
host/lib/peer_keyboard.py   correspondent card labels and callback letters, included in the wake-bot zip
host/lib/devjobs/job_failures.py    failed dev job -> one read-only investigation turn: worker spools the job id, the bridge
                            checks the job record, resumes the queuing conversation (job["origin"], RA_CONV_ID) or a
                            fresh one; prompt lib/prompts/job-failure.md (job data in an untrusted block, fresh tag per run);
                            per-job/per-day caps; Retry button re-queues once; read-only enforced via turn_record.py;
host/lib/devjobs/pr_subscriptions.py  Subscriptions (docs/architecture/pr-subscriptions.md): the store, root-signed set up
                            from the owner's chat turn, the PR facts of each pr_sync scan and a job's step facts
                            (loop_facts), the PR pinned with root, activity lines through root (ra-turn note sub),
                            which the Feed reads
host/lib/devjobs/pr_sub_feed.py       a Subscription's reading side: the loop facts after its cursor, matched by repo + pinned
                            PR or by job, grouped into one event, one delivery at a time (pending / delivered / failed)
host/lib/devjobs/loop_facts.py        the loop facts' producers (PR push / ready / merged / closed after each scan; a job's
                            step, review and PR link from the worker, retried at its next step) and reader
host/lib/devjobs/pr_sub_context.py    Subscription wording for the Feed and host-managed Open loops items
host/lib/devjobs/loop_content.py      the content under the activity log's job and Subscription events: full review
                            findings by job, round and head from the job's review_reports, a step's summary and
                            check from its step_reports; a result's summary; read by `agent-dev findings`
host/lib/devjobs/pr_overrides.py      records owner overrides (agent-dev override), posts the PR comment, renders the one text
                            the comment and every prompt use
host/lib/devjobs/outside_review.py    takes a marked GitHub review by an agent outside this host: checks the head, grades the
                            findings, keeps the record and logs the fact
host/lib/devjobs/pr_sub_binding.py    identifies the PR for --pr, --job or --branch and verifies worker matches
                            during rescans and delivery
host/lib/devjobs/pr_sub_prompt.py     formats PR events, job progress and review reports for subscription turns
host/lib/devjobs/pr_sub_turns.py      PR Subscription Feed, FYI card with Revoke, one read-only "prsub" turn per event in
                            the subscribing conversation, a separate command for a granted review of the pinned head,
                            session resume and failure notices, NO_UPDATE, Revoke
host/lib/tracing/turn_record.py     the bridge's side of root's turn records: accounts.start_chat has `sudo ra-turn begin`
                            record a jobfail/followup turn before the prompt goes in (a jobfail turn that can't be
                            recorded doesn't run); current()/read_only() for agent-dev and agent-tasks (not RA_TASK_KIND);
                            in_bridge_turn() for `loops` (an owner chat turn vs a dev job or other session)
host/lib/task_schedule.py   the host's one schedule expander (at/rate/cron firings, next run, plain words); the
                            Lambda's tasks.py can't be imported here (separate zip), a test keeps them in step
host/lib/tracing/task_report.py     weekly scheduled-task health email (systemd/remote-agent-task-report.timer, no LLM):
                            expected runs vs the trace files -> ok / failed / missing per task
host/lib/host_status.py     Telegram /host report (answered by the bridge's fast path)
host/lib/usage_limits.py    Telegram /usage report (fast path; loads providers/<name>/usage.py lazily)
host/mcp/servers/<name>/    shared MCP servers, one dir each: server.json (+ package-lock.json / requirements.txt
                            from scripts/mcp-lock.sh; a node server's own Python env: "python" +
                            python-requirements.txt -> {python}); runtimes.json pins Node + the stdio bridge. docs/MCP.md
                            browser/: our own server (server.py + browser_core.py; Playwright + a sha256-pinned
                            Chrome Headless Shell and full Chrome via "downloads" (scripts/chromium-pin.sh bumps
                            both), their own sandbox on via "chromium_sandbox" (AppArmor userns profiles, checked
                            every start), egress through lib/sandbox_net.py via "host_lib";
                            full_browser.py: the full-browser level, full Chrome headed on a private Xvfb, one
                            retry of a blocked page (scripts/browser-experiment/: the measurements behind it);
                            home_line.py: budgets + the Mac hop for a blocked page, see host/bin/ra-homeline)
                            google-hotels/server.py: stdlib stand-in for stays' sdist-only `ratelimit`
                            ("omit"), then stays' own stdio server
                            laptop-browser/: our own server (server.py + laptop_core.py), off by default: the
                            laptop_* tools drive the owner's laptop agent Chrome (laptop/agent-browser) over the
                            tailnet (ra-homeline --install: credential + drop-in; --spool-laptop: its outbox ->
                            trace events + activity); docs/architecture/laptop-browser.md
host/gateway/               the model gateway (docs/architecture/model-gateway.md): models.json (aliases -> backends),
                            model_prices.json (list prices for models CLIs call directly: turn costs),
                            litellm.json (the pin + "omit") -> requirements.txt (hash-locked: scripts/mcp-lock.sh gateway)
host/lib/gateway/           model_gateway.py (root: install from agentctl, config from agent_settings, root-only keys
                            via `make gateway-secret`, status/brief, client file for harnesses), gateway_hooks.py
                            (inside LiteLLM: client-key auth + routes, alias refusals, model_call trace events in
                            traces/models/), gateway_budget.py (private hosted-model spend ledger),
                            gateway_pricing.py (schedules shared with the DeepSeek spend report), egress.py
                            (ra-gateway-egress: the hostname-allowlist proxy, sandbox_net);
                            units systemd/ra-gateway.service + ra-gateway-egress.service; off unless model_gateway=on
host/lib/gateway/__init__.py        model gateway package
host/lib/gateway/egress.py         runs the gateway's hostname-allowlist proxy
host/lib/gateway/gateway_budget.py records daily hosted-model spend
host/lib/gateway/gateway_limits.py serves hosted budgets over the gateway settings socket
host/lib/gateway/gateway_hooks.py handles client authentication, routing and model call tracing in LiteLLM
host/lib/gateway/gateway_pricing.py pricing schedules shared by metering and spend reports
host/lib/gateway/model_gateway.py  installs the gateway and reports its status
host/skills/<name>/         agent skills (SKILL.md + scripts/); lib/skills.py copies them into every provider with
                            SKILLS_DIR in provider.sh (agentctl install). The repo is the source of truth
host/lib/skills.py          installs repo skills into provider skill directories
host/systemd/remote-agent-mcp-check@.service  checks instance policy before shared MCP units load credentials
host/lib/mcp_host/__init__.py       shared MCP server package
host/lib/mcp_host/mcp_apparmor.py    AppArmor userns profile for a server's pinned Chromium ("chromium_sandbox"; mcp_runtime install)
host/lib/mcp_host/mcp_registry.py    loads + validates the registry; mcp_runtime.py installs (root) and runs them as
                            ra-mcp@<name> (systemd/ra-mcp@.service, 127.0.0.1 only); mcp_sync.py registers them
                            in every account via providers/<name>/mcp.py (sync/registered), only its own entries
host/lib/mcp_host/mcp_runtime.py    installs, runs and probes local MCP servers
host/lib/mcp_host/mcp_sync.py       registers shared MCP servers in provider accounts
host/bin/agent-tasks        lets agents schedule tasks via the wake-bot Lambda (always disabled until the owner's Confirm;
                            except `followup`: bounded one-time check-backs, active at once with an FYI + Cancel);
                            every request carries the turn's chat platform (RA_PLATFORM, default telegram)
host/bin/deploy-logs        on the host: read Telegram /deploy build logs (read-only) to debug a failed deploy
host/bin/activity           on the host, no sudo: the owner's activity log, read-only (every approval, tap and
                            Telegram command, deploy results): this host's root-written half + the Lambda's
                            S3 half, merged, local time (ra_common/activity.py; ARCHITECTURE "Activity log",
                            "Writers": the one helper per writer, all through activity_event.make)
host/bin/loops              on the host, no sudo: list / add / update / close Open loops items (JSON); who may
                            write from root's turn record; metadata-only loops.* actions
host/bin/pr-sub             on the host, no sudo: subscribe / list / cancel a Subscription (JSON on stdout only);
                            only in the owner's chat turn (root signs); metadata-only pr_sub.* actions
host/bin/recall             on the host, no sudo: search / day / show the protected transcripts (what was said in earlier
                            turns), read-only, output as untrusted data, metadata-only recall.* actions
                            (docs/architecture/chat-channels.md "Searching transcripts")
host/bin/ra-sandbox         third-party GitHub repos (tier 1): fetch (pinned, credential-free), review (static
                            checklist, lib/sandbox_review.py), run in bubblewrap (no host secrets, loopback-only
                            netns; --net on = lib/sandbox_net.py proxy to public IPs :80/:443 via sandbox_relay.py)
host/lib/sandbox_net.py     egress proxy shared by sandboxed tools
host/lib/sandbox_relay.py   relays sandbox TCP connections to the proxy's Unix socket
host/lib/sandbox_review.py  builds the static review checklist for fetched code
host/bin/agent-dev          queue background dev ⇄ review jobs (PR per job; --continue an agent/* PR/branch; set remaining rounds or stop;
                            findings prints a job's stored review findings);
                            lib/devjobs/dev_jobs.py runs them (timeout/usage-limit salvage before cleanup; a new dev
                            session per fix round; generic job rules in lib/prompts/dev-job-rules.md + lib/prompts/review-rules.md,
                            repo rules from the target repo's AGENTS.md; GitHub App/PR-token identity + PR client
                            in lib/devjobs/github_auth.py; PR body + verdict parsing in dev_job_pr.py; --continue checks + salvage/
                            continue texts + new_job/origin in dev_job_recovery.py; lib/cli_guard.py:
                            RA_CLI_GUARD stubs so job sessions can't call other agent CLIs;
                            lib/devjobs/dev_job_sync.py: fresh-base checks, git first (zdiff3 + shared rerere, runner-started
                            merge), sync turns (lib/prompts/dev-job-sync.md: only the files still conflicting + main's
                            commits on them), the
                            runner's repo check after them (+ one fix turn, lib/prompts/dev-job-check-fix.md) and after
                            each dev/fix turn (turn_check, lib/prompts/dev-job-turn-check-fix.md), merge-only
                            reviews (lib/prompts/review-merge.md), final check, sync jobs;
                            lib/devjobs/dev_job_review.py: review turns, the verdict from the whole turn ("texts",
                            RA_REPLY_TEXTS) or one re-ask (lib/prompts/review-verdict.md), the PR review comment;
                            lib/devjobs/job_queue.py: queue_job (root signs every new job, `ra-turn sign job`) and
                            root_checked (the runner runs only jobs root checks, `ra-turn check job`, once each);
                            lib/devjobs/dev_job_steps.py: publish and review stages;
                            lib/devjobs/dev_job_worker.py: the worker loop (one thread per job, restart after a
                            deploy once no job runs);
                            lib/devjobs/dev_job_leases.py: parallel jobs (dev_jobs_parallel, default
                            2) on file-scope leases (agent-dev --scope): scheduler (repo + glob overlap, memory gate),
                            lease widen/pause at pushes and syncs, per-job jobs/active/<id>
                            markers (agentctl, ra-sleep, /host), per-repo git lock /tmp/ra-git-<repo>.lock;
                            lib/devjobs/dev_job_gates.py: open PR leases, --after dependencies and owner releases
                            (PR states from pr_sync rescans; job records stay signed while queued);
                            lib/devjobs/pr_sync.py: open agent/* PRs that conflict with main -> ONE card at a time (the
                            oldest by ready-for-review time; Sync / Ignore; stale cards edited "Out of date"),
                            checked on GitHub webhook rescans and at bridge start, never at job end or on a timer;
                            lib/devjobs/pr_validate.py: after each scan, `make validate` on main + each clean PR (merge-tree
                            checkout, one at a time, nice 10, cached per head+main SHA, waits on low memory during a job)
                            -> ONE silent status message per repo, edited in place; a newly failing PR notifies once)
host/lib/devjobs/__init__.py         background dev-job package
host/lib/devjobs/dev_jobs.py        executes the steps of each dev and review job
host/lib/devjobs/loop_controller.py selects the next step and tracks the first and active job IDs
host/lib/devjobs/loop_status.py     resolves loop and PR lookups and checks the target before a continuation
host/lib/devjobs/loop_recovery.py   verifies interrupted steps with root and repairs pending facts
host/lib/devjobs/dev_job_briefs.py stores and reads briefs by repository and branch
host/lib/devjobs/dev_job_gates.py   tracks PR-based scheduling gates and owner releases
host/lib/devjobs/dev_job_git.py     runs Git operations under repo locks and checks the vault policy before remote access
host/lib/devjobs/dev_job_leases.py  manages file-scope leases for parallel jobs
host/lib/devjobs/dev_job_pr.py      formats PR descriptions and parses review verdicts
host/lib/devjobs/dev_job_recovery.py saves work from interrupted jobs and prepares continuations
host/lib/devjobs/dev_job_review.py  runs review turns and collects verdicts
host/lib/devjobs/dev_job_diff.py    writes numbered diff pieces and receipts for full reviews
host/lib/devjobs/review_policy.py   selects review rules by path and grades structured findings
host/lib/devjobs/dev_job_steps.py   publishes job changes and coordinates review
host/lib/devjobs/dev_job_sync.py    checks the base branch and reconciles changes from it
host/lib/devjobs/dev_job_worker.py  claims and runs queued jobs
host/lib/devjobs/github_auth.py     selects the GitHub identity and provides the PR client
host/lib/devjobs/job_queue.py       queues signed jobs and serializes claims and cancellation; queued / done / failed
                            go to the activity log through root (ra-turn note job)
host/lib/devjobs/pr_sync.py         manages sync cards for open PRs with merge conflicts
host/lib/devjobs/pr_validate.py     runs and reports pre-merge checks for open PRs
host/lib/devjobs/ci_results.py      records GitHub validate attempts (main pushes and manual runs) and host pre-merge checks
host/bin/tg-send            agent sends a file to the owner's chat through RA_PLATFORM's notice adapter (Telegram today;
                            no sudo; refuses scripts, secrets, >50 MB, a platform with no adapter)
host/bin/site-ladder        agent's web-ladder memory: get/record/list/forget per site (no sudo; action events, metadata)
host/bin/ra-sleep           root-owned copy in /usr/local/bin: agent may sudo it (power off on request)
host/bin/ra-email           root-owned copy in /usr/local/bin: agent may sudo it (send-only Gmail to a root-owned
                            allowlist; anyone else only via a Lambda-signed Telegram approval; token, allowlist,
                            approval key, drafts in /srv/agent/secrets, root 0700)
host/bin/ra-mail            root-owned copy in /usr/local/bin: agent may sudo it (read the owner's DKIM-verified
                            forwards from the bot Gmail, mark them read; own gmail.modify token, one allowlisted
                            request function; attachments written as the caller to ~/mail/<id>/); `ra-mail archive`
                            (root only, systemd/remote-agent-mail-archive.timer: every 2 min + after boot) archives
                            them as the agent to ~/mail/archive/ and spools noted ones (and refusal heads-ups) for
                            lib/chat/mail_turns.py; `ra-mail refused`: refused ids, dates, fixed reasons (no content).
                            Registered peers use root-owned rules in ra_common/correspondents.py, owner-signed
                            taps in wake-bot email_approval.py and /mailchat routing in lib/chat/mail_turns.py.
                            Reply mappings (ra_common/delegations.py: ra-email records an approved peer send's
                            conversation, ra-mail reads back the sent Message-ID, matches a reply's In-Reply-To
                            only, `ra-mail delegations|close`): Resume Conversation card, turn prompt
                            lib/prompts/peer-mail-resume.md; docs/architecture/mail.md
host/bin/ra-drive           root-owned copy in /usr/local/bin: agent may sudo it (the bot account's Google Drive:
                            ls/find/info/get/put/mkdir/mv/copy/trash; own drive token; never deletes; every
                            share/link only via a Lambda-signed Telegram approval; append-only drive.log)
host/bin/ra-calendar        root-owned copy in /usr/local/bin: agent may sudo it (the OWNER's Google Calendar, own
                            token for their account: calendars/agenda/show/find/free; add/move/delete only via a
                            Lambda-signed Telegram approval, exact call, sendUpdates=none, no guests; calendar.log)
host/bin/ra-app             root-owned copy in /usr/local/bin: agent may sudo it (the owner's apps with secrets:
                            manifest-only verbs, run as ra-app-<app> in a systemd-run sandbox from an owner-approved
                            commit (root bare repo + own read-only deploy key). Reads and writes run immediately.
                            Writes take private options. Approve verbs and new commits require
                            a Lambda-signed Telegram approval; secrets in /srv/agent/secrets/apps/<app>/, output
                            redacted; manifest "egress": runs in their own netns, out only through lib/sandbox_net.py's
                            proxy with a hostname allowlist (as nobody, via sandbox_relay.py; agentctl install copies
                            both into ra_common); "watch": flagged paths on update cards;
                            ARCHITECTURE "Apps with secrets", "Repo trust tiers")
host/rootlib/ra_common/     the root ra-* tools' only shared code (stdlib): trace.py (action events), files.py
                            (root-only files, sudo caller, drop privileges, audit log), activity.py (the owner's
                            activity log: record()/from_audit() for every root tool, ra-sleep and agentctl, and
                            its reader), activity_event.py (its schema; byte-identical copy in the wake-bot
                            src/), text.py (hidden chars,
                            sizes, the untrusted-data block: ra-calendar, ra-github), approval.py (Telegram-approved requests: lock, rate slot, signed tap check,
                            Lambda invoke + chat config, request chat; every tool's only copy: a bot refusal
                            is Refused, exit 3, tests/test_root_approval.py), sealed.py (laptop-to-root secrets over SSM: DH + keystream;
                            ra-homeline; ra-email/ra-app keep their own copies for now),
                            google.py (OAuth setup with exact scopes: ra-email, ra-mail, ra-drive, ra-calendar;
                            HTTP without redirects: ra-calendar, ra-github, the older tools still have their own), history.py
                            (read-only --history/--status of approval requests from a tool's audit log), owner_tz.py
                            (the owner's zone: chat config "timezone", ra-mail), delegations.py (peer reply
                            mappings: ra-email, ra-mail), routes.py (job routing rules: ra-routes writes,
                            lib/job_routes.py reads); + sandbox_net.py/sandbox_relay.py,
                            copied from host/lib by agentctl install (ra-app egress), signed.py (host signature verification and root-signed agent-tasks
                            requests and dev jobs: ra-turn sign/check), awake.py (keep-awake holds and the idle
                            settings: agentctl idle-check, /host, ra-idle, lib/awake_holds.py), sent_ids.py
                            (Gmail ids of ra-email's sends: ra-mail skips the bot's own copy by id), turn.py (root's turn records:
                            ra-turn writes, kind_of()/refuse_side_effect() read). agentctl install copies it to /usr/local/lib/remote-agent (root:root 0755/0644,
                            swapped in whole) before the tools; each tool's loader block checks that path up to /
                            (root-owned, no symlinks, not group/other-writable) before importing it.
                            ARCHITECTURE "Root tools' shared code"
host/apps/<app>.json        ra-app manifests (schema: validate_manifest() in host/bin/ra-app)
host/modules/<module>/      optional ra-app manifests, agent guidance, setup, settings examples and tests
host/modules/accounting/    optional bookkeeping app with a fixed repository
host/modules/site/          optional website apps for traffic, chat controls and private short links
                            (siteLinks.json and siteLinks.md under apps/, setup in site-links.md)
host/bin/ra-repo            root-owned copy in /usr/local/bin: agent may sudo it (ask for a NEW private GitHub repo:
                            deploy key via agentctl repo-key, the wake-bot Lambda shows Create/Discard, creates it
                            on the tap with its Lambda-only admin token, then `ra-repo --created` clones it)
host/bin/ra-github          root-owned copy in /usr/local/bin: agent may sudo it (read-only PR status and issues of the
                            repos on root's list (agentctl clone: make repo-add, ra-repo): prs/pr/checks/logs/compare/issues/issue; root reads the GitHub App key or PR token
                            from SSM and mints a read-only one-repo token; GET only through check_request's fixed
                            endpoint list; output in an untrusted-data block; ARCHITECTURE "GitHub PR status")
host/bin/ra-turn            root-owned copy in /usr/local/bin: `begin KIND PID` records a bridge turn's kind in
                            /run/remote-agent/turns (only from the chat bridge's MainPID; lives exactly as long as
                            that process; no end verb), `status`; ra_common/turn.py matches callers by /proc
                            ancestry + service cgroup. During a jobfail turn ra-email/ra-drive/ra-calendar/ra-repo/
                            ra-app refuse side effects. `sign task|job` / `check job` (ra_common/signed.py): root
                            signs agent-tasks create/followup/move/edit (the Lambda requires it, origin_kind from root)
                            and new dev jobs only for turns that may ask, never for a process detached from its
                            turn; keeps its own copy of each signed job for `verify job` (the bridge's Retry
                            rebuilds from it). For Subscriptions, sign/verify/pin/note/end sub keep the binding,
                            observed heads, review eligibility and final PR event with root.
                            `control job` checks chat authority, `take job` checks stops and round changes,
                            `review job` records and verifies published review digests; `note job` writes a dev
                            job's queued / done / failed activity line, `check job` its start line
                            (ra_common/loop_events.py)
                            The bridge kills a turn's detached leftovers at its end
                            (turn_record.kill_strays) (ARCHITECTURE "Read-only turns")
host/bin/ra-gpu             root-owned copy in /usr/local/bin: agent may sudo it (the GPU model box: status/start
                            [--wait]/stop; root signs the request the wake-bot Lambda needs, src/gpu.py, signed.py
                            sign_gpu; no start from a read-only turn; runs ledger for today's hours; `stop
                            --host-shutdown` from systemd/remote-agent-gpu-stop.service at power-off, `refresh` from
                            idle-check; docs/architecture/gpu-model.md "Wake and stop")
host/bin/ra-routes          root-owned copy in /usr/local/bin: agent may sudo it (job routing rules in
                            /srv/agent/routing/routes.json, ra_common/routes.py: list; propose a change -> Approve /
                            Discard card, refused from email, scheduled, follow-up and jobfail turns (turn.py records
                            "mail" and "task" too); changed only by the owner's Lambda-signed /routes set|reset
                            (wake-bot routes.py) or Approve tap (email_approval KINDS "routes"))
host/rootlib/ra_common/transcript_scrub.py  shared secret-shape rules for the transcript writer (scrub_counted: + count)
host/rootlib/ra_common/transcript_format.py  shared transcript parsing, encoding and byte limits
host/bin/ra-transcript      root transcript append and 90-day pruning, in agentctl SERVICE_TOOLS
host/bin/ra-idle            root-owned copy in /usr/local/bin, sudo for the bridge only (agentctl SERVICE_TOOLS): the
                            owner's Lambda-signed /idle (wake-bot idle.py) -> ra_common/awake.py change(); --status
host/bin/ra-homeline        root-owned copy in /usr/local/bin: the browser's home line (docs/MCP.md "Home line"):
                            --status/--off for the agent; /homeline on|off and over-budget page approvals only via
                            Lambda-signed taps (wake-bot homeline.py + email_approval KINDS); --spool (root,
                            systemd/remote-agent-home-line.path) turns the browser's outbox into activity events and
                            approval cards; --spool-browser (root, remote-agent-browser-refusals.timer) drains
                            the separate policy refusal outbox; --setup/--install (owner: make home-line-setup, agentctl homeline):
                            Tailscale join + the browser's credential/drop-in. Budgets live in the browser
                            (host/mcp/servers/browser/home_line.py); the Mac proxy is laptop/home-proxy/
laptop/home-proxy/          the Mac end of the home line: home_proxy.py (stdlib CONNECT proxy on the Mac's Tailscale
                            address only; public destinations via sandbox_net.resolve; own caps), home-proxy.sh
                            (launchd agent: make home-proxy-install|uninstall|status)
laptop/agent-browser/       the laptop browser's Mac end: agent_browser.py (stdlib daemon: its own Chrome with a
                            dedicated --user-data-dir, CDP on 127.0.0.1, traffic through sandbox_net's proxy; API on
                            the Mac's Tailscale address for the host's IP + token, one session, caps, pacing,
                            web_rules + phase-1 refusals), agent-browser.sh (launchd: make agent-browser-*)
.github/dependabot.yml      weekly Dependabot updates (pip-compile pairs, actions, Terraform locks; MCP locks
                            security-only); .github/workflows/chrome-pin.yml + scripts/chrome-pin-check.py:
                            weekly issue when the browser's Chrome pin is behind stable. README "Dependabot"
.github/workflows/validate.yml  make validate-code (no Terraform) on main pushes outside the documentation filters and
                            on manual runs; terraform.yml: make validate-terraform on main pushes that change Terraform
                            or its tooling, and on manual runs
.github/workflows/release.yml  GitHub Release from an annotated vX.Y or vX.Y.Z tag (title + notes from the tag
                            message), public mirror only; manual run backfills an existing tag (export/README.md "Release")
tests/                      offline Python tests (fake SQS/Telegram), run by `make validate`; shared setup in support.py
                            (load_tool for host/bin, FakeTelegram/FakeSSM/FakeGitHub: extend those, don't copy them);
                            fakechat.py: a made-up chat platform (Lambda adapters + host turn channel), the reference for
                            a new platform, driven end to end by test_fake_platform_e2e.py (chat-channels.md "Adding a platform")
scripts/test_runner.py      unittest runner for `make test` with per-test timings and structured results (docs/setup/testing.md)
export/build.py             `make export` (host, by hand): sanitized public copy of this repo with its rewritten history
                            (git filter-repo + gitleaks, deterministic, fail closed); rules in export/rules/; private
                            repo only: export/ and tests/test_export.py are dropped from the export (export/README.md)
scripts/validate-step.sh    quiet `make validate` output, with the unittest summary and full diagnostics on failure
docs/ARCHITECTURE.md        index of the architecture reference (overview + links): update docs/architecture/<topic>.md
                            when the architecture changes; a new subsystem gets its own file + one index line
docs/setup/<feature>.md     setup and usage guides, indexed from README.md (keep README short: what it is, quick
                            start, links); a new feature gets its own file + one README line
                            tests/test_markdown_links.py: every relative Markdown link and #anchor must resolve
docs/STYLE.md               style guide for everything the owner sees (Telegram, replies, email, CLI, PRs)
scripts/dev-python.sh       finds Python for setup and checks .venv and the CI runner against .python-version
scripts/                    laptop-side helpers (dev-setup.sh, repo-add.sh, wake-setup.sh, deploy-setup.sh,
                            email-approval-key.sh, app-add.sh, app-secret.sh, home-line-setup.sh, gpu-key.sh (box -> gateway key, sealed), chromium-pin.sh, cli-pin.py: agent CLI pins + weekly check); ssm-exec.sh is the one way to run a
                            command on the host
scripts/prompt-size.py      on the host: a chat turn's prompt size per part (Codex base, instructions, memory, skills,
                            MCP tool schemas), full vs lean profile, estimated tokens
host/llm-eval/              LLM evaluation on the host (docs/architecture/llm-eval.md); also at scripts/llm-eval/.
                            run.py (check/run/report/login,
                            start-detached via host/systemd/remote-agent-llm-eval.path and .service),
                            cases.json (versioned test set), evalbox.py (isolated sandbox: scratch HOME, setpriv
                            --no-new-privs, no AWS creds), stub.py (records + fakes every side-effecting tool),
                            scoring.py (deterministic checks), fixtures/ (synthetic memory, mail, calendar, files);
                            coding track (--track coding): coding.py (replayed merged PRs: repo copy without history
                            or hidden tests, bwrap jail, scoring with the PR's tests), coding_cases.json,
                            coding-rules.md (the eval's note after dev-job-rules.md);
                            review subcommand: review_cases.json (labelled findings scored against the review policy)
scripts/gpu-model/          the GPU model box (Ubuntu 24.04 g6.xlarge, not the host): setup.sh (driver, hash-locked
                            vLLM, sha256-checked weights, API key, systemd), vllm-serve.sh, gpu_idle.py (self-shutdown:
                            idle minutes + daily cap from vLLM's metrics; loading isn't idle), kv_plan.py (fp8 KV or
                            the auto fallback, never a crash loop), benchmark.py, push.sh (laptop: over SSM; logs),
                            pins.py (laptop: model manifests in models/, vllm-requirements.txt + FlashInfer kernels);
                            docs/architecture/gpu-model-server.md
terraform/modules/wake-bot/src/  Lambda: handler.py is the platform-neutral entry (dispatch, commands, handle_tap
                            routes a cards.Tap by kind through CALLBACKS); telegram_bot.py is its Telegram adapter (Bot
                            API client telegram_api/telegram_answer, POST /telegram: webhook secret, ALLOWED_UPDATES and
                            ensure_webhook, answer_callback, webhook_call); owner cards, command replies and notices go through cards.py
                            (telegram_cards.py renders them and parses taps; bridge_taps.py handles the bridge's own buttons), task chat lookups through chats.py (telegram_chats.py);
                            incoming messages become inbound.py events (telegram_inbound.py) for inbound_rules.py;
                            the chat queue (send_to_bridge) and SSM (ssm_value, secret); commands.py is the one Telegram menu source; tasks/deploy/bill/email_approval/homeline;
                            owner_decision.py: signing registry and signature checks for decisions and root-signed requests;
                            restarts.py: the /deploy overview's restart forecast from the changed files;
                            task_settings.py: owner-approved preference edits in the bot-only task-settings S3 prefix;
                            routes.py: /routes (status from the bridge; set|reset signed for `ra-routes --approval`);
                            idle.py: /idle stop|task|hold|reset signed for `ra-idle --approval`;
                            repo_create (new private repos: the only GitHub admin calls, on the owner's tap);
                            github_webhook.py: POST /github (HMAC with a Lambda-only secret, allowlisted repos)
                            -> one coalesced, delayed "pr_rescan" on the chat queue (no wake), lib/devjobs/pr_sync.py;
                            activity.py (+ activity_event.py, the host's schema copy): every tap/command -> S3
                            (activity.tf: the Lambda puts, the host role only lists/reads; CALLBACKS in handler.py)
```
