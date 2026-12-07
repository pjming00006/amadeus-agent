# remote-agent: agent guide

Terraform + host scripts for an always-on agent server on AWS. Read README.md for usage.

## Requirements (owner's, don't regress)
1. **Always on, cheap, can be switched off.** Smallest workable instance: t4g.medium (4 GB), for room for 2 concurrent chat sessions + a dev job + Chromium. `make stop` and `make start` must
   keep the login and workspaces (persistent data volume). No NAT gateways, load balancers or other always-billing extras.
2. **All AWS infra goes through Terraform** in the layout below. No console-created resources.
3. **Agent provider is swappable.** Changing `agent_provider` + `make deploy` + `make login` is the whole switch.
   Auth uses the owner's **subscription** (interactive login), never API keys.
4. **Reachable from the Claude phone app** (Claude Code Remote Control). No inbound ports. Admin access through SSM only.
5. **Shared AWS account.** Every resource is tagged so it's identifiable as this project's.

## Layout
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
host/bin/agentctl           provider-agnostic control script (runs on the box)
host/providers/<name>/      provider.sh implementing provider_install|login|status|serve
                            (optional: provider_last_activity for idle stop, provider_chat for Telegram,
                            provider_features for images/documents/usage;
                            provider_chat prints {"session_id","text","error"} (+ optional "metrics" for
                            the turn trace event, lib/tracing/tracing.py; "texts" with RA_REPLY_TEXTS=1) and, on a usage limit,
                            "limited": true + "resets"; see agentctl's header;
                            ACCOUNT_ENV/ACCOUNT_DIR/ACCOUNT_CREDENTIALS + provider_account_setup for a alt account)
host/providers/<name>/cli-pin.json  the CLI's pinned version + sha256s (scripts/cli-pin.py, make cli-pin; installed
                            only through common.sh pinned_download; .github/workflows/cli-pin.yml checks weekly)
host/providers/<name>/usage.py  optional: usage-limit windows for Telegram /usage (contract in lib/usage_limits.py)
host/providers/<name>/mcp.py    optional: writes MCP servers + tool approvals into the CLI's config (lib/mcp_host/mcp_sync.py)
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
host/lib/common.sh          shell helpers every provider.sh gets (setting, workdir, memory_dir, files_dir,
                            account_dir, share_into)
host/lib/needrestart.conf   -> /etc/needrestart/conf.d (agentctl install): needrestart never restarts our units;
                            host apt-get runs only via agentctl apt_get / mcp_runtime.apt_get (NEEDRESTART_MODE=l)
host/lib/accounts.py        main/alt accounts: the one (provider, account) -> env resolver (CLAUDE_CONFIG_DIR,
                            CODEX_HOME via provider.sh ACCOUNT_ENV/ACCOUNT_DIR), pick/from_env, logged_in.
                            No host-wide "active" account: each Telegram chat picks its own (chat_selection.py)
                            Every caller uses it; never hard-code ~/.claude or ~/.codex (a test greps for it).
                            provider_script/start_chat: the one way Python calls provider.sh functions
host/lib/job_routes.py      plans background attempts from stable destination IDs and explicit job selections;
                            preflight checks, route traces and shared Telegram ordering (docs/architecture/routing.md)
host/rootlib/ra_common/destinations.py   built-in destination registry and ID validation, bundled with the wake bot
host/bin/agent-capabilities read-only JSON reports by built-in destination ID, also shown under /agent
host/lib/model_capabilities.py shared typed settings vocabulary and read-only provider adapters
host/providers/<name>/capabilities.py capability facts and observed launch settings
host/lib/chat/capability_card.py Telegram capability card backed by the same reports
host/lib/named_profiles.py  root-approved profile catalog for routing, capability reports and launch defaults;
                            ra_common/agent_profiles.py owns the on-disk format and retired IDs
host/lib/chat/chat_selection.py  each chat's (agent, account, model): /new [agent [model]] [account] parsing + checks,
                            /agent report; models from provider.sh CHAT_MODELS (deepseek flash|pro), RA_MODEL
host/lib/chat/chat_titles.py     which chat a turn is in: "[Chat: private]" / '[Chat: group "<title>"]' under "[Now: …]"
                            (getChat, cached); known() groups for `agent-tasks chats`
host/lib/chat/dev_chat.py        /devchat here|off: the one group for every dev-job message (job notices, PR sync cards,
                            failed-job turns; owner checked with getChatMember; fallback via chat_delivery.py)
host/lib/devjobs/dev_job_cards.py   /jobs, /job and agent-dev list/show: one card per job (local time, durations, full title)
host/lib/chat/chat_reply.py      provider_chat reply parsing (parse_reply, usage_limit) + the NO_UPDATE rule for task runs
host/lib/chat/chat_turn.py       the bridge's running Turns (one per chat, so /new can stop it; current_turn() per worker) + collect()
host/lib/chat/chat_album.py      Telegram albums (one update per photo, same media_group_id) -> one bridge turn
host/lib/host_config.py     shared Python helpers: config.json (default agent, settings, chat_fallback),
                            the shared Terraform provider cache (tf_plugin_cache; the Makefile's default),
                            /etc/remote-agent/env defaults for CLIs, boto3 clients + /<name>/chat config (bot_token,
                            chat_users), time zone,
                            log(), atomic JSON state writes. Use it, don't copy (agentctl runs its fallback_providers)
                            (except root-owned ra-* tools and idle_stop.py, which run without host/lib on sys.path)
host/lib/shared-memory.sh   one ~/agent-memory + INSTRUCTIONS.md for all agents (agentctl install; contents stay private)
host/lib/agent_memory.py    memory rules (agent-memory.md) for providers without provider_native_memory
host/lib/prompt_profile.py  full | lean prompt per provider (PROMPT_PROFILE in provider.sh, agent_settings.<agent>_prompt_profile):
                            lean = prompts/agent-tasks-lean.md + agent-memory-lean.md (local: small context window);
                            both load only the core: each tool's rules are prompts/host-tools/<name>.md, read on demand
host/lib/git-hooks/         pre-push: the guard that refuses pushes to main/master in the owner's clones (agent/* +
                            PRs instead; a guardrail, not a security boundary; a refusal is traced, git.push_refused,
                            via `tracing.py action`); install-pre-push.sh puts it in a clone
                            as the agent (agentctl clone, and every agentctl install for root's repo list), keeps
                            another pre-push as pre-push.local, holds EXEMPT (repos that push main on purpose)
host/lib/memory-backup.sh   nightly git backup of ~/agent-memory into ~/workspace/remote-agent-memory (push, never
                            force; secret-looking files held back); systemd/remote-agent-memory-backup.timer, no LLM;
                            seeds README.md from agent-memory-readme.md (memory format + boundary, any agent CLI)
host/lib/chat/telegram_bridge.py provider-neutral Telegram chat bridge (SQS in, Bot API out; client in telegram_api.py)
host/lib/chat/chat_history.py    rolling chat history + handoff prompt for the usage-limit fallback (bridge)
host/lib/chat/chat_delivery.py   unattended sends to a stored chat id (tasks, follow-ups, job investigations, decision
                            turns): a gone chat -> the owner's private chat (+ note), a migrated group -> its new
                            id; reported to the Lambda (tasks.chat_gone_request: activity log, task's new chat id)
host/lib/chat/telegram_files.py  photos/documents from Telegram -> ~/files/YYYY-MM-DD/ (untrusted, path to the agent);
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
host/lib/chat/telegram_format.py agent replies' Markdown -> Telegram HTML (send(markdown=True); plain-text fallback)
host/lib/chat/telegram_reply.py  replied-to/quoted message ("reply_to" from the Lambda's reply_of) -> prompt prefix
host/lib/chat/chat_reactions.py  the owner's emoji reactions (Lambda: message_reaction, private + groups, no wake) -> kept per conversation,
                            context lines in front of its next turn
host/lib/chat/chat_decisions.py  the owner's decisions on the agent's requests (pushed by the Lambda's activity.push(), plus
                            reads of the activity log, and a catch-up read before each chat turn; origin conv in the request's
                            "proposed" details) -> context lines for that conversation (chat_reactions.add_line), or
                            one rate-limited turn for --notify-agent requests / failed deploys (lib/prompts/decision-wake.md)
host/lib/chat/overview.py        the pinned overview in the owner's private chat (/overview on|off): waiting approvals
                            (activity log, no sudo), PR cards, dev jobs, tasks due; edited on change (tick), debounced
host/lib/chat/group_cards.py     owner-authorized group conversation pins: lifecycle, menus and scoped quota cache
host/lib/chat/pinned_card.py     silent Telegram send/pin and tracked unpin operations shared with overview.py
host/lib/chat/todos.py           the owner's fired to-dos (agent-tasks create --todo): one occurrence per (task, due) in
                            todos.json until cleared, card text, Clear button; written only by group_cards' worker
host/lib/chat/chat_elsewhere.py  "[Elsewhere since …]": other chats' tasks/jobs/deploys/emails since a conversation's last
                            turn, first line of a chat turn (digest fed by chat_decisions' reads + job records; ids only)
host/lib/chat/conversations.py   each chat's conversations (current inline + parked) and message_id index: reply-to-switch
host/lib/chat/gpu_wake.py        before a turn of an agent whose provider_features says "local-model": `sudo ra-gpu
                            status`, one warming-up notice, `sudo ra-gpu start --wait` (then RA_GPU_READY=1), or
                            "unavailable" (the same fallback as provider_chat's)
host/lib/chat/gpu_idle_notice.py the GPU box's idle-stop heads-up (bridge tick): last self-hosted model_call (traces/models)
                            + agent_settings.gpu_idle_stop_minutes -> one notice to the owner max(1, idle/5) min
                            before the box stops itself, once per idle period, only while ra-gpu says healthy
host/lib/chat/gateway_budget_notice.py  private Telegram notice on the first hosted model budget refusal each day
host/lib/chat/chat_idle.py       idle-conversation notice (chat_idle_notice_minutes): a line + button edited onto the
                            last reply (no notification; silent message as fallback) + its "New conversation" tap check
host/lib/chat/bridge_controls.py Bridge mixin: slash commands (/new, /here, /where...), stay/idle buttons, idle_tick
host/lib/chat/bridge_workers.py  Bridge mixin: MAX_TURNS (2) worker threads: one turn per chat in order, different chats
                            at once, task turns never the last slot, a read-only turn alone; drain() on SIGTERM
host/lib/tracing/tracing.py         trace ids (RA_TRACE_ID, kept through sudo for ra-*), turn events + tg-send's action
                            events -> /srv/agent/traces/turns/; the root ra-* tools write actions/ with
                            host/rootlib/ra_common/trace.py; tool events -> tools/ (tool_event, shell_programs),
                            built by providers/claude/tool_hook.py (hooks) and providers/codex/tool_trace.py (exec --json),
                            denied/unfinished calls too (lib/tracing/tool_markers.py: Claude's start markers in tools/.pending,
                            turned into events at Stop/SessionEnd or by `tracing.py flush-pending`);
                            schema + privacy rule (metadata only) in ARCHITECTURE "Tracing"
host/lib/tracing/trace_analytics.py `agentctl traces install|build|report|sql`: pinned dbt-duckdb venv (agent user),
                            dbt build of host/analytics, weekly summary (bold label -> value, no tables)
host/analytics/             dbt project over the trace JSONL: staging (stg_turns/actions/tool_calls; turns/ actions only
                            from the agent families in macros/action_families.sql) ->
                            fct_traces -> mart_daily_agent_metrics; hash-locked requirements.txt;
                            warehouse in /srv/agent/traces/warehouse/ (ARCHITECTURE "Tracing" > "Analytics")
host/lib/idle_stop.py       bridge's last-turn marker: owner activity for idle-check + task_idle_stop_minutes clock
host/lib/task_preferences.py  scheduled task settings schema and display, shared with the wake-bot zip
host/lib/execution_settings.py  pure per-attempt resolver and versioned execution configuration fingerprint
host/lib/chat/task_execution.py  scheduled launch policy, capability identity and result notes
host/lib/task_alerts.py     scheduled-task failure emails (run_task's Run: Telegram notice first, then `sudo ra-email`
                            on a thread; 1/task/hour, 5/day) + the tasks-seen registry and failure records
host/lib/chat/unattended_turn.py one unattended bridge turn (scheduled task or forwarded-email note): provider_chat, usage-limit
                            fallback on the same account, NO_UPDATE, labeled reply, parked conversation
host/lib/chat/mail_turns.py      forwarded email with an owner's note (or the owner's own email) -> one task-like bridge
                            turn: reads ra-mail's spool (/srv/agent/mail-turns, root:agent), done-state, prompt from
                            lib/prompts/mail-turn.md; also sends ra-mail's "❌ Email refused" heads-ups (.notice.json)
host/lib/peer_keyboard.py   correspondent card labels and callback letters, included in the wake-bot zip
host/lib/devjobs/job_failures.py    failed dev job -> one read-only investigation turn: worker spools the job id, the bridge
                            checks the job record, resumes the queuing conversation (job["origin"], RA_CONV_ID) or a
                            fresh one; prompt lib/prompts/job-failure.md (job data in an untrusted block, fresh tag per run);
                            per-job/per-day caps; Retry button re-queues once; read-only enforced via turn_record.py
host/lib/tracing/turn_record.py     the bridge's side of root's turn records: accounts.start_chat has `sudo ra-turn begin`
                            record a jobfail/followup turn before the prompt goes in (a jobfail turn that can't be
                            recorded doesn't run); current()/read_only() for agent-dev and agent-tasks (not RA_TASK_KIND)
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
                            litellm.json (the pin + "omit") -> requirements.txt (hash-locked: scripts/mcp-lock.sh gateway)
host/lib/gateway/           model_gateway.py (root: install from agentctl, config from agent_settings, root-only keys
                            via `make gateway-secret`, status/brief, client file for harnesses), gateway_hooks.py
                            (inside LiteLLM: client-key auth + routes, alias refusals, model_call trace events in
                            traces/models/), gateway_budget.py (private hosted-model spend ledger),
                            gateway_pricing.py (schedules shared with the DeepSeek spend report), egress.py
                            (ra-gateway-egress: the hostname-allowlist proxy, sandbox_net);
                            units systemd/ra-gateway.service + ra-gateway-egress.service; off unless model_gateway=on
host/skills/<name>/         agent skills (SKILL.md + scripts/); lib/skills.py copies them into every provider with
                            SKILLS_DIR in provider.sh (agentctl install). The repo is the source of truth
host/lib/mcp_host/mcp_apparmor.py    AppArmor userns profile for a server's pinned Chromium ("chromium_sandbox"; mcp_runtime install)
host/lib/mcp_host/mcp_registry.py    loads + validates the registry; mcp_runtime.py installs (root) and runs them as
                            ra-mcp@<name> (systemd/ra-mcp@.service, 127.0.0.1 only); mcp_sync.py registers them
                            in every account via providers/<name>/mcp.py (sync/registered), only its own entries
host/bin/agent-tasks        lets agents schedule tasks via the wake-bot Lambda (always disabled until Telegram Confirm;
                            except `followup`: bounded one-time check-backs, active at once with an FYI + Cancel)
host/bin/deploy-logs        on the host: read Telegram /deploy build logs (read-only) to debug a failed deploy
host/bin/activity           on the host, no sudo: the owner's activity log, read-only (every approval, tap and
                            Telegram command, deploy results): this host's root-written half + the Lambda's
                            S3 half, merged, local time (ra_common/activity.py; ARCHITECTURE "Activity log",
                            "Writers": the one helper per writer, all through activity_event.make)
host/bin/ra-sandbox         third-party GitHub repos (tier 1): fetch (pinned, credential-free), review (static
                            checklist, lib/sandbox_review.py), run in bubblewrap (no host secrets, loopback-only
                            netns; --net on = lib/sandbox_net.py proxy to public IPs :80/:443 via sandbox_relay.py)
host/bin/agent-dev          queue background dev ⇄ review jobs (PR per job; --continue an agent/* PR/branch);
                            lib/devjobs/dev_jobs.py runs them (timeout/usage-limit salvage before cleanup; a new dev
                            session per fix round; generic job rules in lib/prompts/dev-job-rules.md + lib/prompts/review-rules.md,
                            repo rules from the target repo's AGENTS.md; GitHub App/PR-token identity + PR client
                            in lib/devjobs/github_auth.py; PR body + verdict parsing in dev_job_pr.py; --continue checks + salvage/
                            continue texts + new_job/origin in dev_job_recovery.py; lib/cli_guard.py:
                            RA_CLI_GUARD stubs so job sessions can't call other agent CLIs;
                            lib/devjobs/dev_job_sync.py: fresh-base checks, git first (zdiff3 + shared rerere, runner-started
                            merge), sync turns (lib/prompts/dev-job-sync.md: only the files still conflicting + main's
                            commits on them), the
                            runner's repo check after them (+ one fix turn, lib/prompts/dev-job-check-fix.md), merge-only
                            reviews (lib/prompts/review-merge.md), final check, sync jobs;
                            lib/devjobs/dev_job_review.py: review turns, the verdict from the whole turn ("texts",
                            RA_REPLY_TEXTS) or one re-ask (lib/prompts/review-verdict.md), the PR review comment;
                            lib/devjobs/job_queue.py: queue_job (root signs every new job, `ra-turn sign job`) and
                            root_checked (the runner runs only jobs root checks, `ra-turn check job`, once each);
                            lib/devjobs/dev_job_steps.py: publish and review stages;
                            lib/devjobs/dev_job_worker.py: the worker loop (one thread per job, restart after a
                            deploy once no job runs);
                            lib/devjobs/dev_job_leases.py: parallel jobs (agent_settings.dev_jobs_parallel, default
                            2) on file-scope leases (agent-dev --scope): scheduler (repo + glob overlap, memory gate),
                            lease widen/pause at pushes and syncs, per-job jobs/active/<id>
                            markers (agentctl, ra-sleep, /host), per-repo git lock /tmp/ra-git-<repo>.lock;
                            lib/devjobs/dev_job_gates.py: unresolved PR leases, --after dependencies and owner releases
                            (PR states from pr_sync rescans; job records stay signed while queued);
                            lib/devjobs/pr_sync.py: open agent/* PRs that conflict with main -> ONE card at a time (the
                            oldest by ready-for-review time; Sync / Ignore; stale cards edited "Out of date"),
                            checked on GitHub webhook rescans and at bridge start, never at job end or on a timer;
                            lib/devjobs/pr_validate.py: after each scan, `make validate` on main + each clean PR (merge-tree
                            checkout, one at a time, nice 10, cached per head+main SHA, waits on low memory during a job)
                            -> ONE silent status message per repo, edited in place; a newly failing PR notifies once)
host/bin/tg-send            agent sends a file to the owner's Telegram chat (no sudo; refuses scripts, secrets, >50 MB)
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
                            commit (root bare repo + own read-only deploy key); approve verbs and new commits only via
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
                            copied from host/lib by agentctl install (ra-app egress), signed.py (root-signed agent-tasks
                            requests and dev jobs: ra-turn sign/check), sent_ids.py
                            (Gmail ids of ra-email's sends: ra-mail skips the bot's own copy by id), turn.py (root's turn records:
                            ra-turn writes, kind_of()/refuse_side_effect() read). agentctl install copies it to /usr/local/lib/remote-agent (root:root 0755/0644,
                            swapped in whole) before the tools; each tool's loader block checks that path up to /
                            (root-owned, no symlinks, not group/other-writable) before importing it.
                            ARCHITECTURE "Root tools' shared code"
host/apps/<app>.json        ra-app manifests (schema: validate_manifest() in host/bin/ra-app); first: personalAccounting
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
                            rebuilds from it); the bridge kills a turn's detached leftovers at its end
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
tests/                      offline Python tests (fake SQS/Telegram), run by `make validate`; shared setup in support.py
                            (load_tool for host/bin, FakeTelegram/FakeSSM/FakeGitHub: extend those, don't copy them)
docs/ARCHITECTURE.md        index of the architecture reference (overview + links): update docs/architecture/<topic>.md
                            when the architecture changes; a new subsystem gets its own file + one index line
docs/setup/<feature>.md     setup and usage guides, indexed from README.md (keep README short: what it is, quick
                            start, links); a new feature gets its own file + one README line
                            tests/test_markdown_links.py: every relative Markdown link and #anchor must resolve
docs/STYLE.md               style guide for everything the owner sees (Telegram, replies, email, CLI, PRs)
scripts/                    laptop-side helpers (dev-setup.sh, repo-add.sh, wake-setup.sh, deploy-setup.sh,
                            email-approval-key.sh, app-add.sh, app-secret.sh, home-line-setup.sh, gpu-key.sh (box -> gateway key, sealed), chromium-pin.sh, cli-pin.py: agent CLI pins + weekly check); ssm-exec.sh is the one way to run a
                            command on the host
scripts/prompt-size.py      on the host: a chat turn's prompt size per part (Codex base, instructions, memory, skills,
                            MCP tool schemas), full vs lean profile, estimated tokens
scripts/llm-eval/           LLM evaluation on the host (docs/architecture/llm-eval.md): run.py (check/run/report/login),
                            cases.json (versioned test set), evalbox.py (isolated sandbox: scratch HOME, setpriv
                            --no-new-privs, no AWS creds), stub.py (records + fakes every side-effecting tool),
                            scoring.py (deterministic checks), fixtures/ (synthetic memory, mail, calendar, files);
                            coding track (--track coding): coding.py (replayed merged PRs: repo copy without history
                            or hidden tests, bwrap jail, scoring with the PR's tests), coding_cases.json,
                            coding-rules.md (the eval's note after dev-job-rules.md)
scripts/gpu-model/          the GPU model box (Ubuntu 24.04 g6.xlarge, not the host): setup.sh (driver, hash-locked
                            vLLM, sha256-checked weights, API key, systemd), vllm-serve.sh, gpu_idle.py (self-shutdown:
                            idle minutes + daily cap from vLLM's metrics; loading isn't idle), kv_plan.py (fp8 KV or
                            the auto fallback, never a crash loop), benchmark.py, push.sh (laptop: over SSM; logs),
                            pins.py (laptop: model manifests in models/, vllm-requirements.txt + FlashInfer kernels);
                            docs/architecture/gpu-model-server.md
terraform/modules/wake-bot/src/  Lambda: handler.py owns Telegram calls (telegram_api, answer_callback,
                            callback_parts, webhook_call), the chat queue (send_to_bridge) and SSM (ssm_value,
                            secret); commands.py is the one Telegram menu source; tasks/deploy/bill/email_approval/homeline;
                            restarts.py: the /deploy overview's restart forecast from the changed files;
                            task_settings.py: owner-approved preference edits in the bot-only task-settings S3 prefix;
                            routes.py: /routes (status from the bridge; set|reset signed for `ra-routes --approval`);
                            repo_create (new private repos: the only GitHub admin calls, on the owner's tap);
                            github_webhook.py: POST /github (HMAC with a Lambda-only secret, allowlisted repos)
                            -> one coalesced, delayed "pr_rescan" on the chat queue (no wake), lib/devjobs/pr_sync.py;
                            activity.py (+ activity_event.py, the host's schema copy): every tap/command -> S3
                            (activity.tf: the Lambda puts, the host role only lists/reads; CALLBACKS in handler.py)
```

## Conventions
- **Tooling:** everything comes from `.venv/` (`make dev`). Python deps go in `requirements-dev.in`, then `make dev-lock`
  to pin them. The Terraform version is in `.terraform-version`. Don't use system or Homebrew tools.
- **Credentials:** AWS keys live in `~/.aws/`. `.env` (gitignored) holds only `AWS_PROFILE`. Never write or print secrets.
  No secrets in Terraform either, since they would end up in state. Use SSM SecureString under `/<name>/secrets/` or `make login`.
- **Tags:** `Project`, `Environment`, `ManagedBy`, `Repository`, `Stack`, set in provider `default_tags`. Where those
  don't reach (inline volumes, launch templates), merge `var.tags`.
- **Provider isolation:** provider-specific code goes only in `host/providers/<name>/` (`provider.sh`, plus the optional
  `usage.py` for `/usage` and `mcp.py` for MCP registration). agentctl, systemd,
  the bridge and Terraform stay provider-neutral. Extra chat-only providers come from `agent_settings.chat_fallback`
  (installed by `agentctl install`, used for the Telegram usage-limit fallback).
- **Host changes** ship through `make deploy` (S3 bundle + SSM). cloud-init is first-boot only and kept minimal.
- **Terraform style:** typed variables with descriptions, `prevent_destroy` on stateful resources,
  `ignore_changes` on AMI and user_data so the instance isn't rebuilt by accident.
- **Before committing:** `make validate` (fmt, validate, shellcheck) must pass. On the agent host, run `make dev` once
  in your clone first. GitHub Actions (`.github/workflows/validate.yml`) runs the same check on every push.
- **Dependency updates:** Dependabot PRs (`.github/dependabot.yml`) are merged by the owner on GitHub like any other
  PR; Telegram `/deploy` only deploys GitHub-merged commits. A new lock file (pip-compile pair, `requirements*.txt`,
  `.terraform.lock.hcl`) gets a line there (tests/test_dependabot.py checks). Actions stay pinned by commit SHA.
- **User-visible text:** read `docs/STYLE.md` before writing or changing anything the owner sees (Telegram
  messages and buttons, agent instructions about replies, email, CLI output, commit messages, PR bodies, docs).
  It is the one source for those rules; a style change edits only that file.
- **PR descriptions:** four sections, Why / What / Validation / Deployment, as in
  `.github/pull_request_template.md`. Deployment says `/deploy <sha>` vs `/deploy <sha> now`, what restarts
  ("What restarts after a host deploy" in docs/ARCHITECTURE.md §6), and any laptop-only steps (or "no deploy needed").
  Dev jobs write the same format (`host/lib/prompts/dev-job-rules.md`; this repo's details in "Dev jobs on this repo").
- **CI never gets AWS access:** no secrets, OIDC roles or deploy steps in `.github/workflows/`. Deploys start
  outside GitHub (laptop or Telegram `/deploy`).
- **New AWS permissions** for prod roles must also be allowed by `modules/deployer/boundary.tf`, or they're silently
  capped once Telegram deploys are on. Telegram deploys can't change the deployer, so say it needs a laptop apply.
- **Activity log:** every new approval, button, or Telegram/host command that changes something records through the
  one activity interface (docs/ARCHITECTURE.md "Activity log" > "Writers"): `activity.record(..., who(user_id))` in
  the Lambda (a new callback prefix goes into `CALLBACKS` in handler.py; a bridge command into
  `bridge_command_event`), the tool's `log_event()` -> `ra_common.activity.from_audit()` in a root tool, the
  `activity_record [--request-id ID]` helper in root shell scripts. A commit's request id is its full SHA. Add a test that the path records its event
  (tests/test_activity.py taps every `CALLBACKS` prefix). The agent may read the log, never write it: no host-side
  writer that runs as the agent, no host write access to the activity bucket.
- **Tracing:** every new entry point or side-effecting path (Telegram command or button, Lambda path, `ra-*` tool,
  `agent-*` CLI, job/task/turn type, timer) emits trace events in the right layer (docs/ARCHITECTURE.md "Tracing"):
  a `turn` event per agent call (`tracing.write_turn`), an `action` event per side effect (`ra_common/trace.py` in
  root tools, `tracing.write_action` as the agent), `tool` events per tool call (provider hooks / stream
  tracers), including refused, denied and unfinished ones. Pass the trace id through (`RA_TRACE_ID`, kept through
  sudo), metadata only (names, counts, sizes, fixed reason codes; never arguments, text or file names), and add a
  test that the path writes its event.

## Where code goes
Shared helpers already exist; use them, and extend the shared one when it's missing something. Don't copy-paste
a helper (or a near-copy with a tweak) into a new file.
- `host/lib/host_config.py`: config.json and settings, SSM parameters/secrets, boto3 clients, chat config,
  time zone, `log()`, atomic JSON writes.
- `host/lib/chat/telegram_api.py` (Bot API calls), `telegram_format.py` (Markdown -> Telegram HTML, `notice()`).
- `host/lib/accounts.py`: provider/account env, and `provider_script`/`start_chat` for calling provider.sh.
- `host/lib/chat/chat_turn.py`, `chat_reply.py`: running a chat turn and parsing provider_chat replies.
- `host/lib/tracing/tracing.py`: trace ids and events. `host/lib/devjobs/github_auth.py`: GitHub identity and PR calls.
- `host/lib/common.sh`: shell helpers for provider.sh.
- Prompts and agent rules are Markdown files in `host/lib/prompts/`, not Python strings.
- `host/lib/` folders (each a package; import as `from chat import telegram_api`, never the flat name):
  - top level: generic helpers (host_config, accounts, common.sh, file_policy, cli_guard, sandbox_*, skills,
    task_schedule, task_alerts, idle_stop, host_status, usage_limits, agent_memory, the memory shell scripts).
  - `chat/`: the Telegram bridge and its turns, conversations, Telegram API/format/files, email relay, mail turns.
  - `devjobs/`: dev ⇄ review jobs (dev_jobs, dev_job_*), job_failures, pr_sync, github_auth.
  - `mcp_host/`: MCP registry, runtime (ra-mcp@), account sync, AppArmor (not `mcp/`: that would hide the MCP SDK).
  - `tracing/`: trace events, tool markers, trace analytics, turn records, the weekly task report.
  - `prompts/`: every agent prompt and rules file the code loads.
  A module run as a script from a package (systemd, agentctl) puts host/lib on sys.path first.
- Root tools (`ra-email`, `ra-mail`, `ra-drive`, `ra-calendar`, `ra-app`, `ra-repo`, `ra-github`) can't import `host/lib`: they share code
  only through `host/rootlib/ra_common/` (stdlib only, imported by their loader block). Put a helper two of them
  need there, not a copy in each tool; tool-specific wording stays in the tool as arguments.
A new module gets a line in the Layout above (tests/test_repo_tidy.py checks host/bin; keep host/lib listed too).

## Dev jobs on this repo
Background dev jobs (`agent-dev`) follow the generic `host/lib/prompts/dev-job-rules.md` / `review-rules.md`; these are
this repo's details for them (and for anyone writing a PR here).
- File leases at pushes and syncs already prevent textual conflicts between running jobs. Keep waits for
  running holders in memory. A job blocked by an unresolved PR saves its branch and ends. A signed
  continuation starts after the holder's PR merges.
- **Validation:** `make validate` (fmt, validate, ruff, shellcheck, tests) before committing. Say what was NOT
  tested (e.g. "not run against real AWS/GitHub/Telegram").
- **Deployment section of the PR description:**
  - Only docs, tests, `.github/` or laptop-side `scripts/` changed: "No deploy needed".
  - `host/` or `terraform/envs/prod` (or modules it uses) changed: "`/deploy <merge sha>` after merge"
    (Telegram; or `make deploy` from the laptop). Say what it restarts: the chat bridge restarts on every host
    deploy; the jobs worker restarts once no job runs; the agent service (Remote Control sessions)
    restarts only when the config/hostname, its own unit (`systemd/remote-agent.service`) or the active
    provider's `provider.sh` changed (other units don't), and waits until the agent is idle unless the owner
    uses "`/deploy <merge sha> now`". Say which one fits and why.
  - End with one `Restart:` line in plain words, from the table in docs/ARCHITECTURE.md §6, e.g.
    "Restart: chat bridge only, plain /deploy is enough" or "Restart: the agent (remote-agent.service) needs a
    restart for this to take effect; plain /deploy defers it until the agent is quiet for 10 min; use
    `/deploy <sha> now` if you want it right away (ends an open Remote Control session)".
  - Laptop-only steps, if any: `make apply ENV=deployer` (changes to `envs/deployer` or `modules/deployer`,
    incl. the permissions boundary for new prod IAM permissions), `make apply ENV=account`,
    `make telegram-setup`, `make github-pr-token`, new SSM secrets, etc.
  - New always-billing AWS resources or cost changes.
- **Reviewers** check that section against the diff: e.g. a change to the active provider's `provider.sh` or
  `systemd/remote-agent.service` restarts the agent service and needs a restart note (other units don't);
  Terraform IAM changes for prod roles may need the deployer boundary and a laptop `make apply ENV=deployer`;
  docs-only changes need no deploy.
- **Reviewers** also check the Tracing convention: a new entry point or side-effecting path without its trace
  event (or one that records content, or drops the trace id) is a finding, as is a path whose refusals or
  failures leave no event.
- Jobs never deploy, apply Terraform or start/stop the host (Guardrails below).

## Guardrails
Ask the owner before running `apply`, `deploy`, `start`, `stop`, `destroy`, or anything else that costs money or changes
live infrastructure. `plan`, `validate` and read-only `aws` calls are fine.
