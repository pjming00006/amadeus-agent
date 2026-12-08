Your review turn ended without the verdict block, so the runner can't read your verdict. Reply now with
only one fenced ```json block, in the format the rules give:
  {"verdict": "approve" | "changes", "summary": "one paragraph",
    "findings": [{"file": "path", "line": 0, "severity": "blocker" | "major" | "minor" | "followup", "issue": "...", "fix": "..."}]}

Base it on the review you just did. Don't run any commands and don't start the review again. If a check you
started didn't finish, say so in the summary and decide without it.
Say "approve" when only minor findings or follow-ups remain, or when there are no findings.
