Part of the setup and usage guides. Index: [README](../../README.md).

## Activity log

Everything you approve, tap or trigger ends up in one read-only record, so the agent can check what actually
happened before it tells you: every Telegram button (Send / Discard, Share, Approve, Create, Confirm / Cancel,
Deploy, Continue / Wait, Bot / Me), the commands that change something (`/wake`, `/sleep`, `/deploy`, `/sendas`,
`/cancel`, `/at`, `/every`, `/homeline`, `/laptop`, `/idle`; the chat's `/new`, `/stopjob`, `/here`, `/chats <n>` and `/agent`), the
outcome on the host (email sent, share made, event changed, repo cloned, request expired, power-off, forwarded mail
marked read, labeled, archived or refused, a mail turn queued, a home-line use as the browser reported it), and each
Telegram deploy's result, including an automatic rollback on the host. A deploy's lines (your `/deploy`, the
build's result, the host's update) all carry the commit's full SHA, also when you typed a short one.

```
activity                                   the last 7 days, newest first
activity --since 2d|12h|2026-12-01 --source deploy -n 100
```

One line each, in your time zone: `12/02 09:05 PST · email send · approved · owner · a1b2c3d4e5f6 · to
hotel@example.com: Late check-in`. No sudo: the agent can read it, but neither half can be written by it. The
host's half (`/srv/agent/activity/`) is written only by the root tools; the wake bot's half is an S3 bucket only
the Lambda (and the deploy build) can write and the host role can only read. No bodies, tokens or file contents,
just ids, names and outcomes. Kept 400 days; costs cents a year. Details:
[docs/ARCHITECTURE.md, "Activity log"](../architecture/activity-log.md#activity-log).

The conversation that asked for something also learns what you decided: its next turn starts with a line
like `[19:49 owner cancelled task t4b6a: 'One time: tonight 22:00 …']`. No extra message, nothing is woken. A
request made with `--notify-agent` (`ra-repo request`, `ra-app`), a failed deploy and a rollback start one turn
in that conversation instead ("🔔 After your decision"; at most 6 a day). Details:
[docs/ARCHITECTURE.md, "Owner decisions reach the agent"](../architecture/telegram.md#owner-decisions-reach-the-agent).
