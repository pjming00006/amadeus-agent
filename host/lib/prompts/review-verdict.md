Your review turn ended without a readable verdict block. Reply now with
only one fenced ```json block, in the format the rules give:
  {"verdict": "approve" | "changes", "summary": "one paragraph", "receipts": ["code", "..."],
    "findings": [{"file": "path", "line": 0, "issue": "...", "fix": "...",
      "effect": "...", "trigger": "...", "trigger_reason": "...", "rule": "...", "policy_case": "...",
      "accepted_by_brief": "...",
      "severity": "blocker" | "major" | "minor" | "followup"}]}

For a full review, include the receipts for the pieces you read in full in this round. Omit
`receipts` for a merge-only review.
Base it on the review you just did. Don't run any commands and don't start the review again. If a check you
started didn't finish, say so in the summary and decide without it.
With a supplied policy, give the policy facts using the allowed values in the review rules. Include a
one-line trigger reason for either rare trigger. Brief acceptance, policy case and proposed severity
are optional. Without a supplied policy, include severity and omit the policy fields. Say "approve"
when no blocker or major findings remain. A "changes" verdict must include at least one finding.
