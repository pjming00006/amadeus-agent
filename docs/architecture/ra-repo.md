Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### New GitHub repos (ra-repo)

The agent can ask for a **new private** repo in the owner's GitHub account; the wake-bot Lambda creates it after
the owner's tap. Unlike email and Drive, the powerful credential is not on the host at all: the host only asks and
later clones.

```mermaid
flowchart LR
  agent["agent (user agent)"] -->|"sudo ra-repo request NAME"| rr["/usr/local/bin/ra-repo<br/>(root)"]
  rr -->|"agentctl repo-key owner/NAME"| key["~/.ssh/deploy_owner__NAME<br/>(new ed25519 key)"]
  rr -->|"{repo_proposal: name, description, pubkey}"| lam["wake-bot Lambda"]
  lam -->|"store: /name-wake/repo-proposals/ID<br/>(only the Lambda writes)"| ssm[("SSM")]
  lam -->|"Create / Discard<br/>repo:c|d:ID:hash"| tg["Telegram (you)"]
  tg -->|tap| lam
  lam -->|"admin token (Lambda-only SecureString):<br/>GET /user · GET /repos/o/n = 404 ·<br/>POST /user/repos private · POST keys"| gh["GitHub"]
  lam -->|"{repo_created: id, owner, name}"| q["SQS → chat bridge"]
  q -->|"sudo -n ra-repo --created"| rr
  rr -->|"agentctl clone owner/NAME"| ws["~/workspace/NAME"]
```

- **Request (host).** `ra-repo request NAME [--description TEXT]` (root, `python3 -I`, stdlib + system boto3)
  checks NAME (`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`, not `*.git`) and the description (≤ 200 characters, one
  line, no control or invisible characters), refuses if `~/workspace/NAME` exists, reads `github_owner` and the
  function name from the bot's `/<name>/chat` parameter, makes (or reuses) the per-repo key with
  `agentctl repo-key`, and invokes the Lambda with `{"repo_proposal": {name, description, pubkey}}`. It keeps
  its own list in `/srv/agent/secrets/repo-pending/<id>.json` (root 0700) for `--list-pending`, `--discard ID`
  (also tells the Lambda: `{"repo_discard": {id}}`) and to recognise the result later.
- **Proposal (Lambda, `src/repo_create.py`).** Re-validates everything (same name rule; the public key must be
  exactly one ed25519 key, comment dropped), needs the admin token to exist, allows at most 5 waiting requests and
  one per name, and stores `{id, owner, name, description, pubkey, exp = now + 24 h, chat_id, message_id}` as a
  plain String parameter under `/<name>-wake/repo-proposals/<id>` (free standard parameters; expired ones are
  deleted at the next proposal). Only the Lambda role may write there (its policy + the permissions boundary);
  the host role has no parameter writes and an explicit Deny on that path. The owner sees the repo, "Visibility:
  private", the description, the key's SHA256 fingerprint and the expiry, with **✅ Create private repo** /
  **🗑 Discard** buttons carrying `repo:<c|d>:<id>:<hash>` (hash: 128 bits of the SHA-256 of the canonical
  proposal).
- **Tap.** Checked like an email tap: the webhook secret re-read from SSM, the owner's user ID. Then the stored
  proposal must exist, its hash must equal the button's, the tapped message's text must be the Lambda's own
  rendering of that proposal (normalized like email previews; only Telegram's automatic entities, nothing
  hidden), and the tapped button's label must be the action's own label. Only then is the parameter deleted
  (DeleteParameter succeeds once: single use, even for two quick taps) and the expiry checked. Discard stops
  there.
- **Create (the only GitHub calls, allowlisted in `check_request()`, redirects not followed).** With the admin
  token (`/<name>-wake/secrets/github-repo-admin-token`, read per tap): `GET /user` must be `github_owner`;
  `GET /repos/<owner>/<name>` must be **404** (any other answer, including a 301 for a renamed repo's old name,
  refuses); `POST /user/repos` with `private: true` (a constant; `auto_init: true`, the description); the
  response must be that full name, private and owned by the owner, or no key is added; `POST
  /repos/<owner>/<name>/keys` with the proposal's key (`read_only: false`, "remote-agent (aws)"). Then the
  message gets the outcome (buttons removed) and `{"repo_created": {id, owner, name}}` is queued for the host,
  waking it.
- **Clone.** The bridge (`email_relay.py`) runs `sudo -n ra-repo --created`; it clones only a repo that is one of
  its own waiting requests (same id, owner and name), with `agentctl clone`, and the bridge sends the outcome.
- **History.** ra-repo keeps no audit log of its own: it records the request, `--discard`, expiry and clone in the
  [activity log](activity-log.md#activity-log), and the Lambda records every tap (create done / failed, discarded, expired,
  refused). `sudo ra-repo --history [N]` / `--status ID` fold both halves (the last 60 days; the bucket is read
  with the instance role).

**Threat model.** Assume the agent is prompt-injected. It can run `ra-repo` (so request any name, any number of
times within the caps), invoke the Lambda directly with any payload, and use the bot token, so it can post any
text with any buttons and any callback data in the owner's chat (`sendMessage`, `copyMessage`, editing its own
messages). Why that still creates nothing without a genuine owner tap on a Lambda-rendered proposal:
- Taps reach only the Lambda (Telegram's webhook, checked with the webhook secret the host can't read), and the
  Lambda acts only on taps by the owner's user ID. The agent can't produce a tap; it can only try to get the
  owner to tap something.
- What gets created comes from the proposal stored in SSM, which only the Lambda writes and only after its own
  checks, never from the message or the callback data. A button whose `repo:c:<id>:<hash>` names a stored
  proposal works only under a message whose text is exactly that proposal's rendering (repo, "private",
  description, key fingerprint, expiry) and on a button labelled "✅ Create private repo". So a decoy message
  ("tap here for the summary") carrying a copied Create button does nothing, and neither does a genuine text
  with a mislabelled button: whatever the owner tapped, they were looking at exactly the repo that gets made.
  Hidden formatting (spoilers, text links, custom entities) is refused. Each proposal is used once and expires
  after 24 h; a bogus tap doesn't use it up.
- The host never holds the admin token: it lives only under the Lambda's secrets prefix, explicitly denied to
  the host role (`DenyLambdaOnlySecrets`, as for the webhook secret and approval key), and the Lambda code is the
  only thing that uses it, for four fixed calls. No code path on the Lambda deletes, renames, transfers or
  reconfigures a repo, changes visibility or adds collaborators. (A Telegram `/deploy` could change the Lambda's
  code, but deploys need the owner and the repo's reviewed history.)
- **Existing repos are safe.** The agent could propose the name of an existing repo (or a renamed repo's old
  name) hoping to get a write deploy key on it. The Lambda refuses unless `GET /repos/<owner>/<name>` is a 404;
  if the token somehow can't see an existing repo, `POST /user/repos` fails with 422 and no key is added; and the
  key is only ever added to the repo the same call just created, after checking the response's name, owner and
  `private`. Other accounts and organisations are out of reach (`POST /user/repos`, `github_owner` must be the
  token's user).
- Worst case from the host: proposal spam (5 waiting, each one a message you can Discard) and, after a real
  Create tap, a private repo with a write deploy key for this host, which is what you asked for. A leaked admin
  token would be serious (it can delete repos), hence: Lambda-only, fine-grained, an expiration date, and it can
  be revoked on GitHub at once.
