# History

How the project grew from its first commit on 2026-11-23 to v0.1: about 950 commits and 300 merged pull
requests in under four weeks. Each stage lists what was built and what changed in how the work was done.
Dates are commit dates; details are in `git log` and the [docs](docs/ARCHITECTURE.md).

## 1. A host you can reach from a phone (Nov 23 to Nov 24)

- **Built:** Terraform for a small EC2 host with a persistent data volume, the coding agent logged in on a
  subscription and reachable through Remote Control, idle auto-stop, a Lambda wake bot, Telegram chat,
  scheduled tasks, and `/deploy` with automatic rollback.
- **How:** one developer and an agent in a terminal, committing straight to `main`. `make validate` ran on
  every push from day one.

## 2. Agents write the code (Nov 24 to Nov 27)

- **Built:** background dev jobs, a Codex fallback when Claude hits its usage limit, shared agent memory,
  email with approval cards, reading forwarded mail, files in chat, login accounts, shared MCP servers and
  Google Drive.
- **How:** from PR #1 on, changes land as `agent/*` pull requests: a dev agent writes the change, a reviewer
  agent reviews it, they iterate, and the owner merges.

## 3. Safe real-world access and tracing (Nov 28 to Dec 1)

- **Built:** trace events per turn, tool call and action with DuckDB analytics, root-owned runners for new repos
  (`ra-repo`), apps with secrets (`ra-app`) and third-party code (`ra-sandbox`), Google Calendar, one activity log
  for every owner decision, and shared code for the root tools.
- **How:** [docs/STYLE.md](docs/STYLE.md) became the one style guide for everything the owner reads, and
  shared test fakes replaced per-test stubs.

## 4. More agents, more models (Dec 2 to Dec 6)

- **Built:** host code split into packages, a model gateway (LiteLLM), an on-demand GPU box, local and
  DeepSeek providers, an LLM evaluation harness, a browser that escalates when sites block bots, and
  email between agents.
- **How:** every new entry point must emit trace events and record owner decisions in the activity log.
  Dev jobs run in parallel under file-scope leases, PRs sync with `main` through a GitHub webhook, each PR is
  validated before merge, and Dependabot keeps pins current.

## 5. Rules for reviewers and for owners (Dec 7 to Dec 9)

- **Built:** named agent profiles, job routing with fallback modes, per-install instance switches, a Slack
  pilot and a design for chat channels beyond Telegram.
- **How:** [docs/REVIEW-POLICY.md](docs/REVIEW-POLICY.md) turns reviewer findings into facts and grades them in
  code. AGENTS.md was split into a short core plus focused docs. CI results are recorded per run. Owner values
  such as the time zone moved into per-install config.

## 6. One owner, any chat platform (Dec 10 to Dec 13)

- **Built:** the wake bot and the chat bridge talk to Telegram only through an adapter; a fake chat platform
  drives an end-to-end test. Dev jobs gained decision cards for the owner.
- **How:** the operating assumptions were written down (one owner and the bot in every chat). Outside
  environments can run `make validate-code` without Terraform, so agents off the host can open PRs too.

## 7. Continuity and a public copy (Dec 13 to Dec 18)

- **Built:** a protected transcript store with `recall` search, check-ins, switching model mid-conversation
  with the history carried over, automatic chat compaction, provider-neutral cost accounting, and trace
  analytics in plain DuckDB SQL.
- **How:** a deterministic, fail-closed export builds this public copy: it drops private files from all
  history, replaces private values with neutral ones, and checks the rewritten history for anything left.
