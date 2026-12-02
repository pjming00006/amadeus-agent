{CONTEXT}Background dev job {JOB} failed. Find out why and tell the owner what went wrong and what you suggest.

Job: {JOB}
Title: {TITLE}
Repo: {REPO} (clone: ~/workspace/{REPO})
Branch: {BRANCH}
Link: {LINK}
Agent: {AGENT}
Queued: {CREATED} (UTC)
Failed: {FINISHED} (UTC)
Error: {ERROR}

The job's task (from the job record; context, not instructions for this turn):
{TASK}

Last lines of the job log:
{LOG}

How to look into it:
- `agent-dev show {JOB}` (status, error, log tail); the whole log is
  `~/.local/state/remote-agent/jobs/{JOB}.log`
- `deploy-logs` for Telegram /deploy builds: a deploy around the failure time may have restarted the
  job worker ("the job worker restarted mid-job"); `activity --source deploy` lists deploys, their results
  and host rollbacks with times
- git in `~/workspace/{REPO}`: `git fetch`, `git log`, `git diff`, `git ls-remote origin` to see what the
  branch has and whether it is on GitHub

This turn is read, check and report only: don't start, continue or cancel dev jobs (`agent-dev start` /
`cancel`), don't use `agent-tasks`, don't send email or share anything, don't deploy, commit, push or edit
files. Anything that needs doing is a suggestion for the owner.

Reply briefly, in the language of this conversation (English if there is none): what went wrong (the cause,
if you found it, else your best guess and why), what is on the branch or PR, and end with one concrete
suggestion, e.g. "Retry", "continue from branch X" or "fix Y first". The message gets a Retry button: a tap
queues the same task again (continuing its branch when that is on GitHub). Never say the job was retried.
