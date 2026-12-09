# Slack mention pilot

Use a personal Slack workspace and a test channel on an always-on host. Every turn starts
with a fresh `@agent` mention from the enrolled owner. The reply stays in that Slack thread.

## Set up the workspace

1. Create a Slack app with a bot user named `agent`. Enable **Socket Mode** and generate an
   app-level token with `connections:write`.
2. Add bot scopes `app_mentions:read`, `chat:write`, `channels:read`, and `users:read`.
   Add `groups:read` if using a private channel. Enable Event Subscriptions and subscribe
   only to the bot event `app_mention`. Install the app into the test workspace and copy
   its Bot User OAuth Token. Leave interactivity and token rotation off for this pilot.
   [Socket Mode setup](https://docs.slack.dev/apis/events-api/using-socket-mode/)
   [Mention event](https://docs.slack.dev/reference/events/app_mention/)
   [Slack scopes](https://docs.slack.dev/reference/scopes/)
3. Create a regular channel such as `#agent-pilot` in that workspace. Invite the bot using
   Slack's channel settings or `/invite @agent`. Keep the channel internal with no pending
   Slack Connect invitation. Use a channel where you can share the test prompts and replies.
4. Collect the App ID from the app's Basic Information page, the workspace ID from the
   workspace URL in Slack's web client, the owner member ID from their profile menu, and
   the channel ID from its details or link. Use IDs in the configuration.

## Set up the host

1. On Ubuntu, install the `python3-websockets` package. On the existing host, use the normal
   host deploy after merge. On a Slack-only Linux host with systemd, place the merged
   checkout's `host/` contents under `/opt/remote-agent`, owned by root and readable by the
   service. Copy `remote-agent-slack.service` and `remote-agent-channel-check@.service` from
   `/opt/remote-agent/systemd/` to `/etc/systemd/system/`. The standalone service uses local
   settings and credentials and can start without AWS or `agentctl install`.
2. Create `/etc/remote-agent` if needed with `sudo install -d -m 0755 /etc/remote-agent`.
   Create `slack.json` there, owned by root and readable by the service (mode `0644`).
   Use a stable, unique `install_id`. Use a new ID when enrolling a different app, workspace
   or owner.

   ```json
   {
     "install_id": "personal-slack-pilot",
     "workspace_id": "T_REPLACE",
     "app_id": "A_REPLACE",
     "owner_user_id": "U_REPLACE",
     "channels": ["C_REPLACE"],
     "backend": "openai",
     "model": "gpt-4.1-mini"
   }
   ```

3. Use a dedicated OpenAI API project and a restricted project key with write access to
   Chat Completions. Enable the selected model in that project. The pilot uses metered API
   calls. It sends the accepted Slack text and recent replies to the model. Use test data
   you can send there.
   [OpenAI API projects](https://help.openai.com/en/articles/9186755-managing-projects-in-the-api-platform)
4. Create `/etc/remote-agent/slack.credentials.json` as `root:root`, mode `0600`. Edit it
   directly with `sudoedit`. Set the JSON keys `app_token` (the app-level token starting with
   `xapp-`), `bot_token` (the bot token starting with `xoxb-`), and `model_key` (the restricted
   project key). Systemd passes a private credential copy to the service. Keep these
   values out of chat, shell arguments, Git and `slack.json`.
5. For a Slack-only install, use the work example in [Instance switches](../architecture/instance-switches.md).
   On a full remote-agent host, set `channels.slack` to `true` and run `sudo agentctl install`
   to manage Slack with the other channels. On a standalone host, run `sudo systemctl daemon-reload`,
   then `sudo systemctl enable --now remote-agent-slack.service`.
   To turn off Slack, set `channels.slack` to `false` and apply the change as described in
   [Instance switches](../architecture/instance-switches.md). Existing installs without a switch
   file can still enable and disable Slack directly with systemd.

## Smoke test

- Post `@agent Remember the code blue kite.` in the test channel. Expect the reply in a
  thread under that message.
- In that thread, post `The new code is red boat.` without a mention. Expect silence.
  Then post `@agent What code did I ask you to remember?` Expect `blue kite`.
- Start a separate thread with an ordinary channel message. In its replies, post
  `@agent What code did I ask you to remember?` Expect no knowledge of `blue kite`.
  Teach it a different code, then ask again with another mention to check continuity.
- Restart `remote-agent-slack.service`. Ask for each code again with fresh mentions to
  check that each thread kept its own context. Try a mention-only message and an edited
  message with a newly added mention. Expect silence.
- If the bot stays silent, check `sudo journalctl -u remote-agent-slack.service`.
  Check the allowlist, workspace, app, enrolled user and channel sharing settings.
  With `channels.slack` set to `true`, missing model settings or credentials fail startup.
  The legacy pilot can still connect and reply with setup instructions when its model is missing.

Thread text and metadata-only traces live under the private systemd state directory
`/var/lib/remote-agent-slack`. Completed events and context age out after seven days
(on restart or when accepting a new mention). On shutdown the service stops intake and
allows the current operation up to 60 seconds to finish. Queued turns and saved replies
resume on restart. If the model result was interrupted before it was saved, the service
runs the model again. If a Slack post has an uncertain outcome, the service closes the
reply. Check the thread and send a fresh mention if you still need an answer.

The offline fixture covers Slack response shapes and disconnects. Verify app installation,
scopes, channel metadata, client mention and thread behavior, and model access in your
workspace. Slack's channel lookup and post are separate calls. Sharing can change between
them. [Slack Connect](https://docs.slack.dev/apis/slack-connect/)
