Part of the setup and usage guides. Index: [README](../../README.md).

## Day to day

| Command        | Does                                                    |
|----------------|---------------------------------------------------------|
| `make stop`    | Stop the instance (keeps disk + login)                  |
| `make start`   | Start it; the agent service comes back on its own       |
| `make state`   | running / stopped                                       |
| `make status`  | Service + auth status                                   |
| `make attach`  | Watch the agent's tmux console (detach: `Ctrl-b d`)     |
| `make deploy`  | Ship changes to `host/` or `agent_settings`/provider (`NOW=1`: restart even mid-session) |
| `make repo-add REPO=o/r` | Give the agent write access to one repo + clone it |
| `make shell`   | Root-capable shell (then `sudo -iu agent`)              |
| `make telegram-setup` / `make wake-shortcut` | Phone wake setup (see below) |
| `make github-webhook REPO=o/r` | GitHub webhook for PR conflict cards (see "PRs that start to conflict") |
| `make deploy-key` / `make deploy-sync` | Telegram `/deploy` setup (see below) |
| `make deploy-allow SHA="<sha> ..."` | Let commits not merged on GitHub through Telegram `/deploy` (see below) |
| `make deploy-mark SHA=<sha>` | After a laptop deploy of a rewritten `main`: Telegram `/deploy` checks commits from `<sha>` on |

From your phone you can also start/stop the instance in the AWS Console app.

`make deploy` restarts the agent (ending Remote Control sessions) only when needed, and waits until it's idle
unless you pass `NOW=1`. A failed health check rolls the host back. Details:
[what restarts after a deploy](../architecture/shipping.md#6-shipping-changes).
