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

## Rollout and integration

This main-based change supplies the registry, signed management and adapters. Profile selection and
execution require the combined routing, capabilities and task settings code. Merge ordered fallback
(`5pa9p3`), capability reporting (`wm80zv`) and task execution settings and tracing (`l0nmgr`) first.
Complete and verify the dispatch wiring below before offering profile selection to the owner.

- **Routes.** Pass `named_profiles.registry(catalog)` to `job_routes.plan`, `from_rule` and route
  rendering. Use the same registry in the root tool when validating signed defaults and chain entries.
  Resolve profile IDs on the host, including when validating and applying a signed route update.
  Keep the owner-approved preview text frozen while a proposal waits. Match the primary
  by ID and use its suffix in the chain. Honor an off-list primary, then traverse the ranked list.
  Report missing or retired IDs explicitly. Check readiness and work eligibility for each destination.
  Stage 1's `local` ID remains valid. Where the catalog offers an explicit gateway alias,
  use that exact alias for a profile. CLI-managed aliases can remain unknown.
- **Chats and tasks.** Add profile IDs to `/agent` selection and the signed task request and
  Scheduler payload. Persist IDs in new or resumed conversations and task approvals. Keep explicit
  task account requirements and distinguish inherited chat accounts. A legacy DeepSeek `personal`
  binding maps to the gateway binding only for that same provider. Unqualified DeepSeek from Claude Work
  and a fallback to a gateway destination use the gateway binding.
  Read the capability card with `named_profiles.report`. Report retired IDs and their saved task
  or conversation references on read. Use the same profile catalog snapshot to resolve the target
  and obtain its defaults with `named_profiles.launch_args`.
- **Launches.** Reuse `task_execution.begin` for profile attempts, including fresh email,
  scheduled or follow-up turns and Telegram conversations. Pass the resolved destination, its exact
  alias and its own binding on every attempt. Reuse the original task overrides when falling back.
  Use the existing CLI invocation options and bridge deadline. Keep profile defaults out of the
  provider's shared configuration files. Keep DevJobs eligibility checks on the provider.
- **Analytics.** Pass the stable profile ID through the task settings snapshot and its existing
  versioned SHA-256 fingerprint. The hash measures the stable ID, provider, account, model alias and
  normalized effective launch settings. Names, requests, payloads and credentials stay outside it.
  Unknown settings stay null. Use the same attempt ID on the turn, tools and model calls.
  Compare versions in `dim_execution_configs` and actual attempts in `fct_execution_attempts`.
  Join the two on `execution_config_id`. Use `fct_traces` for logical outcomes and total spend.
  Historical rows without an attempt ID remain available in logical trace reporting.

Run an end-to-end check after wiring these paths. Approve and rename one of two profiles on the
same alias. Run both concurrently, change one profile's timeout, and run a task with an override
and a fallback. Include an off-list default and a retired profile still referenced by a task.
Check that rename keeps the configuration ID, the effective settings edit changes it, and the
fallback has its own attempt ID and configuration ID. Compare source model calls with actual-attempt
aggregates to verify tokens and cost are counted once. Test older built-in IDs, legacy DeepSeek
personal records, Claude Work to DeepSeek switches and fallbacks, and refusal of DeepSeek DevJobs.
