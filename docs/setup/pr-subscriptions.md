# Add a repo for Subscriptions

A Subscription lets one conversation follow a PR of any repo cloned in `~/workspace` whose GitHub webhook reaches this host
([how it works](../architecture/pr-subscriptions.md)). For a repo other than this one:

1. Give the agent the repo the way any repo is added ([repos](repos.md#giving-the-agent-repos)): clone it on the
   host so `~/workspace/<name>` exists, and give the host's GitHub identity access to it (the GitHub App installed
   on it, or the PR token covering it: [dev jobs](dev-jobs.md)). The bridge reads the PR with that identity.
2. Add it to the webhook allowlist `github_webhook_repos` in `terraform/envs/prod/terraform.tfvars`. It's a list of
   `owner/name` strings, so keep the repos already on it (by default only `github_repo` is):

   ```hcl
   github_webhook_repos = ["owner/remote-agent", "owner/web-app"]
   ```

   From the repo root on the laptop, run `make deploy` to update the webhook and the host's copy of the
   allowlist.
3. Create its webhook: `make github-webhook REPO=owner/web-app` prints the payload URL, content type and secret to
   enter in GitHub (repo Settings → Webhooks → Add webhook), with the events **Pushes**, **Pull requests** and
   **Pull request reviews**. One webhook secret serves every repo.

Without a webhook, subscribed PRs are checked only when the chat bridge starts (it scans every repo a dev job ran on
or a live Subscription follows). There is no polling timer. For same-repo `agent/*` PRs, the PR Subscription Feed reports new
commits, readiness, merges, closures and dev job progress and results. CI results, PR comments
and GitHub reviews alone don't trigger events, except a marked [review from outside](dev-jobs.md).

During a dev job, the conversation gets each published change with its check result and commit,
plus the findings from each review. It can stay silent when work is on track or flag drift and
repeated findings. The last review comes with the result. If the job runs out of rounds, the
conversation recommends a next step. These read-only assessments use the subscribed session
and its usage allowance. The job keeps running even if an update fails.

Follow a branch or job before its PR exists to get one event when the PR opens ready for review.
With `pr.review`, that event can start a review once per commit SHA. With `loop.extend`, once, when the PR's
dev loop ends with all rounds used and findings left, the event can continue that loop for up to your dev review
rounds setting at the time you subscribed, and those rounds make fixes. An existing PR waits for the next
change. A draft sends a ready event when it leaves draft. If a running job opens the PR, its first update
covers the opening without a separate ready event or review.

In chat, ask for it in your own words, for example "follow PR 12 in web-app and tell me when it's ready for review".
The agent runs `pr-sub subscribe`, and a 📡 card with **Revoke** comes to the chat. Ask "what PRs am I following?"
for `pr-sub list`.

**Revoke** queues a request for up to 24 hours without waking the host. The Subscription and any review or
loop extension grant remain active until the host cancels them. Revoking doesn't stop a loop extension that
already started: stop that job with `/stopjob ID`. Only a closed card confirms cancellation. If the card
is still open after 24 hours, tap **Revoke** again.
