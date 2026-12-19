# Check, pause or enable website chat with siteControl

[`siteControl`](../../host/apps/siteControl.json) is an optional [ra-app](ra-app.md) integration.
It runs the pinned `tools/chat_control/control.py` client with Python 3.12 and the standard library.
It has its own user, read-only deploy key, pin and token. [siteStats](site-stats.md) stays read-only
and needs no changes. Neither app needs the other.

## Set up the host

Use your authenticated Mac as your usual user from the root of this checkout after merge.
Use the AWS profile for this install and a `gh` login that can add a deploy key to the site repository.
Start with an isolated Worker. Check the site's `tools/chat_control/README.md` and `docs/chat-control.md`
for the client and Worker contract. The Worker must already have its own `CONTROL_TOKEN`.

1. In the gitignored `terraform/envs/prod/terraform.tfvars`, add both settings inside `agent_settings`.
   Replace the examples with your trusted GitHub repository and exact lowercase Worker DNS name.
   Leave out the scheme, port and path. The proxy permits only CONNECT to this name on port 443.
   The client verifies TLS and refuses redirects.

   ```hcl
   site_control_repo = "example-owner/example-site"
   site_control_host = "switch.example.test"
   ```

2. Run `make deploy`. With either setting absent the app stays disabled.
   If you have never set up signed approvals, run `make email-approval-key` once.
   Running it again rotates the shared key and webhook secret.
3. Run `make app-add APP=siteControl`. Check the Worker, repository and proposed `main` commit.
   Review the client at that commit before tapping **Approve**. The code receives the bearer even
   on a read. Confirm that status and previews only read and that writes verify the confirmation code.
4. Put the matching Worker token in a private file outside the checkout. Use 64 lowercase hex
   characters, unique to this environment. Keep it out of chat, command arguments, Git and Terraform.
   Replace the path below. The helper encrypts the file for the host.

   ```sh
   make app-secret APP=siteControl NAME=CONTROL_TOKEN FILE=/private/path/control-token
   make app-status APP=siteControl
   ```

   Confirm the pin, the single network destination and `CONTROL_TOKEN: set`. Remove the temporary file.

## Read and verify

Run `make shell` on the Mac. In the host's SSM shell, run these commands from any directory.
You can also ask the chat agent to run them. Handle one request at a time.

- **Read** with `sudo ra-app siteControl check`. A fresh Worker reports `Owner enabled = no`
  and `Chat available = no`. Use `sudo ra-app siteControl status` for local setup and pending requests.
- **Pause** with `sudo ra-app siteControl pause`. Check the Worker, action and current flags in the
  preview. The switch stays unchanged while the request waits for your tap. Tap **Approve**, wait for
  `Verified action = pause`, then run `sudo ra-app siteControl check` again. Expect both flags to be
  `no`. Pause blocks new turns. Calls already admitted can finish and incur charges.
- **Enable** only when intended. Run `sudo ra-app siteControl enable`, review and approve the preview,
  wait for `Verified action = enable`, then run `sudo ra-app siteControl check`. Expect
  `Owner enabled = yes`. Availability can still be `no` when inference is unavailable.
  Pause and verify again after an isolated test.

Each preview reads status. On approval the client checks the host, action and both flags against the
preview code, sends one POST and checks the response against a fresh GET. Control requests can incur
Worker and Durable Object usage. Deploying the host alone sends no requests to the Worker.

## Recover

- **Discard** unwanted requests. After a timeout or failed verification, the write may have reached
  the Worker. Check `sudo ra-app --status ID`, resolve pending requests and read the switch again
  before requesting a new preview. A delayed enable could undo a pause. Never assume a failed read means paused.
- For a bad token, verify the destination and repeat the encrypted upload. Rotate a compromised token
  at the Worker first. Rotation invalidates pending write previews.
- For a new client, run `sudo ra-app siteControl update` on the host and review the new pin.
  A changed manifest or destination needs a fresh pin. For a different repository, remove the old
  deploy key on GitHub first. After changing either setting, deploy and repeat setup from `make app-add`.
  The token is scoped to the repository and Worker. Each pair has a separate
  `CONTROL_TOKEN.<hash>` file under `/srv/agent/secrets/apps/siteControl/`.
- To disable host access, remove both settings and deploy. This leaves the switch, pin and stored
  tokens in place. Pause and verify first if needed. Revoke the deploy key and rotate the Worker token
  to retire access permanently.
