"""Reviews an agent outside this host leaves on an agent/* PR, used like the ones our review jobs publish
(docs/architecture/dev-jobs.md "Outside reviews"; AGENTS.md says how to write one).

take() handles one submitted GitHub review, after the webhook's rescan (pr_sync.take_reviews). It counts only when its
body starts with MARKER and it is on the live head of a PR into the default branch. The reviewer reports findings, never
a grade that counts: the verdict block is read by the review jobs' parser and graded by the base branch's review policy
and the owner overrides in root's record. The result is a finished review record in the shape of a job's
(loop_content.py keeps it), so:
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
    live = gh.get_pr(number)
    pr = pr_facts(live, gh.repo)
    if agent_pr_problem(pr):
        return "refused", "wrong_pr", {}
    base = dev_jobs().default_branch(repo_dir)
    if (live.get("base") or {}).get("ref") != base:
        return "refused", "pr_base_mismatch", {}
    if not commit == review.get("commit_id") == pr["head"]:
        return "refused", "stale_head", {}
    result = verdict_block(review["body"])
    if not result:
        return "refused", "no_verdict", {}
    try:
        graded = grade(repo, repo_dir, number, base, commit, result, trace_id)
    except (ValueError, KeyError, TypeError):
        return "refused", "invalid_policy", {}
    if not graded:
        return "refused", "no_policy", {}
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


def grade(repo, repo_dir, number, base, commit, result, trace_id):
    """Grade the findings by the policy on the default branch `base`, then the owner overrides. -> False when the base
    has no policy: the reviewer's own severity never counts. A finding without all its facts is at least major. No task
    text is used, so only an override lowers a grade: the job records that hold it can be edited by an agent."""
    git = dev_jobs().git
    policy, selected = review_policy.load(lambda *args: git(repo_dir, *args),
                                          git(repo_dir, "rev-parse", f"origin/{base}"), commit)
    if not policy:
        return False
    overrides, problem = loop_content.overrides(repo, number, trace_id=trace_id)
    if problem:
        raise RuntimeError(problem)
    incomplete = []
    for finding in result["findings"]:
        finding.pop("severity", None)
        finding.pop("accepted_by_brief", None)
        facts = [finding.setdefault(fact, None) for fact in review_policy.STRUCTURED_FIELDS]
        if not all(facts):
            incomplete.append(finding)
    policy.apply(result, selected, "", loop_content.log)
    for finding in incomplete:
        if finding["severity"] != "blocker":
            finding["severity"] = "major"
    result["verdict"] = "changes" if blocking_findings(result) else "approve"
    if overrides:
        review_policy.apply_overrides(result, overrides, loop_content.log)
    return True
