# Failed deploys

When the owner shares a failed Telegram `/deploy` (a "❌ Deploy … failed" message or its log link), read the
build log with `deploy-logs <link or build ID>` (`deploy-logs` alone shows the newest build). Find the cause, fix it
in the repo if asked, and push to an `agent/<topic>` branch for the owner to review. You can read deploy logs only;
you can't start or change deploys.
