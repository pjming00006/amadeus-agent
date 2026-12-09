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

- **Task or follow-up:** use `agent-tasks create|followup --profile NAME_OR_ID` to pin a profile.
  The card and `agent-tasks list` show its ID or `default`.
- **Edit a task:** use `agent-tasks edit ID --profile NAME_OR_ID`. Use `--profile default` to clear a pin.
- **Dev job:** use `agent-dev start --profile NAME_OR_ID`. Dev jobs require a profile supported for dev work.
- **Kind default:** use `/routes set KIND PROFILE [down|top|none]` for `task`, `followup`, `email` or `dev`.
- **Global chain:** put profile IDs in order with `/routes set chain ID …`. Profiles with the same model
  keep separate positions.

Background work without a pin uses its kind default or starts at the top of the chain.
[Fallback modes](routing.md)

Retirement checks route and chain references under the routing lock. It also reads the saved task
and conversation IDs again when the owner approves. A changed reference list needs a new preview.
A task or conversation saved concurrently can retain the retired ID and reports it as unavailable
when selected or run.

## Execution and traces

Route approval, dispatch and `/routes` use the same profile catalog.
An unavailable profile is skipped according to the kind mode.

The versioned configuration fingerprint measures the stable destination ID, provider, account
label, exact model alias and allowlisted effective launch settings. Unknown values stay distinct
from confirmed values. Profile names, prompts, tool payloads and credentials stay out of the
fingerprint. The attempt ID joins child events within a trace. The warehouse keeps logical runs
and individual attempts at separate grains.
