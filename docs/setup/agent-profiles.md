# Named agent profiles

A profile gives an execution destination its own ID, name and defaults. Two profiles can share the
same DeepSeek Pro alias and gateway binding. Claude and Codex profiles keep the selected login.
The gateway's single credential binding has no account label. Profiles store no credentials.

## Manage profiles

Profile proposals require the ordered destination catalog and the shared execution settings validator.
On a host with both installed, ask the agent in chat to propose a change. The owner controls the change
with Approve or Discard under the exact preview. The route proposal limits and turn restrictions also apply.

```sh
sudo ra-routes profiles
sudo ra-routes profiles propose create deepseek-pro 'DeepSeek Pro Max' '{"turn_timeout_seconds":120}'
sudo ra-routes profiles propose create deepseek-pro 'DeepSeek Pro'
sudo ra-routes profiles propose rename PROFILE_ID 'DeepSeek Pro Long'
sudo ra-routes profiles propose settings PROFILE_ID '{"turn_timeout_seconds":90}'
sudo ra-routes profiles propose retire PROFILE_ID
sudo ra-routes profiles references PROFILE_ID
```

The create command accepts a built-in ID. For a gateway provider, choose an ID with an exact alias,
such as `deepseek-pro` or `local-luna`. The legacy `local` route still follows the host's configured alias.
Pick a different profile name freely. A name such as
DeepSeek Pro Max has no effect on model or reasoning effort. Use `{}` with the settings command
to clear the saved defaults. The platform applies its limits on each attempt.

Retiring a profile preserves its ID for saved references and history. The approval shows the reference
count and a short list. Use `sudo ra-routes profiles references PROFILE_ID` for every route, task and
conversation that still refers to it. `/routes` shows active names and IDs, plus retired IDs that routes still use.

## Select a profile

Use `/agent` to find the profile's ID. Use `/new PROFILE_ID` to start a
conversation with it. A bare `/new` keeps your profile. Choosing another destination replaces it.
A [chat fallback](routing.md#telegram-chat-fallback) ranks the selected profile by ID, uses the fallback's
own binding and offers the original profile ID as the return command.
Parked conversations keep their selection across a rename. A retired profile
stays visible by ID and refuses new attempts.

- **Scheduled task:** pass `--profile PROFILE_ID` to `agent-tasks create`. The Confirm card shows the
  stable ID. An explicit `--account` still requires that login. A gateway profile has its own single
  binding and has no selectable account.
- **Routing default:** `/routes set task PROFILE_ID [down|top|none]`. This also works for `email`
  and `followup`.
- **Global chain:** add the ID at the desired rank. Two profiles using the same alias keep their
  separate positions. Use `top` to restart at the head after the profile fails, even when it has a rank.
- **Dev jobs:** use a supported built-in destination. Profile settings apply to provider chat attempts.

Retirement checks route and chain references under the routing lock. It also reads the saved task
and conversation IDs again when the owner approves. A changed reference list needs a new preview.
A task or conversation saved concurrently can retain the retired ID and reports it as unavailable
when selected or run.

## Execution and traces

Route approval, dispatch and `/routes` use the same destination catalog. Existing DeepSeek
`personal` records still resolve to the gateway binding. Ordered dispatch checks that a
profile is active before each launch. If a profile retires after planning, dispatch records
the skip and checks the remaining destinations in order.

The versioned configuration fingerprint measures the stable destination ID, provider, account
label, exact model alias and allowlisted effective launch settings. Unknown values stay distinct
from confirmed values. Profile names, prompts, tool payloads and credentials stay out of the
fingerprint. The attempt ID joins child events within a trace. The warehouse keeps logical runs
and individual attempts at separate grains.
