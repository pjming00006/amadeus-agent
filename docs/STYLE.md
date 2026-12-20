# Style guide: everything the owner sees

One guide for the "user interface" of remote-agent: Telegram messages and buttons, agent replies, emails,
CLI output, commit messages, PRs and docs. It describes the style the code uses today.

## How to change the style

- **Edit this file only.** When the owner says "adopt style X", change the rule here (one PR, no code).
- Code, prompts and docs may lag behind this file. They are brought in line when they're touched for
  another reason, or by a dedicated PR the owner asks for. Don't restyle unrelated messages in passing.
- Other files point here instead of repeating rules. The one exception is the short reply summary in
  `host/lib/prompts/agent-tasks.md` (it goes into every chat turn, so it can't just link): keep it in step.
- Known gaps between this guide and the code are listed in "Known inconsistencies" at the end.

Who follows it: anyone writing user-visible text (AGENTS.md), dev jobs (`host/lib/prompts/dev-job-rules.md`),
reviewers, who flag deviations (`host/lib/prompts/review-rules.md`), and chat / scheduled agents
(`host/lib/prompts/agent-tasks.md`).

## 1. Basics

- **Phone first.** The owner reads everything in Telegram or GitHub on a phone. Short lines, few words.
- **Plain words, no filler.** No greetings, "Great question", "I hope this helps", or restating the
  request. Lead with the result.
- **One thing per line.** A result in one line where it fits ("Sent report.pdf to your chat.").
- **No Markdown tables in Telegram** (they wrap into an unreadable block on a phone). Use bold label →
  value lines, or small cards (bold title + 2-3 `·` lines). Code blocks only for real code.
  - Example: `**Best value** → Alaska 25k, Mon Dec 1` instead of a two-column table.
- **Say what is NOT done.** Anything waiting for the owner's tap is "waiting", never "sent", "shared" or
  "created" (`NOT sent yet: draft …`).

## 2. Language

- **Agent replies follow the owner's language:** Chinese when the owner's message is mostly Chinese,
  else English. Code, commands, paths, IDs and quoted output stay as they are.
- **Code-generated UI strings are English** (titles, labels, buttons, toasts, CLI output, email
  subjects/bodies the system builds). `tests/test_system_messages.py` keeps CJK out of every
  Telegram-facing module.
- Skills may set their own default (e.g. `award-trip-search` replies in Chinese by default); the skill's
  SKILL.md says so.

## 3. Telegram system messages (notices)

Everything the system itself sends (command answers, notices, approvals, task / deploy / dev-job updates,
button results; not agent replies). Built with `notice()` in `host/lib/chat/notice_format.py` (platform-neutral;
`telegram_format.py` only draws it for Telegram), mirrored by
`terraform/modules/wake-bot/src/tgfmt.py` for the Lambda (keep the two in step).

```
<emoji> <Short title>          first line, bold (a "bold" message entity: nothing to escape)
Label: value                   one detail per line, same label names everywhere
Free text                      optional, one short sentence per line
```

Example:

```
⏰ Follow-up set
Task: t1a2b
Next run: Tue Dec 2 09:00 PST (in 21 h)
Reason: the hotel should have replied by then
```

- **Summary first.** Lead with the feature or status emoji, the proposed action or verified result,
  its actual target and what to do next. Use structured facts. Keep warnings, costs, permissions,
  external effects, before and after values and tap outcomes visible. Label unverified claims and
  treat names, subjects, titles and command output as literal data.
- **Secondary detail.** Put sanitized diagnostics, technical identifiers, logs and dry-run excerpts
  under one `── Details ──` heading. Skip it on short cards with nothing to expand. Keep the whole
  card readable as plain text. Only the Telegram adapter draws that section as an expandable
  blockquote. Count UTF-16 units for offsets and limits, mark omissions with `…` and leave the text
  fully visible if the range is ambiguous or the channel refuses the formatting.
- **Title:** emoji + 1-4 words, sentence case, no final period (`✅ Email sent`, `❌ Not run`,
  `⏳ Usage limit reached`). An object ID may follow the noun (`🛠 Job ab12cd started`).
- **Labels:** sentence case, then `: `. Reuse existing names: Agent, Account, Task, Job, Conversation,
  Next run, Last active, Reason, From, To, Cc, Subject, Draft, Request, File, With, Link, Branch, Repo,
  Review, Findings, Saved to, Resets. Empty values are left out (`notice()` drops them).
- **Errors:** title says what didn't happen (`❌ File not saved`), then `Reason: <why>`, then what to do
  in one line if there is something ("Send /help for the list.").
- **Lists** (`/tasks`, `/jobs`): one card per item, cards separated by a blank line. Line 1: status emoji,
  compact local time (`12/01 19:15`), ID, state with a compact duration (`45s`, `26m`, `1h12m`, `2d3h`),
  fields joined with ` · `; then details indented two spaces. Titles and summaries are shown in full (only
  over ~200 characters cut at a word boundary with `…`). A list too long for one message is split between
  cards, never truncated.
  - Example: `▶️ 14:44 → started 19:15 · ab12cd · running 26m · review 1/3`, then `  <full title>`.
  - Times: `HH:MM` today, `MM/DD HH:MM` on other days (per timestamp). Jobs show queued → started (running)
    or queued → ended (finished, with `ran 38m`); queued jobs show their queued time and `waiting 1h22m`.
- **Status marks inside a list:** `✓` / `✗` for yes/no (the `/agent` feature table), `← current` or `▶ `
  for the current choice.
- **Notices that must not notify** (the idle notice): appended to the agent's last reply as one edit (edits
  notify nobody), a single line starting with the feature emoji, fields joined with ` · `
  (`💤 Idle 35 min · context ~170k · last reply $0.62`). A silent card is only the fallback.

### Buttons

- Short **Title Case verbs, no emoji**: Confirm, Cancel, Send, Discard, Share, Approve,
  Stay in Previous, New Conversation, Retry, `Deploy <sha7>`, `Deploy <sha7> Now`.
  Shared names live in `BUTTON` (notice_format.py / tgfmt.py).
- After a tap the message gets `<emoji> <Result>` appended, title kept bold: `✅ Confirmed: /cancel t1a2b
  stops it`, `🗑 Cancelled`, `🗑 Discarded. Nothing was created.`
- Callback data never changes for a restyle (old messages must still work).

### Approval previews

Show the sender first for mail, then recipients, subject, warnings and the draft itself. Keep all
material being approved visible. Name the resource, effect, decision and expiry where applicable.

Preserve the exact authorized preview. Plain-only cards such as `/sendas` stay plain. On a root
approval with detail the only extra formatting allowed is one expandable quote over the exact
section root produced. Check its range and the digest of the full text including that boundary.
A fully visible fallback still has to pass the original plain-preview check. Never shorten an
approval to make it fit by dropping decision content.

```
From: 🤖 as the bot (bot@example.com)
📧 Approve this email? (draft d1e2f3)
To: hotel@example.com
Subject: Late check-in
── body ──
…
── end ──
Nothing is sent until you tap Send.
```

## 4. Icons (emoji vocabulary)

One meaning each. Use the title emoji of the feature for all its notices, and the result emoji (✅ ❌ ⚠️)
only when the message is about the outcome. Always use the emoji form with U+FE0F where one exists (`⚠️`,
`↩️`, `✉️`).

Outcomes:
- ✅ done, approved, confirmed, created
- ❌ failed or not done (an error, a refusal, "Not run")
- ⚠️ warning: worked or will work, but needs the owner's attention
- ❓ unknown command, not found, no verdict
- ⏳ in progress or waiting (host starting, deploy running, usage limit until reset, a queued dev job, a task
  waiting for Confirm)
- ▶️ running now (a dev job in `/jobs`)
- 🗑 discarded or cancelled before it ran (drafts, requests, tasks)
- 🚫 stopped or cancelled by the owner (dev jobs)
- ⛔ not authorized

Features:
- ⏰ scheduled tasks, follow-ups and to-dos (confirmations, lists, task-run results: `⏰ t1a2b · Daily summary`,
  `⏰ To-do` cards)
- 🛠 dev jobs (🔁 changes requested by the reviewer)
- 🚀 deploys
- 🟢 host running / up, ⚪ host in another state, 💤 host stopping / stopped
- 🖥 `/host` report, 📊 `/usage`, 💵 `/bill`
- 🤖 agents (`/agent`) and the bot as email sender (`🤖 BOT <address>`); 👤 the owner as sender (`👤 ME`)
- 🔀 switched agent (`/new` with another agent, usage-limit fallback)
- 🧭 job routing (`/routes`, `ra-routes` proposals and results)
- ⚙️ user settings (time zone and owner-approved changes)
- ⏱ idle-stop settings (`/idle`, `ra-idle` results)
- 🆕 new conversation, 💬 current conversation, 💤 idle conversation
- 📌 the pinned overview (`/overview`)
- ↩️ switched conversation by the owner's reply / back on the owner's tap; ↪️ the system kept or moved the
  turn elsewhere ("Not switched", sent back after a failure, an approval sent to the private chat instead of a
  group, a task result sent there because its chat is gone)
- 📎 file from the owner saved
- 📧 email approval preview, ✉️ email sender setting (`/sendas`)
- 📨 mail routing, correspondent cards and mail-started turns (`📨 Email from you` for the owner's own
  email, `📨 Correspondent email` for one processed by the owner)
- 📥 a message archived by the mail timer
- 📡 Subscriptions and the PR Subscription Feed (the FYI card with Revoke, an event turn's reply: `📡 #7 · new commits`)
- 🔔 a turn started by the owner's decision on a request the agent asked to hear about (`--notify-agent`)
- 📁 Google Drive share request
- 📅 Google Calendar change request (`ra-calendar`: add, move or delete an event)
- 🧠 the self-hosted local model on the GPU box (`🧠 Local model warming up` before a turn)
- 🏠 the browser's home line (`/homeline`, its status, "Open … via the home line?" approvals)
- 📦 new GitHub repo request; 🧾 ra-app request (approve a verb)
- 💡 the "why" line of a ranked card; 🥇 🥈 🥉 ranks (award-trip-search)

Adding a new emoji: add it here first, with one meaning, and check it isn't taken.

## 5. Times, IDs, links, labels

- **Time zone:** the owner's local zone (host setting `timezone`). Never show UTC to
  the owner; logs, traces and machine state stay UTC (ISO 8601 with `Z`).
- **Formats** (24-hour clock):
  - a moment with context: `Tue Dec 2 09:00 PST`, plus relative time when it's in the future:
    `(in 21 h)`
  - compact, in lists: `12/02 09:00` (`MM/DD HH:MM`) or `12/02` for a date
  - full date (emails, reports): `Tue 2026-12-02 09:00 PST`
  - input the owner or agent types: `YYYY-MM-DD HH:MM` (local, no `Z`, no offset)
- **IDs:** shown as is, in a `Label: id` line or after the noun (`Job ab12cd`, `request r9x8`). Git SHAs:
  7 characters (`Deploy abc1234`).
- **Links:** a bare URL on its own `Link: <url>` line; link previews off. In agent replies a Markdown
  link is fine.
- **Agent/account labels:** `claude (main)`, `codex (alt)` (`accounts.label()`). Interactive replies show
  the answering profile and the setting sent to the CLI, such as `[main · high]` or `[alt · default]`
  (`reply_prefix.py`). Every interactive reply shows the label, including the default profile's.
- **Quoted titles:** conversation titles in straight double quotes: `Conversation: "Hotel in Kyoto"`.

## 6. Agent replies (chat and scheduled runs)

- Use the name the owner recorded in agent memory, keeping the reply style below.
- Language and basics as in sections 1-2. Markdown is rendered to Telegram HTML (bold, italic, code,
  links, quotes, bullets); keep it light.
- Confirm actions in **one line**: what was done, with names and IDs ("Task t1a2b waits for your Confirm;
  next run Tue Dec 2 09:00").
- Waiting approvals: say it waits for the owner's tap in Telegram, with the key facts (recipient,
  subject, file, role), never that it's done. Email drafts always say From (BOT or ME).
- Comparisons: bold label → value lines or cards, never a table (section 1).
- Scheduled runs with nothing to report reply exactly `NO_UPDATE` (sends nothing).
- Earlier messages of a chat turn (progress notes before or between tool calls) show collapsed above the
  final answer under a bold `Earlier messages` line, the cut marked `… older part cut`. Write the final
  answer so it stands alone: the owner may never open the block.
- Length: Telegram splits long replies at about 4000 characters; aim for one screen. Longer material
  goes in a file (`tg-send`) or an email.

## 7. Email

- **System-generated email** (the host writes it, not an agent): subject `[remote-agent] <emoji> <Title>`
  (the tag is the host's `name`, `remote-agent` by default), at most 150 characters, one line.
  Body: plain text, one `Label: value` line per fact, metadata only (no prompts or replies).
  - Example (scheduled-task failure email):
    ```
    Subject: [remote-agent] ❌ Task t1a2b failed: Daily summary
    Task: t1a2b
    Summary: Daily summary
    Kind: task
    Scheduled for: Tue 2026-12-02 09:00 PST
    Agent: claude
    Account: main
    Reason: usage limit reached
    Next run: Wed 2026-12-03 09:00 PST
    Trace ID: …
    Host: remote-agent (ip-10-0-0-1)
    ```
  - Weekly report subject: `[remote-agent] Scheduled tasks weekly: all OK` or `… ⚠️ 2 issues`.
- **Agent-written email** (`sudo ra-email`): plain text, a clear subject without the tag, written in the
  owner's name to third parties (as their assistant would) unless told otherwise. Body under about 3,500
  characters when it needs the owner's approval (the preview must fit one Telegram message); no
  invisible characters.

## 8. CLI output (host tools)

- **Machine-facing tools print JSON** (`agent-tasks`: `{"ok": …, "error": …}` with `indent=1`).
- **Agent/owner-facing tools print one human line** on success (`tg-send`, `ra-*`), starting with the
  outcome when it matters: `NOT sent yet: draft <id> …`, `NOT shared yet: request <id> …`.
- **Errors go to stderr**, prefixed with the tool name and kind: `ra-drive: refused: <why>`.
- **Exit codes:** `0` done (or request queued), `1` failure (setup, network, API), `3` refused by policy
  (nothing done). argparse usage errors stay `2`.
- Times in CLI output for the owner follow section 5; timestamps in state files and logs are UTC ISO.

## 9. Commits, PRs, docs

- **Commit subject:** imperative or descriptive, one line, often `area: what changed`
  (`ra-app: venv builds never overlap runs`, `Telegram: reply-to-switch conversations`). Review fix
  rounds: `<area> review: <fixes>`. Body: short bullets when useful. End with the attribution lines the
  session asks for.
- **PR title:** short, same style as the commit subject (dev jobs: `agent-dev --title`).
- **PR body:** exactly four sections, in order: `## Why` (1-3 sentences), `## What` (short bullets:
  files/areas, behaviour, choices, anything open), `## Validation` (what ran and the result, and what was
  NOT tested), `## Deployment` (per AGENTS.md "Dev jobs on this repo"). Template:
  `.github/pull_request_template.md`.
- **Docs:** short sentences, plain words, `code` for commands, paths and names. Colons over dashes for
  "X: what it is". Lists over long paragraphs. No tables where a phone reader would need them (GitHub
  renders them, but keep them narrow).

## Known inconsistencies (not fixed yet)

Found while writing this guide. Fix them when the code is touched next, or in a dedicated PR.

- **UTC shown to the owner:** approval previews show `Expires: … UTC` (`ra-email`, `ra-drive`, `ra-repo`;
  ra-app's cards use local time since their rework; wake-bot `repo_create.render()`); provider usage-limit reset times can arrive as
  `9pm (UTC)`.
- **Menu arrows on buttons:** `Switch model ▸` and `◂ Back` (`BUTTON["switch_model"]`, `BUTTON["back"]`, the
  Switch model menu on every agent answer) break "no symbols on buttons" and use lowercase "model": the owner's
  spec for that menu. `tests/test_notice_format.py` lists them as its only exceptions.
- **Buttons with emoji:** `repo_create.LABELS` (`✅ Create private repo`, `🗑 Discard`) and the ra-app
  approval buttons in `email_approval.KINDS["app"]` (`✅ Approve`, `🗑 Discard`) break "no emoji on
  buttons". Check how taps are verified before renaming (`/sendas` still accepts its old emoji labels).
- **⚠ without U+FE0F** in approval previews (`ra-email`, `ra-drive`); everywhere else it is `⚠️`.
  Byte-compared previews: changing it needs care with drafts already waiting.
- **Double meanings:** 🚀 for deploys and for `🚀 Starting host` (wake bot); 💤 for host stopping and
  for an idle conversation; 🚫 (jobs) vs 🗑 (tasks, drafts) for "cancelled"; 📧 vs ✉️ for email; 📦 for
  both repo requests and ra-app new-code approvals.
- **SHA length:** deploys show 7 characters, ra-app 12.
- **Time formats differ** between features (`%m/%d %H:%M` in conversations, `%a %b %d %H:%M %Z` in tasks,
  `%Y-%m-%d %H:%M` in ra-mail / ra-sleep `%H:%M %Z`); section 5 lists which to use where.
- **Sentence-style results** in `ra-app` messages such as `✅ app now runs <sha> (was …)`.
