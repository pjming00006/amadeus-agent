Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Repo trust tiers

| Tier | What | Access | Runs how |
|---|---|---|---|
| 0 | your own repos | write deploy key (`make repo-add`), `~/workspace/<repo>` | normal work: edit, test, commit, push |
| 0 + secrets | your repos that need real secrets | as tier 0 for development; secrets only in `/srv/agent/secrets/apps/<app>` | only through `sudo ra-app`, from a commit you approved; never secrets in `~` |
| 1 | third-party code from the internet | no deploy key, not on the GitHub App/PAT; pinned, credential-free clone in `~/sandbox/OWNER__REPO` | only through `ra-sandbox`: static review reported to the owner, then bubblewrap with no secrets ([Third-party repos](#third-party-repos-ra-sandbox)); never given keys or tokens |
| 2 | third-party code the host keeps running (the shared MCP servers) | added by PR with hash-locked deps | own `ra-mcp-<name>` user per server and systemd sandbox ([MCP.md](../MCP.md#security-model)) |

Tier 0 clones get a pre-push guard (`host/lib/git-hooks/pre-push`, installed by `agentctl clone` and
re-applied by every `agentctl install`): pushes to `main`/`master` are refused, so code goes on `agent/*`
branches and PRs the owner merges (GitHub's free plan has no branch protection for private repos). Repos that
push their main on purpose are exempt. This covers `remote-agent-memory`, `reading-companion` and the clone
configured by an enabled [vault policy](instance-switches.md#personal-knowledge-vault).
It guards against habit and mistakes and is not a security boundary:
the agent owns the clone and can remove the hook or use `--no-verify`.

A fork you modify is tier 0; merging upstream into it means reviewing the upstream diff like tier 1 code. The
rule ships to every agent in `host/lib/prompts/agent-tasks.md` ("Repo trust tiers"; dev jobs get a short version in
`lib/prompts/dev-job-rules.md`). Promoting a tier-1 repo to tier 2 means a PR, not a flag.

### Third-party repos (ra-sandbox)

The owner sometimes wants the agent to try a repo found online: a CLI, a scraper, a demo. That code is
untrusted. The agent's own processes can read the CLI logins (`~/.claude*`, `~/.codex*`), deploy keys
(`~/.ssh`), every clone in `~/workspace`, `~/agent-memory`, and the instance role's AWS credentials from
the metadata endpoint (169.254.169.254). A `postinstall` script run directly on the host could take all of it.

This is tier 1 in [Repo trust tiers](#repo-trust-tiers) above.

**Flow** (`host/bin/ra-sandbox`; the rules are in `lib/prompts/host-tools/sandbox.md` for chats (the core rule in
`agent-tasks.md`) and in `lib/prompts/dev-job-rules.md` for dev jobs):

1. `ra-sandbox fetch https://github.com/OWNER/REPO [--ref SHA|TAG]` makes a `--depth 1` HTTPS fetch into
   `~/sandbox/OWNER__REPO`. It runs with no user/system git config (no credential helper, URL rewrites
   or LFS filters), no prompts, https only, an empty hook template with `core.hooksPath=/dev/null`, and no
   submodules. The commit lands in `~/sandbox/.meta/OWNER__REPO.json`, outside the repo dir, so the repo's code can't change it.
   `--ref SHA` prints a warning (and the review repeats it): GitHub serves any commit of the repo's fork network
   through the parent repo, so a SHA may exist only in someone's fork. A depth-1 fetch can't check that; prefer a tag or branch.
2. `ra-sandbox review DIR` (`lib/sandbox_review.py`) reads the files without running anything. It prints a
   checklist: install/build hooks (package.json lifecycle scripts, setup.py, unusual or in-tree pyproject
   backends, Makefiles, `*.sh`, build.rs, binding.gyp, registry overrides in .npmrc/pip.conf), git/URL
   dependencies, `curl | sh`, base64 blobs and decode-then-eval, binaries, network endpoints, symlinks that
   leave the repo, and submodules. `run` refuses a repo that was never reviewed. The agent reports the findings
   to the owner before the first run (a rule in the instructions; the code can't check it).
3. `ra-sandbox run DIR [--net off|on] [--mem 1G] [--time 30m] -- CMD` runs CMD under bubblewrap (the AppArmor
   `bwrap` profile, see "Codex sandbox" in [the host and its agents](host.md#2-the-host-and-its-agents)):
   - **Filesystem:** the repo at `/work` (rw), a scratch HOME `/home/sandbox` and `/tmp` from
     `~/sandbox/.scratch/OWNER__REPO/` (pip/npm/cargo/go caches live there; it's wiped on re-fetch), the repo's `.git` read-only (so the code can't plant a `core.fsmonitor` or hook that a later `git` on the host would run; both are bound by an `O_NOFOLLOW` fd, so a `.git` symlink can't redirect the mount),
     read-only `/usr` with `/usr/local/{bin,sbin}` hidden, and a short allowlist of `/etc` files (TLS roots,
     loader cache, time zone). It also gets a generated `passwd`/`group`/`hosts`. Nothing under `/srv`, `/opt`, `/root`,
     `/home`, the rest of `/etc`, other `~/sandbox` repos or the metadata is mounted. The environment is cleared.
   - **Namespaces:** new user, PID, IPC, UTS, cgroup and network namespaces, all capabilities dropped,
     `--new-session` (no TIOCSTI into the agent's terminal), `--die-with-parent`. `sudo` can't work in it
     (no-new-privs, and no sudoers or setuid helpers it can reach).
   - **Network:** the sandbox's network namespace only has `lo`, so with `--net off` (the default) nothing
     leaves the sandbox: no route, so no DNS, no egress, no metadata endpoint. With `--net on` the namespace
     stays the same. Only `lib/sandbox_relay.py` (inside, 127.0.0.1:3128) forwards to a Unix socket that's
     bind-mounted in. Behind it, `lib/sandbox_net.py` (outside, a thread of `ra-sandbox`) is an HTTP CONNECT/
     plain-HTTP proxy. It resolves the name itself and connects only if every address is public
     (`ipaddress.is_global`, IPv4-mapped/NAT64 unwrapped) and the port is 80 or 443. It connects to the
     address it checked. So 169.254.169.254 / `fd00:ec2::254`, the VPC (incl. its DNS), this host's
     localhost services (MCP servers) and every other private range are refused, whatever the spelling
     (`0xa9fea9fe`, octal, a DNS name pointing there). `http(s)_proxy` and npm's proxy settings point at
     the relay; pip, npm, git, curl, cargo and go all use them. Each decision is logged to `.scratch/…/net.log`
     (control characters escaped, hosts must be a DNS name or IP literal, so the sandbox can't forge log lines)
     and counted at the end of the run. The proxy runs in ra-sandbox's process, outside the run's cgroup, so it
     caps what the sandbox can make it hold: 32 connections at once (more are closed and counted) and 20 s for a
     whole request head.
   - **Limits:** with the agent's systemd user manager (lingering, enabled by `agentctl install`), each
     run is a `systemd-run --user --scope` with `MemoryMax=--mem`, `MemorySwapMax=0`, `TasksMax=1024`
     and `CPUWeight=50`, so a build can't push the chat or Remote Control into swap. Without the user
     manager, ra-sandbox falls back to `RLIMIT_DATA` = `--mem` per process (not in total) and `RLIMIT_NPROC` =
     the agent user's current task count + 512 (a fork bomb stops there). Always: `RLIMIT_CPU` = `--time` × CPUs
     (it sums a process's threads; a safety net, the wall clock is the real limit), no core dumps, stdin is
     `/dev/null`, and the wall-clock `--time` (default 30 min) after which the whole process group is killed (exit 124).

Why a proxy and not pasta/slirp4netns or nftables: no root, no extra package, and the rule is "public
addresses only", not just "not 169.254.169.254". pasta/slirp4netns would need their own egress filter
for the metadata endpoint and the host's loopback. A host-wide nftables rule can't tell sandbox traffic
from the agent's own (same uid), short of cgroup matching. The cost: only proxy-aware TCP to 80/443.
Raw sockets, UDP, SSH remotes and other ports don't work. Pick the step that needs the network (usually
the dependency install) and run the build and tests with `--net off`.

What it doesn't cover: kernel bugs in user namespaces (bwrap shares the host kernel), CPU/disk exhaustion
beyond the limits above (the repo dir and scratch are on the data volume; there is no quota), and the
agent itself carelessly reading a planted symlink or copying output back into a tier-0 repo (the review
lists symlinks and the instructions say not to). Native builds use `build-essential`, installed by
`agentctl install`. Runtimes not in `/usr` (a newer Node, Rust) go into the scratch HOME from inside the
sandbox with `--net on`. The 2 GB swap file (`ensure_swap`) is already there for builds and the agents together.
The rules reach Telegram chats, scheduled tasks and dev jobs, but not Remote Control sessions (they only
get the owner's `INSTRUCTIONS.md`). In Codex chats an exec-policy rule runs `ra-sandbox` outside Codex's own sandbox (bwrap can't nest, and
`~/sandbox` isn't a Codex writable root). A running `ra-sandbox run` counts as busy for `agentctl idle-check`.

Lingering is a wider change than ra-sandbox needs: the agent's user manager starts at boot, so the agent (or
an injected prompt) could enable `~/.config/systemd/user` units or timers that start with the host, and
`systemd-run --user` processes run outside `remote-agent-chat.service` (not stopped by its restart) and without a
dev job's `RA_CLI_GUARD` PATH. That's no new privilege (same uid, same files), only persistence: the same
"a script that runs it" gap as crontab-like tricks. Check `systemctl --user list-unit-files --state=enabled`
as the agent if in doubt.

Later option, not built: `ra-sandbox run --remote` on a throwaway CodeBuild build (more RAM, nothing of
the host at all). The deployer's CodeBuild project has prod-apply rights, so this would need its own
project, role (no permissions beyond logs) and source upload. That's a new deployer-stack change for a laptop apply.
