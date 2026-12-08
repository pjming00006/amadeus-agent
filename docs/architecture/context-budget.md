Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Context budget

How many tokens each kind of agent turn spends on fixed context before it does any work, checked against
budgets, with a dated snapshot the nightly review can read. Deterministic: no LLM, no tokenizer. Script:
`scripts/context-budget.py` (on the host); it reuses the per-part measuring of `scripts/prompt-size.py`.

#### What is measured

One item per kind of turn or shared part, each with `chars`, estimated `tokens` and the `estimator` used:

- `chat.full.<agent>`: a full-profile chat turn of each installed agent (`claude`, `codex`, `local`; installed
  = its main account dir exists), with one entry per part in `parts`:
  - Codex-based agents (`codex`, `local`): Codex's base prompt, skills list, permissions + environment (from
    the newest session file in the account's `CODEX_HOME`; "no session yet" before the first turn), the host
    instructions, the memory rules + `MEMORY.md` index, the global `AGENTS.md`, Codex's built-in tools (a
    fixed 2.5K estimate: Codex doesn't log them) and each registered MCP server's tool schemas.
  - Claude: the host instructions (`--append-system-prompt`), `MEMORY.md` (Claude Code loads it itself), the
    global `CLAUDE.md` and the MCP tool schemas. Claude Code's own system prompt, skills list and built-in
    tools are **not measured**: there is no reliable local source, so they are marked, never guessed. The
    MCP rows are an upper bound: Claude Code may defer tool schemas behind its tool search.
- `chat.lean.<agent>`: the same for each agent whose prompt profile is lean (`local`;
  [Lean prompt](local-provider.md#lean-prompt)).
- `host_instructions.full` / `host_instructions.lean`: the host instructions alone, the always-loaded core
  (`agent-tasks.md`) or the lean file, filled in; also a part of each chat item
  ([host-instructions.md](host-instructions.md#host-instructions-core--on-demand-tool-files)).
- `host_tools`: the host tool files the agent reads on demand (`lib/prompts/host-tools/*.md`), one part per file
  ("on demand"). Not loaded up front, so in no chat item's total; `largest` names the biggest file.
  `scripts/prompt-size.py` lists them after its total as "not loaded".
- `dev_job` / `review_job`: a job turn's fixed repo context, `AGENTS.md` + `host/lib/prompts/dev-job-rules.md`
  or `review-rules.md`. The CLI's own prompt, memory and MCP schemas come on top (see the chat items).
- `agents_md`: `AGENTS.md` alone; `memory_index`: `~/agent-memory/MEMORY.md`.
- `mcp.<server>`: one MCP server's allowed tools as its `tools/list` returns them over 127.0.0.1 (each server
  asked once; a server that's down is "not measured" with the error type).

A chat item's `tokens` adds up its measured parts; `partial: true` says some parts weren't measured.
Estimators: `chars/4` for text, `chars/3.2` for JSON tool schemas, `fixed estimate` for Codex's built-in
tools, `sum of parts` for chat totals. The model's own count can differ by about 10-20%: good enough to compare
parts, profiles and days.

#### Measured vs estimated

The script estimates fixed prompt parts. `marts.mart_turn_start_context` shows the median and p90
of actual input tokens at the first recorded model call, including any history and cached input.
The mart groups provider invocations by the turn event's local day, `entry`, `role`, provider and model.
`telegram` is chat. `scheduled` covers tasks and follow-ups because their traces share that entry.
`dev_job` uses the recorded `dev`, `review` or `sync` role. Other entries, such as `mail`, keep
their recorded values. The mart excludes `eval`.

```bash
agentctl traces build
agentctl traces sql "select turn_date, entry, role, provider, model, turns, measured_turns,
                            input_tokens_p50, input_tokens_p90, cache_read_measured_turns,
                            cache_read_share, source
                     from marts.mart_turn_start_context
                     order by turn_date desc, entry, role, provider, model limit 30"
```

- `gateway` and `gateway_partial` mark full or partial input coverage for `deepseek` and `local`.
  The first call's alias supplies the model when present. Calls match by trace and attempt ID.
  When both events lack an attempt ID, they match by trace alone if it has one gateway turn.
  For shared traces, such as dev and review, the recorded request start must fall within
  exactly one turn's wall-time window.
- The gateway records LiteLLM's request start. For calls matched by attempt ID or to a single
  gateway turn, older events use callback time minus latency to estimate call order. On shared
  traces without attempt IDs, callback delay can move that estimate into a later turn. These
  older events leave first-call input unknown for any turn that could have made the call.
  Tied starts and overlapping matches also leave input unknown. Gateway refusals are skipped.
  A first call with missing usage, or a failed first call with zero input, leaves input unknown
  even if a later call has usage.
- `gateway_unavailable` means no first-call input was measured in the group. Cache read share
  divides cached input by total input across the first calls with both counts and positive input.
  It stays null without those counts. Check both coverage columns before comparing groups.
- `cli_turn_only` means first-call percentiles and cache share are null. Claude records invocation
  totals and Codex records CLI usage counters from `turn.completed`. To measure these providers,
  extend their stream parsers to emit one optional first-request usage record with the turn.
  For Claude, verify per-request assistant usage and deduplicate by message ID. For Codex, verify
  that the first request's usage is available from the CLI or session events, or expose it in the
  CLI event stream. Keep only model and token counts, including cached input when reported.

#### Budgets and why

`scripts/context-budget.json` (versioned; bump `version` when a budget changes). Each rule matches item ids
(first match wins): green up to `green_max`, yellow up to `yellow_max`, red above.

- **Lean chat** (`chat.lean.*`): green up to 15K, red above. Also capped at a third of the `local-qwen`
  `context_window` in `host/gateway/models.json` (45,056 today), so the lean prompt leaves at least 2/3 of the
  local model's window for the conversation.
- **Full chat** (`chat.full.*`): green up to 38K, yellow to 45K (40K / 50K before the host instructions split,
  budgets version 2). Every chat turn pays it, and it drains the hosted models' usage limits. About 35K today for
  Codex, most of it MCP tool schemas that both CLIs actually defer (the MCP rows are an upper bound).
- **Host instructions** (`host_instructions.*`): green up to 3.5K, yellow to 5K. The core every chat turn loads;
  a tool's detail belongs in its own tool file.
- **AGENTS.md** (`agents_md`): green up to 10K, yellow to 14K. Every dev and review job turn reads it whole.
- **One MCP server** (`mcp.*`): green up to 5K, yellow to 8K. Its schemas go into every turn of every agent
  that registers it.
- **Memory index** (`memory_index`): green up to 2.5K, yellow to 4K. It grows with each memory.
- Dev and review job totals and the on-demand tool files have no budget ("no budget"); `agents_md` covers the
  jobs' main part.

Trend: each item is compared with the earlier snapshot nearest 7 days back (the only earlier one, if there's
just one); an item that grew more than `growth_warn` (10%) gets `grew: true`.

#### How to run

```
python3 scripts/context-budget.py            # measure, write today's snapshot, print the summary
python3 scripts/context-budget.py --no-live  # don't ask the MCP servers (their items: not measured)
python3 scripts/context-budget.py --check    # exit 1 when an item is red (CI-style)
python3 scripts/context-budget.py --no-write # print only
```

It exits 0 even on red unless `--check` is given. The summary is bold label → value lines (no tables).
`scripts/prompt-size.py --agent <name>` still prints one agent's parts side by side for both profiles.

`make validate` (`tests/test_context_budget.py`) checks the static parts offline: the lean profile's
repo-file parts (lean instructions + lean memory rules + Codex tools estimate) stay under the lean budget, the
host instructions core (both profiles) stays under its green budget, and
`AGENTS.md` stays under its red threshold (14K). `AGENTS.md` is in the yellow band today (about 12K), so the
check fails only on red.

#### Snapshots (for the nightly review)

`/srv/agent/home/reports/context-budget/YYYY-MM-DD.json`, one per day (the owner's local date, from the chat
config's `timezone` via `host_config.owner_tz_name()`, `America/Los_Angeles` by default); a second run the
same day overwrites it. Metadata only: names and sizes, never file contents.

Top-level keys: `version`, `date`, `timezone`, `generated_at` (UTC), `budgets_version`, `growth_warn`,
`estimators`, `baseline` (`{date, days}` or null), `summary` (`red`, `yellow`, `grew`: item ids;
`not_measured`: `"<id>: <part or reason>"`) and `items` (`id`, `label`, `chars`, `tokens`, `estimator`,
`measured`, `status` (green, yellow, red, no budget, not measured), `budget`, and when known `parts`,
`partial`, `previous_tokens`, `growth`, `grew`, `note`).

Part 7 of the nightly review (task t688b) runs this as the agent user on the host.

```
python3 ~/workspace/remote-agent/scripts/context-budget.py
```

The review reports red and yellow items and anything in `grew`. Snapshots in
`~/reports/context-budget/` date back to 2026-12-06.

#### Improvement levers

- **Split the host instructions**: done. `agent-tasks.md` was about 12.8K tokens in every full chat turn; it is
  now a 2.5K core plus 18 tool files (11.5K in all) the agent reads on demand
  ([host-instructions.md](host-instructions.md#host-instructions-core--on-demand-tool-files)). Codex's full chat
  went from 45.4K to 35.1K, Claude's measured part from 36.0K to 25.8K. Next in that direction: keep new rules out
  of the core unless every turn needs them, and split the biggest tool files (`tasks.md`, `email.md`, `mcp.md`)
  if a common turn reads them often.
- **Per-agent MCP selection**: register only the servers an agent needs (`local_mcp_servers` does this for
  `local`); trim or split the biggest schemas (`seats-aero` is red today).
- **Per-directory AGENTS.md**: keep the root file to the rules every change needs and move area detail (the
  long Layout) next to the code it describes.
- **Memory index pruning**: merge or drop stale lines in `MEMORY.md`; keep hooks to one short line.
- **Long-conversation nudges**: suggest a new conversation when history, not fixed context, dominates (the
  idle notice already shows the context size).
