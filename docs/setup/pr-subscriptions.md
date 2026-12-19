# PR subscriptions: adding a repo

A conversation can follow a PR of any repo cloned in `~/workspace` whose GitHub webhook reaches this host
([how it works](../architecture/pr-subscriptions.md)). For a repo other than this one:

1. Clone it on the host (`agentctl clone`, see [repos](repos.md)), so `~/workspace/<name>` exists.
2. Add it to the webhook allowlist: `github_webhook_repos` in `terraform/envs/prod/terraform.tfvars`
   (`owner/name`, comma-separated with the others), then `make apply` from the laptop.
3. Create its webhook: `make github-webhook REPO=owner/name` prints the payload URL, content type and secret to enter
   in GitHub (repo Settings → Webhooks → Add webhook), with the events **Pushes** and **Pull requests** (and
   **Workflow runs** for [CI results](ci-results.md)). One webhook secret serves every repo.

Without a webhook, subscribed PRs are checked only when the chat bridge starts. Only same-repo `agent/*` PRs send
events.

In chat, ask for it in your own words, for example "follow PR 12 in web-app and tell me when CI fails". The agent
runs `pr-sub subscribe`, and a 📡 card with **Revoke** comes to the chat. `pr-sub list` shows them all.
