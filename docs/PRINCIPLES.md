# Design principles

Read this before you design a change. These principles guide design choices. They are not review
rules: reviewers grade findings only by [the review policy](REVIEW-POLICY.md), never by "violates a
principle". Each line gives the principle, then the reason for it.

1. **Build the seam, not the framework.** Don't assume this job is the only use case and take a
   shortcut that hard-codes it. Put the part a similar later request would change behind a clear,
   named boundary, so the next case plugs in without a rewrite. Don't build config, plugins or
   branches for use cases that don't exist yet. *Why:* shortcuts cost a rewrite later, and
   speculative frameworks cost review rounds now.
2. **Decouple.** Each module does one job. Add a new feature in its own module or next to the code
   it belongs with, instead of piling it into an existing large function or file. *Why:* tangled
   code means every later change has to touch and re-test everything.
3. **One central mechanism for cross-cutting problems.** Settings, keep-awake, notifications,
   signing and similar concerns get one shared mechanism that every caller reuses. Extend it instead
   of adding a per-case fix. *Why:* per-case fixes drift apart and each one needs its own review.
4. **Measure before you build for a case.** Check traces and job records for how often a case
   happens. For rare cases, offer a manual escape hatch or leave a follow-up instead of adding
   machinery. *Why:* rare-case machinery has caused most multi-round review spirals.
5. **Prefer simple and slightly imprecise.** For time zones, day boundaries and similar logic,
   widen the window instead of adding narrow edge-case handling. *Why:* small imprecision is
   cheap, and edge-case code is not.
6. **Verify external behaviour; don't assume it.** Treat how an outside system (mail, APIs,
   webhooks) behaves as an assumption until you check it read-only against the real system. Changes
   that filter or drop input need a test that genuine input still gets through. *Why:* a wrong
   assumption that tests faked the same way once broke a whole pipeline.
7. **Name low-level constraints.** If you would work around the same sandbox, permission or runtime
   limit a second time, stop and say what the root cause is and what the options are. *Why:*
   stacked workarounds hide a problem that one change at the right layer would remove.
8. **Stay neutral where it matters.** Keep the code agent-, chat-platform-, owner- and
   cloud-agnostic as AGENTS.md describes. Wait for a second real use case before generalising
   further. *Why:* the host should be able to run for other people and on other platforms.
9. **Observability is best-effort.** Every side-effecting path emits its trace and activity event,
   and records metadata only. Logs lost on a crash, kill or restart are a follow-up at most. *Why:*
   normal-path visibility matters, and crash-proof logging doesn't pay for itself.
10. **No compatibility with in-flight state across deploys.** Pending cards and buttons are cleared
   before a deploy, so new code doesn't need to handle old ones. *Why:* compatibility shims add code
   and tests for a state that doesn't occur.
11. **Consider runtime preferences for every feature.** Let owners adjust useful preferences
    without a deploy. Bound resource choices and require approval for sensitive changes. Keep
    core model design, immutable safety rules and protocol constraints fixed. *Why:* owners
    can tune daily use while the system keeps its guarantees.
