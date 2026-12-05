GitHub REST answers for `tests/test_ra_github.py`'s issue verbs, in the shape `api.github.com` returns them
(API version 2022-11-28), trimmed to the fields ra-github reads plus a few it ignores. Not live recordings: the
logins, titles and texts are made up, and `HOSTILE` in a string is replaced by the test's hostile text
(a fake end marker, hidden characters, an instruction) before use.

- `issues.json`: `GET /repos/owner/repo/issues?state=…&sort=updated&direction=desc` (one PR in it, as GitHub does)
- `issue-12.json`: `GET /repos/owner/repo/issues/12`
- `issue-12-comments.json`: `GET /repos/owner/repo/issues/12/comments`
- `issue-12-timeline.json`: `GET /repos/owner/repo/issues/12/timeline`
- `issue-9.json`: `GET /repos/owner/repo/issues/9` (a pull request seen through the issues API)
