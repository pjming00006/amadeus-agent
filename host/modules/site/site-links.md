# Manage private website short links with siteLinks

[siteLinks](apps/siteLinks.json) runs the pinned Python client from your site repository.
You approve the code when you pin it. **Create and disable take effect immediately**
without a card. The [agent guide](apps/siteLinks.md) limits writes to your requests.

## Set up the host

First follow your site repository's `docs/links.md` to enable the API and set a dedicated
`LINKS_TOKEN` on the site. The client needs Python 3.10 or later and the standard library.

On your laptop, use your usual account from the root of this checkout after merge.
Use the AWS profile for this install and a `gh` login that can add a deploy key.

1. In the gitignored `terraform/envs/prod/terraform.tfvars`, add both settings to
   `agent_settings`. Replace the examples with your trusted GitHub repository and the exact
   HTTPS origin. Use a lowercase hostname without a port, path or trailing slash.

   ```hcl
   site_links_repo   = "example-owner/example-site"
   site_links_origin = "https://www.example.test"
   ```

2. Run `make deploy`. Without both settings the app stays disabled.
   If signed approvals have never been set up, run `make email-approval-key` once.
   Running it again rotates the shared approval key and webhook secret.
3. Run `make app-add APP=siteLinks`. Check the repository, origin and proposed commit on
   `main`. Review `tools/site_links/` and `tools/chat_control/chat_transport.py` at that
   commit before tapping **Approve**. Even a list run gets the bearer token.
4. Put the matching token (64 lowercase hex characters) in a private file outside either
   checkout. Keep it out of chat, Git, command arguments and Terraform. Replace the file
   path below. The upload helper encrypts the file for the host.

   ```sh
   make app-secret APP=siteLinks NAME=LINKS_TOKEN FILE=/private/path/links-token
   make app-status APP=siteLinks
   ```

5. Remove the temporary file. Confirm the pin, `LINKS_TOKEN: set` and one allowed hostname.
   The host sets `SITE_ORIGIN` and `HTTPS_PROXY=http://127.0.0.1:3128`. The relay allows
   only HTTPS tunnels to the configured host on port 443.

Ask the agent to list links to check access. For client updates, ask it to run
`sudo ra-app siteLinks update` and review the new pin. Changing the repository or origin
requires a fresh pin and token upload. Remove either setting and deploy to detach the app.
Existing short links stay live until disabled on the site.
