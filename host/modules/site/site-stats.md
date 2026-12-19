# Read site traffic reports with siteStats

[`siteStats`](apps/siteStats.json) is an optional [ra-app](../../../docs/setup/ra-app.md) integration.
It runs the Python 3 reporter in your site repository on demand. The reporter must work with
`python3 -I tools/site_stats/report.py`, use only the standard library and honor the HTTPS proxy.
The only allowed host is `api.cloudflare.com`. The runner sets `TZ` to the owner's time zone.

## Choose the repository and approve the code

On your Mac, run the setup commands as your usual user from the root of this checkout after merge.
Use an authenticated `gh` account that can add a deploy key to the site repository.

1. Confirm the reporter is on `main`. In the gitignored `terraform/envs/prod/terraform.tfvars`,
   add `site_stats_repo = "example-owner/example-site"` inside the existing `agent_settings` map.
   Replace the example with the GitHub `owner/name`. Keep credentials out of Terraform.
2. Run `make deploy`. This installs the host bundle and config. Without that setting, a normal
   `/deploy <merge sha>` leaves the app disabled.
3. If you have never set up signed approvals, run `make email-approval-key` once.
   Running it again rotates the shared approval key and webhook secret.
4. Run `make app-add APP=siteStats`. It registers a read-only deploy key for the configured
   repository and proposes a commit. No agent checkout or write key is needed.
5. Check the repository and commit on the approval card. Review the code under `tools/site_stats/`
   before tapping **Approve**. Approved code can read the app's secrets.

## Store the three values

Use a dedicated Cloudflare token with **D1 Read** only. The token may allow reads across the
account. The reporter targets the single database selected by `CLOUDFLARE_DATABASE_ID`.
The proxy limits destinations and cannot enforce the database choice.

On the Mac, put each value in its own private, single-line file outside the checkout.
Replace the file paths below. Each command sends an encrypted value to the host.

```sh
make app-secret APP=siteStats NAME=CLOUDFLARE_API_TOKEN FILE=/private/path/token
make app-secret APP=siteStats NAME=CLOUDFLARE_ACCOUNT_ID FILE=/private/path/account-id
make app-secret APP=siteStats NAME=CLOUDFLARE_DATABASE_ID FILE=/private/path/database-id
make app-status APP=siteStats
```

Check that the approved commit is pinned and all three names show `set`.

## Check a report

Run `make shell` on the Mac. In the host's SSM shell, from any directory, run
`sudo ra-app siteStats report --days 1`. Check that it prints a one-day report.
Omit `--days` for the reporter's default or pass a whole number from 1 through 90.
There is no SQL, database override or write option.

For a newer commit, run `sudo ra-app siteStats update` on the host and review the card.
The old pin stays active until approval. To switch repositories, remove the old deploy key
from GitHub, change the setting, deploy and repeat `make app-add` and approval.
Removing the setting and deploying disables runs. It leaves the app's secrets and pin on disk.
