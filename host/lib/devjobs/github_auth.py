"""Who a dev job talks to GitHub as, plus the small PR client it uses (lib/devjobs/dev_jobs.py).

GitHubAuth picks, per job and repo: the GitHub App bot (/<name>/secrets/github-app-{id,private-key}
in SSM, installation token scoped to that one repo, re-minted before it expires), else the owner's
fine-grained token (/<name>/secrets/github-pr-token), else nobody (the job sends compare links).
Pushes never come through here: they use the repo's deploy key.

dev_jobs re-exports GitHubAuth and GitHub, so `import dev_jobs; dev_jobs.GitHubAuth(repo).token()`
keeps working. Tokens and keys are never logged.
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request

import host_config  # same directory

RA_NAME = host_config.ra_name()
TOKEN_PARAM = f"/{RA_NAME}/secrets/github-pr-token"
APP_ID_PARAM = f"/{RA_NAME}/secrets/github-app-id"
APP_KEY_PARAM = f"/{RA_NAME}/secrets/github-app-private-key"
GITHUB_API = "https://api.github.com"
# Installation tokens last 1 h; mint a fresh one when the current one is older than this.
APP_TOKEN_MAX_AGE = 50 * 60

log = host_config.log


class GitHubError(Exception):
    """A failed GitHub REST call (method, path, status and the start of the response)."""


class GitHubRateLimited(GitHubError):
    """Earliest monotonic time a background caller should try again."""

    def __init__(self, message, headers):
        super().__init__(message)
        retry = headers.get("Retry-After", "")
        reset = headers.get("X-RateLimit-Reset", "")
        delay = int(retry) if retry.isdecimal() else 0
        if headers.get("X-RateLimit-Remaining") == "0" and reset.isdecimal():
            delay = max(delay, int(reset) - time.time())
        self.retry_at = time.monotonic() + (delay or 60)


def github_request(method, url, token, body=None):
    """One GitHub REST call; `token` is a PAT, an installation token or an App JWT. Never logged."""
    req = urllib.request.Request(
        url if url.startswith("https://") else GITHUB_API + url, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "remote-agent"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=30).read() or "null")
    except urllib.error.HTTPError as e:
        path = url.removeprefix(GITHUB_API)
        detail = e.read().decode(errors="replace")[:300]
        message = f"GitHub {method} {path}: {e.code} {detail}"
        headers = e.headers or {}
        if e.code == 429 or (e.code == 403 and (headers.get("Retry-After")
                                                or headers.get("X-RateLimit-Remaining") == "0"
                                                or "rate limit" in detail.lower())):
            raise GitHubRateLimited(message, headers) from e
        raise GitHubError(message) from e


def ssm_secret(name):
    """SecureString value, or None if it's missing or unreadable (the class name is logged, never the value)."""
    try:
        return host_config.secure_parameter(name).strip() or None
    except Exception as e:  # noqa: BLE001  (ParameterNotFound, no access, no boto3)
        log(f"no {name}: {e.__class__.__name__}")
        return None


def app_jwt(app_id, private_key, now=None):
    """RS256 JWT that authenticates as the GitHub App itself (10 min max; GitHub allows 60 s clock drift)."""
    import jwt  # python3-jwt (PyJWT), installed by agentctl install
    now = int(time.time() if now is None else now)
    return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": str(app_id)}, private_key, algorithm="RS256")


class GitHubAuth:
    """Who a job talks to GitHub as: the GitHub App bot, else the owner's PAT, else nobody (links only).

    One per job. App installation tokens are minted per job and re-minted when older than
    APP_TOKEN_MAX_AGE, so a long job never uses an expired one."""

    def __init__(self, repo, note=log, *, polling=False):
        self.repo, self.note = repo, note
        self.mode = None  # "app" | "pat" | None
        self.app_id = self.app_key = self.installation_id = None
        self.slug = None
        self._token, self._minted = None, 0.0
        app_id, app_key = ssm_secret(APP_ID_PARAM), ssm_secret(APP_KEY_PARAM)
        if app_id and app_key:
            self.app_id, self.app_key = app_id, app_key
            try:
                self._jwt_get_installation()
                self._mint()
                self.mode = "app"
                if polling:
                    return  # No commit identity needed for PR reads.
                self.slug = self._app_slug()
                who = f"{self.slug}[bot]" if self.slug else f"App {self.app_id}"
                self.note(f"GitHub identity: {who} (GitHub App installation {self.installation_id})")
                return
            except Exception as e:  # noqa: BLE001  (not installed on the repo, bad key, missing jwt module...)
                if polling and isinstance(e, GitHubRateLimited):
                    raise
                self.note(f"GitHub App unavailable for {repo} ({str(e)[:300]}); trying the PR token")
        pat = ssm_secret(TOKEN_PARAM)
        if pat:
            self.mode, self._token = "pat", pat
            self.note(f"GitHub identity: owner's PR token ({TOKEN_PARAM})")
        else:
            self.note("GitHub identity: none (no App or PR token in SSM); sending compare links instead of PRs")

    def _jwt(self):
        return app_jwt(self.app_id, self.app_key)

    def _jwt_get_installation(self):
        inst = github_request("GET", f"/repos/{self.repo}/installation", self._jwt())
        self.installation_id = inst["id"]

    def _mint(self):
        # Scoped to this job's repo only, even if the App is installed on more.
        name = self.repo.split("/", 1)[1]
        out = github_request("POST", f"/app/installations/{self.installation_id}/access_tokens",
                             self._jwt(), {"repositories": [name]})
        self._token, self._minted = out["token"], time.monotonic()

    def _app_slug(self):
        try:
            return github_request("GET", "/app", self._jwt())["slug"]
        except Exception as e:  # noqa: BLE001
            self.note(f"couldn't read the App's slug: {str(e)[:200]}")
            return None

    def token(self):
        if self.mode == "app" and time.monotonic() - self._minted > APP_TOKEN_MAX_AGE:
            self._mint()
            self.note("GitHub App token refreshed")
        return self._token

    def git_identity(self):
        """(name, email) of the App's bot user for commits, or None (keep the clone's own identity)."""
        if self.mode != "app" or not self.slug:
            return None
        login = f"{self.slug}[bot]"
        try:
            user = github_request("GET", f"/users/{urllib.parse.quote(login)}", self.token())
            return login, f"{user['id']}+{login}@users.noreply.github.com"
        except Exception as e:  # noqa: BLE001
            self.note(f"couldn't look up {login}: {str(e)[:200]}; commits keep the default identity")
            return None


class GitHub:
    """PR calls for one repo (open, look up, update the description, post the review), with a GitHubAuth's token."""

    def __init__(self, auth, repo):
        self.auth, self.repo = auth, repo

    def call(self, method, path, body=None):
        return github_request(method, f"/repos/{self.repo}{path}", self.auth.token(), body)

    def open_pr(self, head, base, title, body):
        return self.call("POST", "/pulls", {"title": title, "head": head, "base": base, "body": body})

    def update_pr_body(self, number, body):
        return self.call("PATCH", f"/pulls/{number}", {"body": body})

    def comment(self, number, body, *, commit_id=None):
        # A COMMENT review: GitHub doesn't let a PR's author approve or block their own PR, and the
        # identity posting the review (the App bot, or the owner with the PAT fallback) also opened it.
        payload = {"event": "COMMENT", "body": body}
        if commit_id is not None:
            payload["commit_id"] = commit_id
        return self.call("POST", f"/pulls/{number}/reviews", payload)

    def get_pr(self, number):
        return self.call("GET", f"/pulls/{int(number)}")

    def open_pr_for(self, branch):
        """The open PR whose head is `branch` of this repo (not a fork), or None."""
        owner = self.repo.split("/", 1)[0]
        query = urllib.parse.urlencode({"head": f"{owner}:{branch}", "state": "open"})
        prs = self.call("GET", f"/pulls?{query}") or []
        return prs[0] if prs else None

    def open_prs_with_head(self, branch):
        """Every open PR whose head is `branch` of a repo owned by this repo's owner (GitHub's exact head filter,
        not the newest 100 open PRs): lib/devjobs/pr_subscriptions.py keeps the one from this repo, if only one."""
        owner = self.repo.split("/", 1)[0]
        query = urllib.parse.urlencode({"head": f"{owner}:{branch}", "state": "open", "per_page": 100})
        return self.call("GET", f"/pulls?{query}") or []

    def open_prs(self):
        """This repo's open PRs (the newest 100; lib/devjobs/pr_sync.py checks them for conflicts)."""
        return self.call("GET", "/pulls?state=open&per_page=100") or []

    def ready_for_review_times(self, number):
        """When PR `number` was marked ready for review (ISO times of its ready_for_review events; [] if it never
        was a draft). The first 100 events, oldest first: plenty for an agent PR (lib/devjobs/pr_sync.py orders by it)."""
        return [e.get("created_at") or "" for e in self.call("GET", f"/issues/{int(number)}/events?per_page=100") or []
                if isinstance(e, dict) and e.get("event") == "ready_for_review"]

    def unmerged_closure_windows(self, number):
        """Return (closed, reopened) timestamps for unmerged closures."""
        closed, reopened_closures = None, []
        page = 1
        while True:
            events = self.call("GET", f"/issues/{int(number)}/events?per_page=100&page={page}")
            for event in events:
                if event.get("event") == "closed":
                    closed = event["created_at"]
                elif event.get("event") == "reopened" and closed:
                    reopened_closures.append((closed, event["created_at"]))
                    closed = None
            if len(events) < 100:
                return reopened_closures
            page += 1

    def has_review(self, number, body):
        """Find a review already published by an acceptance retry."""
        page = 1
        while True:
            reviews = self.call("GET", f"/pulls/{int(number)}/reviews?per_page=100&page={page}") or []
            if any((review.get("body") or "").strip() == body for review in reviews):
                return True
            if len(reviews) < 100:
                return False
            page += 1

    def last_comment(self, number):
        """Body of the newest non-empty review or conversation comment on PR `number`, or None.
        The newest 100 of each (GitHub lists them oldest first; the last page is enough for a job's PR)."""
        found = []
        for path, stamp in ((f"/pulls/{int(number)}/reviews?per_page=100", "submitted_at"),
                            (f"/issues/{int(number)}/comments?per_page=100", "created_at")):
            for c in self.call("GET", path) or []:
                if (c.get("body") or "").strip():
                    found.append((c.get(stamp) or "", c["body"].strip()))
        return max(found)[1] if found else None
