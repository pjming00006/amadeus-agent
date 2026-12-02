## Why
<!-- The problem / motivation, 1-3 sentences. -->

## What
<!-- The change as short bullets: files/areas and behavior. -->
-

## Validation
<!-- What you ran and the result (make validate, tests, manual checks), and what was NOT tested
     (e.g. "not run against real AWS/GitHub"). -->
-

## Deployment
<!-- How to ship it:
     - "No deploy needed" (docs, tests, .github/, laptop-side scripts/ only), or
     - "`/deploy <merge sha>` after merge" (or make deploy), and what restarts: the chat bridge restarts on
       every host deploy; the jobs worker after the running job; the agent service (Remote Control) only
       when config/hostname, remote-agent.service or the active provider.sh changed, deferred until idle unless
       "`/deploy <merge sha> now`" (make deploy NOW=1).
     - Laptop-only steps: make apply ENV=deployer (deployer stack / boundary for new prod IAM permissions),
       make apply ENV=account, make telegram-setup, new SSM secrets, ...
     - New always-billing resources or cost changes.
     - Last line: "Restart: ..." in plain words: what restarts and whether plain /deploy is enough or
       "/deploy <sha> now" is worth it (README "Deploy or deploy now"). -->
