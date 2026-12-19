# Read website chat usage and control the switch with siteControl

[`siteControl`](../../host/apps/siteControl.json) is an optional [ra-app](ra-app.md) integration.
The pinned Python 3.12 clients in `tools/chat_control/` use the standard library and one HTTPS relay.
`control.py` receives only the control token. The optional `report.py` receives only the report token
and reads `GET /v1/report` on the same Worker. [siteStats](site-stats.md) covers site traffic separately.

## Upgrade an existing install

**Pause before deploying.** The new manifest invalidates the old pin even at the same site commit.
All four verbs need a fresh pin, including the emergency switch. This applies even if you skip reporting.

1. Resolve any pending requests, especially an enable. Ask the agent to [pause and verify](#read-and-verify)
   with the current pin. Wait for both flags to read `no` before deploying.
2. After merge, run `/deploy <merge sha>` in chat. Keep the repository and Worker settings unchanged.
3. Ask the agent to run `sudo ra-app siteControl update` on the host. Review the Worker, repository
   and clients at the proposed commit on `main` before approving. For reporting, check that the commit
   includes `tools/chat_control/report.py` and the Worker supports the report endpoint.
4. Ask for `sudo ra-app siteControl check` again. Confirm both flags still read `no`.
   The existing control token still works for the same repository and Worker.
   [Set up reporting](#optional-daily-report) if wanted. Enable only by a separate approved request.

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
   Review the clients at that commit before tapping **Approve**. The code receives a bearer even
   on a read. Confirm that status and previews only read and that writes verify the confirmation code.
4. Put the matching Worker token in a private file outside the checkout. Use 64 lowercase hex
   characters, unique to this environment. Keep it out of chat, command arguments, Git and Terraform.
   Replace the path below. The helper encrypts the file for the host.

   ```sh
   make app-secret APP=siteControl NAME=CONTROL_TOKEN FILE=/private/path/control-token
   make app-status APP=siteControl
   ```

   Confirm the pin, the single network destination and `CONTROL_TOKEN: set`. Remove the temporary file.

## Optional daily report

You can skip this step. Missing or invalid report credentials leave check, pause and enable available.

1. While paused, confirm the approved commit includes `tools/chat_control/report.py` and the Worker
   has a dedicated `REPORT_TOKEN`. Use the same 64 lowercase hex characters in a private file on your
   Mac outside the checkout. Never reuse `CONTROL_TOKEN` or put either value in chat, command arguments,
   logs, Git or Terraform.
2. As your usual user at the root of this checkout on the Mac, upload the file once with the encrypted
   helper. Replace the example path. Check for `REPORT_TOKEN: set` and remove the temporary file.

   ```sh
   make app-secret APP=siteControl NAME=REPORT_TOKEN FILE=/private/path/report-token
   make app-status APP=siteControl
   ```

3. Ask the agent for website chat usage. It runs `sudo ra-app siteControl report` on the host without
   arguments or an approval tap. Verify a successful read with the expected budget day and limits.
   A stored token alone doesn't verify access. Check the switch again before deciding whether to enable.

The report gives daily aggregates. Keep conservative spend, budget held for pending work and remaining
budget separate. Usage can incur costs even when delivery fails. Report reads can incur Worker and
Durable Object usage.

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
- For a bad token, verify the destination and repeat the matching encrypted upload. Rotate a compromised
  token at the Worker first. Rotating the control token invalidates pending write previews.
- For a new client, run `sudo ra-app siteControl update` on the host and review the new pin.
  A changed manifest or destination needs a fresh pin. For a different repository, remove the old
  deploy key on GitHub first. After changing either setting, deploy and repeat setup from `make app-add`.
  Each repository and Worker pair has its own `CONTROL_TOKEN.<hash>` and optional `REPORT_TOKEN.<hash>`
  under `/srv/agent/secrets/apps/siteControl/`.
- To disable host access, remove both settings and deploy. This leaves the switch, pin and stored
  tokens in place. Pause and verify first if needed. Revoke the deploy key and rotate the Worker tokens
  to retire access permanently.
