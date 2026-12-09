Part of the setup and usage guides. Index: [README](../../README.md).

### Dependabot (dependency updates)

`.github/dependabot.yml` opens update PRs every Monday, labeled `dependencies`, minor and patch updates grouped
(at most one PR per ecosystem and directory a week; major versions come one PR each). Security fixes come as
soon as GitHub publishes them.
- **Python dev tools and the analytics venv** (`requirements-dev.in`, `host/analytics/requirements.in`): Dependabot
  edits the `.in` and re-runs pip-compile, so the `.txt` and its hashes stay consistent. dbt-core stays on 1.11.
- **MCP servers' locks** (`host/mcp/servers/*/`, `host/mcp/bridge-requirements.txt`): security updates only. They
  are generated from `server.json` by `scripts/mcp-lock.sh`, so routine upgrades go through that script
  ([docs/MCP.md](../MCP.md#upgrading-and-removing)). A security PR that bumps a package `server.json` pins fails
  `make validate`: re-lock with the script instead.
- **GitHub Actions**: pinned by commit SHA; Dependabot moves the SHA and the `# vX` comment together.
- **Terraform providers** (`.terraform.lock.hcl` in `bootstrap` and `envs/*`): one PR per provider for all of them.
- **Agent CLIs** (Claude Code, Codex) aren't visible to Dependabot: `.github/workflows/cli-pin.yml` checks their
  pins weekly and opens one issue when one is behind (see "Agent CLI versions").
- **Chrome Headless Shell** (the browser MCP server's download) isn't visible to Dependabot:
  `.github/workflows/chrome-pin.yml` checks it weekly against stable Chrome for Testing and opens one issue when
  it's behind (`scripts/chromium-pin.sh` within Playwright's major, docs/MCP.md "Upgrade Playwright and Chromium").

Dependabot PRs have no automatic Actions validation. The dependency changes get checked on `main` after
you merge. For a check before merging, select the Dependabot branch in **Actions → validate → Run workflow**.
Telegram `/deploy` only deploys GitHub-merged commits. A PR that changes only `requirements-dev.*`, `.github/`
or the Terraform lock of `bootstrap`, `envs/account` or `envs/deployer` needs no deploy. The `envs/account`
and `envs/deployer` locks apply the next time you run `make apply` from the laptop. Ship `host/` or
`envs/prod` changes with `/deploy <sha>`.

One-time GitHub settings (repo **Settings → Advanced Security**, or **Code security** on older layouts):
turn on **Dependency graph**, **Dependabot alerts** and **Dependabot security updates**. Version updates need
nothing beyond the config file.
