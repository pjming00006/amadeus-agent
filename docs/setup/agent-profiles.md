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
```

The create command accepts a built-in ID. For a gateway provider, choose an ID with an exact alias.
Pick a different profile name freely. A name such as
DeepSeek Pro Max has no effect on model or reasoning effort. Use `{}` with the settings command
to clear the saved defaults. The platform applies its limits on each attempt.

Retiring a profile preserves its ID for saved references and history. The CLI shows the profile and
any route or chain entry that still refers to it. `/routes` shows active names and IDs, plus retired IDs
that routes still use.

## Select a profile

After all stages ship, use `/agent` to find the profile's ID. Use `/new PROFILE_ID` to start a
conversation with it. Parked conversations keep their selection across a rename. A retired profile
stays visible by ID and refuses new attempts.

- **Scheduled task:** pass `--profile PROFILE_ID` to `agent-tasks create`. The Confirm card shows the
  stable ID. An explicit `--account` still requires that login. A gateway profile has its own single
  binding and has no selectable account.
- **Routing default:** `/routes set task PROFILE_ID`. This also works for `email` and `followup`.
- **Global chain:** add the ID where you want it to rank. A default on the list starts at its own
  position and can continue down the list. An off-list default goes first. Two profiles using the
  same alias keep their separate positions.
- **Dev jobs:** use a supported built-in destination. Profile settings apply to provider chat attempts.

Retirement checks route and chain references under the routing lock. It also reads the saved task
and conversation IDs again when the owner approves. A changed reference list needs a new preview.
A task or conversation saved concurrently can retain the retired ID and reports it as unavailable
when selected or run.

## Merge order and checks

Merge ordered fallback (`5pa9p3`), capabilities (`wm80zv`) and task execution settings and
tracing (`l0nmgr`) before syncing this branch. The predecessors touch the same dispatch and
approval functions. Preserve the following integration when resolving overlaps.

- **Signed routing:** keep the ordered branch's token and route formats, including pending v1
  route previews and chain commands. Use `routing_registry()` in the ordered branch's
  `check_change` and `new_rule` for ID lookup. Keep the profile request metadata, preview and
  replay checks in `ra-routes`. Use the registry for host status and show retired IDs in
  `named_profiles.route_status`.
- **Dispatch:** call `named_profiles.plan` for scheduled work and fresh mail. Keep ordered
  `dispatch` and pass `named_profiles.route_launch(selection)` to `run_agent` for each selected
  candidate, including the strict path without a chain. For built-in ordered tasks, pass the
  authorized destination so the settings stage uses its stable ID. Use each destination's own
  binding. Keep the prepared task preferences on the trace copied to each retry.
- **Attempts:** keep the settings stage's producer for tasks and invoke it for any named
  destination, including restored conversations, mail, decision turns and summaries. Use
  `task_kind == "task" or destination is not None` for target and settings resolution. Preserve
  the ordered retry flag and the settings stage's attempt ID, provider flags and deadline.
- **Capabilities:** use `named_profiles.report` for a selected profile in the capability card.
  Render its name separately from provider and account. Legacy DeepSeek `personal` records
  continue to resolve to the accountless gateway binding.

Run `make validate` on the integrated tree. The profile contract tests cover concurrent scheduled
launches with the same alias and gateway binding, ordered fallback with a task override, and dbt
attribution. Check `/agent`, `/routes` and a task Confirm card in Telegram after rollout.

The versioned configuration fingerprint measures the stable destination ID, provider, account
label, exact model alias and allowlisted effective launch settings. Unknown values stay distinct
from confirmed values. Profile names, prompts, tool payloads and credentials stay out of the
fingerprint. The attempt ID joins child events within a trace. The warehouse keeps logical runs
and individual attempts at separate grains.
