"""Reviews an agent outside this host leaves on an agent/* PR, used like the ones our review jobs publish
(docs/architecture/dev-jobs.md "Outside reviews"; AGENTS.md says how to write one).

take() handles one submitted GitHub review, after the webhook's rescan (pr_sync.take_reviews). It counts only when its
body starts with MARKER and it is on the PR's live head. The reviewer reports findings, never a grade that counts: the
verdict block is read by the review jobs' parser and graded by the base branch's review policy and the owner overrides
in root's record. The result is a finished review record in the shape of a job's (loop_content.py keeps it), so:
  - its findings are read by the one content reader,
  - root attests its digest (`ra-turn review job`) and logs the fact review_completed, producer "outside",
  - the next dev job continuing the PR fixes them first while the head is the same (dev_job_steps.open_review). It starts
    nothing by itself.
Who wrote the review isn't checked: any review with the marker counts.
"""

from devjobs import loop_content, loop_facts, pr_subscriptions, review_policy
from devjobs.dev_job_pr import blocking_findings, review_report, verdict_block
from devjobs.pr_sub_binding import agent_pr_problem, pr_facts
from ra_common.loop_events import OUTSIDE
from tracing import turn_record

MARKER = "[outside-review]"


def dev_jobs():
    from devjobs import dev_jobs as dj  # lazily: it's heavy
    return dj


def marked(review):
    lines = str(review.get("body") or "").strip().splitlines()
    return review.get("state") == "COMMENTED" and bool(lines) and lines[0].strip() == MARKER


def take(repo, repo_dir, gh, number, review_id, commit, trace_id):
    """-> (outcome, reason, counts) for the scan's trace. Raises when GitHub, git or root can't answer now: the caller
    tries again on its next scan, and nothing is reported twice (root writes a fact once)."""
    rid = f"gh-{review_id}"
    if (loop_content.load(rid) or {}).get("review_published"):
        return "noop", "already_taken", {}
    review = gh.get_review(number, review_id)
    if not marked(review):
        return "noop", "no_marker", {}
    pr = pr_facts(gh.get_pr(number), gh.repo)
    if agent_pr_problem(pr):
        return "refused", "wrong_pr", {}
    if not commit == review.get("commit_id") == pr["head"]:
        return "refused", "stale_head", {}
    result = verdict_block(review["body"])
    if not result:
        return "refused", "no_verdict", {}
    try:
        grade(repo, repo_dir, number, commit, result, trace_id)
    except (ValueError, KeyError, TypeError):
        return "refused", "invalid_policy", {}
    now, report = dev_jobs().now_iso(), review_report(OUTSIDE, commit, result)
    record = {"id": rid, "repo": repo, "github_repo": gh.repo, "pr_number": number, "pr_url": pr["url"],
              "branch": pr["branch"], "agent": OUTSIDE, "review_only": True, "status": "done",
              "verdict": result["verdict"], "review_commit": commit, "published_round": OUTSIDE,
              "open_findings": blocking_findings(result), "review_reports": [report], "review_published": False,
              "created": now, "finished": now, "trace_id": trace_id}
    loop_content.save_outside(record)  # before the fact: a Subscription reads the findings the fact points at
    if not turn_record.review_evidence(record, record=True, trace_id=trace_id):
        raise RuntimeError("root did not record the review")
    fields = loop_facts.review_fields(report)
    fact = loop_facts.write("review_completed", trace_id, repo=repo, pr=number, job=rid, **fields)
    if not fact:
        raise RuntimeError("root did not log the review")
    if fact == "refused":
        return "refused", "root_refused", {}
    loop_content.save_outside(dict(record, review_published=True))
    pr_subscriptions.board_job(record, dict(fields, kind="review_completed", outcome=result["verdict"]), progress=True)
    return "ok", None, {"review": rid, "verdict": result["verdict"], "findings": len(result["findings"])}


def grade(repo, repo_dir, number, commit, result, trace_id):
    """Grade the findings as review_turn does (dev_job_review.py), with the task of the newest job on the PR: accepted
    risks are quoted from it. Where the policy applies, a finding without its facts is at least major."""
    dj = dev_jobs()
    base = dj.git(repo_dir, "rev-parse", f"origin/{dj.default_branch(repo_dir)}")
    policy, selected = review_policy.load(lambda *args: dj.git(repo_dir, *args), base, commit)
    overrides, problem = loop_content.overrides(repo, number, trace_id=trace_id)
    if problem:
        raise RuntimeError(problem)
    if policy:
        for finding in result["findings"]:
            for fact in review_policy.STRUCTURED_FIELDS:
                finding.setdefault(fact, None)
        task = (dj.find_earlier_job(dj.list_jobs(), repo, {"pr": number}) or {}).get("task") or ""
        policy.apply(result, selected, task, loop_content.log)
    if overrides:
        review_policy.apply_overrides(result, overrides, loop_content.log)
