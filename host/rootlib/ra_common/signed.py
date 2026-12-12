"""Root-signed requests: what the agent may ask for depends on the turn it's in, and only root can tell.

The agent user has the instance role (it can invoke the wake-bot Lambda) and owns the dev-job queue, so refusing
in agent-tasks / agent-dev alone stops nothing: a turn could call the Lambda with boto3 or write a job file
itself. So `sudo ra-turn sign` (root) looks up the caller's turn with ra_common.turn.kind_of() and signs only
what that turn may ask for, with the shared approval key (approval.key: root here, Lambda-only in SSM; the agent
can't read either), each in its own signing domain:

  task  agent-tasks create / followup / move -> the Lambda (wake-bot src/tasks.py verify_signed()) acts only on
        a valid signature. Refused in a read-only turn (jobfail); followup and move are refused in a follow-up's
        run (no chains). The signed request carries origin_kind (the recorded kind, or null), exp and a nonce,
        so the Lambda takes the origin from root, not from the client.
  job   agent-dev start (and the bridge's Retry / Sync taps) -> a "signed" stamp in the job file; the dev-job
        runner has root check it (`sudo ra-turn check job`, only from remote-agent-jobs.service) before it runs
        the job, and root remembers the job id, so a stamp runs once. Refused in a read-only turn. Root also
        keeps its own copy of what it signed (kept_copy()); the bridge's Retry tap rebuilds a failed job from
        that copy (`sudo ra-turn verify job`, check_retry()), never from the agent-owned job file alone.
  decision  agent-dev decide (the owner's continue / accept / stop for a dev job paused after review round 2,
        lib/devjobs/dev_job_decision.py) -> a signed {"v", "job", "choice", "iat", "nonce", "sig"} the CLI leaves
        next to the job; the paused job's worker has root check it (`sudo ra-turn check decision`, only from
        remote-agent-jobs.service): signed after the pause began, for that job, each nonce once. Refused in the
        same turns as a job (read-only, correspondent mail, detached).
  pause  the paused job's runner tells root when the pause begins (`sudo ra-turn pause job`, once per job that root
        let run, with the reviewed commit and the PR number): root keeps the start, the commit and the PR, so the
        agent-owned record can't move the 24 h window or point the job at another commit or PR. After a worker
        restart the worker has root check the job again (`sudo ra-turn resume job`, check_resume()) before it waits
        again: the record's stamp matches root's kept copy, the fields root signed are unchanged, the branch is the
        job's, root saw the pause, and the record's reviewed commit and PR are the ones root kept. Root answers with
        its copy and the pause start; a decision is still checked as above.
  gpu   ra-gpu status / start / stop -> the Lambda (wake-bot src/gpu.py verify()) powers the GPU model box only on
        a valid signature. ra-gpu is root itself and invokes the Lambda in-process, so the agent never holds a
        signed request. A start from a read-only turn or a detached process isn't signed (sign_gpu()).

canonical() is byte-for-byte the Lambda's (tests/test_wake_bot_signed_requests.py checks both sides). Stdlib only.
"""

import hashlib
import hmac
import json
import re
import secrets

from ra_common.trace import current_trace_id
from ra_common import Refused, turn

TASK_DOMAIN = "ra-tasks-request/v1"
JOB_DOMAIN = "ra-dev-job/v1"
DURABLE_JOB_DOMAIN = "ra-dev-job/v2"
GPU_DOMAIN = "ra-gpu-request/v1"
DECISION_DOMAIN = "ra-dev-decision/v1"
DECISIONS = ("continue", "accept", "stop")
DECISION_MAX_AGE = 25 * 3600  # the job waits 24 h (dev_job_decision.TIMEOUT); a stamp never outlives that
GPU_TTL = 300  # the Lambda checks the same bound (gpu.REQUEST_TTL)
GPU_ACTIONS = ("status", "start", "stop")
TASK_TTL = 300  # the Lambda checks the same bound (tasks.REQUEST_TTL)
JOB_MAX_AGE = 14 * 86400  # legacy v1 stamps only
SIGNED_ACTIONS = ("create", "followup", "move", "edit")
NO_CHAIN_ACTIONS = ("followup", "move", "edit")
MAX_REQUEST = 256 * 1024
HEX64 = re.compile(r"[0-9a-f]{64}").fullmatch
NONCE = re.compile(r"[0-9a-f]{32}").fullmatch
JOB_ID = re.compile(r"[a-z0-9]{6}").fullmatch
# Fields root sets: whatever the client sent for them is dropped first.
TASK_STAMP = ("v", "origin_kind", "exp", "nonce", "sig", "trace_id")
JOB_UNSIGNED = ("signed", "status")  # the runner and request_cancel change "status"; nothing else before it runs
# What a Retry takes over from the failed job (lib/devjobs/job_failures.py retry()): these must still be what root
# signed, and the new job is built from root's copy of them.
JOB_ROUTE_FIELDS = ("profile_id", "route_id", "route_mode", "route_remaining")
RETRY_FIELDS = ("id", "repo", "task", "title", "agent", "account", "chat_id", "origin", "continues", "after",
                "keep_hold", "review_only", *JOB_ROUTE_FIELDS)
NO_CHAIN = ("this run was started by a follow-up, and follow-ups can't set more follow-ups or move tasks "
            "(no chains). Suggest it to the owner instead")


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _mac(key, message):
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def mac(key, domain, text):
    return _mac(key, _message(domain, text))


def _message(domain, text):
    return f"{domain}\n{text}".encode("utf-8")


def matches(left, right):
    """Compare a request or preview digest in constant time."""
    return hmac.compare_digest(left, right)


def verify(key, message, signature):
    """Verify a signature over the caller's domain-prefixed wire bytes."""
    return matches(_mac(key, message), signature)


def refuse_for(kind, action, what):
    """Refused when a turn of `kind` (turn.kind_of(); None: not a recorded turn) may not ask for `action`
    (a task action, or "job"; what: how the refusal names it)."""
    if kind in turn.READ_ONLY:
        raise Refused(f"{turn.WHY[kind]}: {what} is not allowed here. Suggest it to the owner instead")
    if kind == "peer_mail" and action in (*NO_CHAIN_ACTIONS, "job"):
        raise Refused("correspondent mail can only propose a new task for the owner to confirm")
    if kind == "followup" and action in NO_CHAIN_ACTIONS:
        raise Refused(NO_CHAIN)


def parse(data):
    """A JSON object from stdin's bytes, or Refused."""
    if len(data) > MAX_REQUEST:
        raise Refused(f"the request is larger than {MAX_REQUEST // 1024} KB")
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("the request isn't JSON") from None
    if not isinstance(obj, dict):
        raise Refused("the request isn't a JSON object")
    return obj


# ---- task requests (agent-tasks -> Lambda) -----------------------------------------------------------------

def sign_task(key, req, kind, now, nonce=None):
    """The request as the Lambda wants it: root's fields (TASK_STAMP) replaced, signed. Refused for an action
    that isn't signed here or that this turn may not ask for."""
    action = req.get("action")
    if action not in SIGNED_ACTIONS:
        raise Refused(f"only {', '.join(SIGNED_ACTIONS)} requests are signed")
    refuse_for(kind, action, f"agent-tasks {action}")
    out = {k: v for k, v in req.items() if k not in TASK_STAMP}
    out.update(v=1, origin_kind=kind, exp=int(now) + TASK_TTL, nonce=nonce or secrets.token_hex(16))
    trace_id = current_trace_id()
    if trace_id:
        out["trace_id"] = trace_id
    out["sig"] = mac(key, TASK_DOMAIN, canonical(out))
    return out


def check_task(key, req, now):
    """The Lambda's check, here for the tests (src/tasks.py verify_signed() is the one that counts)."""
    sig = req.get("sig")
    body = {k: v for k, v in req.items() if k != "sig"}
    if not (isinstance(sig, str) and HEX64(sig) and verify(key, _message(TASK_DOMAIN, canonical(body)), sig)):
        raise Refused("not signed by the host's root")
    if not (type(req.get("exp")) is int and now < req["exp"] <= now + TASK_TTL + 60):
        raise Refused("the signature expired")
    return req


# ---- dev jobs (agent-dev -> the job runner) ----------------------------------------------------------------

def job_branch(job):
    """The branch created for a new dev job."""
    slug = re.sub(r"[^a-z0-9]+", "-", (job.get("title") or job["task"]).lower()).strip("-")
    return f"agent/{slug[:40].rstrip('-') or 'change'}-{job['id']}"


def check_continuation(source, child):
    """A worker may continue the same task and checkout after one other job."""
    fields = ("repo", "task", "title", "agent", "account", "scope", "chat_id", "origin", "selection", "sync",
              "keep_hold", "review_only", *JOB_ROUTE_FIELDS)
    extra = ("id", "status", "created", "continues", "after", "continuation_of", "trace_id", "origin_trace_id",
             "merge_review")
    if (child.keys() - set(fields + extra) or any(source.get(field) != child.get(field) for field in fields)
            or child.get("id") == source["id"] or child.get("continuation_of") != source["id"]):
        raise Refused("the continuation changed the original job")
    after = child.get("after")
    if (not isinstance(after, list) or len(after) != 1 or not isinstance(after[0], str)
            or not JOB_ID(after[0]) or after[0] in (source["id"], child.get("id"))):
        raise Refused("the continuation needs one other job as a dependency")
    target = child.get("continues")
    if not isinstance(target, dict) or target.keys() - {"branch", "pr"}:
        raise Refused("the continuation has an invalid checkout")
    original = source.get("continues") or {"branch": job_branch(source)}
    branch, pr = target.get("branch"), target.get("pr")
    if (not isinstance(branch, str) or not re.fullmatch(r"agent/[A-Za-z0-9._/-]+", branch) or ".." in branch
            or ("pr" in target and (type(pr) is not int or pr <= 0))
            or (original.get("branch") and branch != original["branch"])
            or (original.get("pr") and pr != original["pr"])):
        raise Refused("the continuation changed the original checkout")
    if "merge_review" in child:
        review = child["merge_review"]
        if (source.get("sync") is not True or not isinstance(review, dict)
                or review.keys() != {"head", "merge", "files", "check", "reply"}
                or any(not isinstance(review[k], str) for k in ("head", "merge", "check", "reply"))
                or any(not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", review[k]) for k in ("head", "merge"))
                or not isinstance(review["files"], list) or any(not isinstance(f, str) for f in review["files"])):
            raise Refused("the continuation has an invalid merge review")


def job_text(job, iat):
    body = {k: v for k, v in job.items() if k not in JOB_UNSIGNED}
    return f"{iat}\n{canonical(body)}"


def sign_job(key, job, kind, now):
    """The stamp for a new job record ({"v", "iat", "sig"}, stored as job["signed"]). Refused in a read-only turn,
    for a job that isn't a new queued one, or one without a proper id."""
    refuse_for(kind, "job", "queuing a dev job")
    if not JOB_ID(str(job.get("id") or "")) or job.get("status") != "queued":
        raise Refused("only a new queued job with a proper id is signed")
    iat = int(now)
    return {"v": 2, "iat": iat, "sig": mac(key, DURABLE_JOB_DOMAIN, job_text(job, iat))}


def check_job(key, job, now, checked):
    """Refuse invalid stamps and previously checked IDs. Only legacy stamps expire."""
    stamp = job.get("signed")
    jid = str(job.get("id") or "")
    if not JOB_ID(jid):
        raise Refused("not a job id")
    if not (isinstance(stamp, dict) and type(stamp.get("iat")) is int and isinstance(stamp.get("sig"), str)
            and HEX64(stamp["sig"])):
        raise Refused("the job has no root signature (not queued through agent-dev)")
    version = stamp.get("v")
    domain = DURABLE_JOB_DOMAIN if version == 2 else JOB_DOMAIN
    if version not in (1, 2) or not verify(key, _message(domain, job_text(job, stamp["iat"])), stamp["sig"]):
        raise Refused("the job's signature doesn't match (changed after it was queued)")
    if stamp["iat"] > now + 60 or (version == 1 and stamp["iat"] <= now - JOB_MAX_AGE):
        raise Refused("the job's signature expired")
    if jid in checked:
        raise Refused("this job already ran (a signature runs once)")
    return jid


def kept_copy(job, iat):
    """Root's own record of a job it just signed (ra-turn keeps it root-only): {"iat", "job"} with the signed body."""
    return {"iat": int(iat), "job": {k: v for k, v in job.items() if k not in JOB_UNSIGNED}}


def check_retry(kept, job):
    """Root's kept copy's job (see kept_copy) when the agent-owned record `job` still has the fields a Retry takes
    (RETRY_FIELDS) as root signed them. Refused, naming the changed fields (names only), otherwise."""
    body = kept.get("job") if isinstance(kept, dict) else None
    if not isinstance(body, dict) or body.get("id") != job.get("id"):
        raise Refused("root has no signed copy of this job")
    changed = [k for k in RETRY_FIELDS if body.get(k) != job.get(k)]
    if changed:
        raise Refused(f"the job record changed after it was queued ({', '.join(changed)}), so it isn't retried")
    return body


# ---- owner decisions on a paused dev job (agent-dev decide -> the job runner) -----------------------------

def sign_decision(key, req, kind, now, nonce=None):
    """The signed decision for a paused job. Refused where queuing a job is (refuse_for "job"), and for anything
    but {"job": <job id>, "choice": one of DECISIONS}."""
    refuse_for(kind, "job", "deciding on a dev job")
    jid, choice = req.get("job"), req.get("choice")
    if not (isinstance(jid, str) and JOB_ID(jid)) or choice not in DECISIONS or req.keys() - {"job", "choice"}:
        raise Refused(f"a decision is a job id and one of {', '.join(DECISIONS)}")
    out = {"v": 1, "job": jid, "choice": choice, "iat": int(now), "nonce": nonce or secrets.token_hex(16)}
    out["sig"] = mac(key, DECISION_DOMAIN, canonical(out))
    return out


def check_decision(key, req, now, seen):
    """The runner's check of decision req["decision"] for paused job req["job"], which began waiting at
    req["since"] (epoch s). -> (job id, choice, nonce). Refused for a bad or reused signature, another job's
    decision, or one signed before the pause began or too long ago."""
    stamp, jid, since = req.get("decision"), req.get("job"), req.get("since")
    if not (isinstance(jid, str) and JOB_ID(jid)) or type(since) is not int:
        raise Refused("the check needs the paused job's id and when it began waiting")
    if not isinstance(stamp, dict) or stamp.keys() != {"v", "job", "choice", "iat", "nonce", "sig"}:
        raise Refused("the decision has no root signature (not made with agent-dev decide)")
    sig, body = stamp["sig"], {k: v for k, v in stamp.items() if k != "sig"}
    if not (isinstance(sig, str) and HEX64(sig) and verify(key, _message(DECISION_DOMAIN, canonical(body)), sig)):
        raise Refused("the decision's signature doesn't match")
    if stamp["v"] != 1 or stamp["job"] != jid or stamp["choice"] not in DECISIONS:
        raise Refused("the decision is for another job")
    if not (isinstance(stamp["nonce"], str) and NONCE(stamp["nonce"])) or type(stamp["iat"]) is not int:
        raise Refused("the decision's stamp is malformed")
    if stamp["iat"] < since - 60 or stamp["iat"] > now + 60 or stamp["iat"] <= now - DECISION_MAX_AGE:
        raise Refused("the decision was signed before this pause began, or has expired")
    if stamp["nonce"] in seen:
        raise Refused("this decision was already used (a decision counts once)")
    return jid, stamp["choice"], stamp["nonce"]


# ---- a paused dev job across a worker restart (ra-turn pause/resume job) ----------------------------------

PAUSE_MAX_AGE = JOB_MAX_AGE  # how long root remembers when a job paused


PAUSE_COMMIT = re.compile(r"[0-9A-Za-z_-]{1,64}").fullmatch  # the reviewed commit (a git object id; only compared)


def check_pause(req, checked, paused):
    """The runner's pause of job req["job"] at reviewed commit req["commit"] on PR req["pr"] (None without a PR): a
    job root let run, paused once. -> (job id, {"commit", "pr"}) for root's pause record."""
    jid = req.get("job") if isinstance(req, dict) else None
    if not (isinstance(jid, str) and JOB_ID(jid)) or req.keys() != {"job", "commit", "pr"}:
        raise Refused("a pause names one job id, its reviewed commit and its PR")
    commit, pr = req["commit"], req["pr"]
    if not (isinstance(commit, str) and PAUSE_COMMIT(commit)) or not (pr is None or (type(pr) is int and pr > 0)):
        raise Refused("a pause names the reviewed commit and the PR number")
    if jid not in checked:
        raise Refused("this job never ran")
    if jid in paused:
        raise Refused("this job already paused for a decision (a job pauses once)")
    return jid, {"commit": commit, "pr": pr}


def valid_pause(entry):
    """One entry of root's pause record: {"since", "commit", "pr"}."""
    return (isinstance(entry, dict) and entry.keys() == {"since", "commit", "pr"} and type(entry["since"]) is int
            and isinstance(entry["commit"], str) and bool(PAUSE_COMMIT(entry["commit"]))
            and (entry["pr"] is None or (type(entry["pr"]) is int and entry["pr"] > 0)))


def check_resume(key, kept, job, checked, paused):
    """A job that waited for a decision when the worker restarted. -> (root's copy of the signed job, when the pause
    began). Refused unless root let it run and saw it pause, its stamp is the one root kept, the fields root signed
    are unchanged (check_retry), its branch is the job's own, and its reviewed commit and PR are the ones the runner
    gave root at the pause. The decision itself is checked as before."""
    jid = job.get("id") if isinstance(job, dict) else None
    if not (isinstance(jid, str) and JOB_ID(jid)):
        raise Refused("not a job id")
    if jid not in checked:
        raise Refused("this job never ran")
    pause = paused.get(jid)
    if not valid_pause(pause):
        raise Refused("root has no record of this job pausing for a decision")
    since = pause["since"]
    body = check_retry(kept, job)
    stamp = job.get("signed")
    if not (isinstance(stamp, dict) and stamp.get("v") == 2 and type(stamp.get("iat")) is int
            and stamp["iat"] == kept.get("iat") and isinstance(stamp.get("sig"), str) and HEX64(stamp["sig"])
            and verify(key, _message(DURABLE_JOB_DOMAIN, job_text(body, stamp["iat"])), stamp["sig"])):
        raise Refused("the job's signature doesn't match root's copy")
    if body.get("continues") or body.get("sync"):
        raise Refused("continuations and sync jobs never pause")
    if job.get("branch") != job_branch(body):
        raise Refused("the job's branch isn't the one root's copy names")
    if job.get("review_commit") != pause["commit"] or job.get("pr_number") != pause["pr"]:
        raise Refused("the job's reviewed commit or PR isn't the one root saw at the pause")
    return body, since


# ---- GPU box power (ra-gpu -> Lambda) ------------------------------------------------------------------------

def sign_gpu(key, action, kind, now, detached=False, via=None, nonce=None, *, runtime=None):
    """A signed {"v", "action", "via", "exp", "nonce", "sig"} for wake-bot src/gpu.py. kind: turn.kind_of() of the
    caller; detached: turn.detached(). A start is refused for a read-only turn or a detached process (status and
    stop only lower the bill or read). via: a short fixed word for the Lambda's log (bridge, agent, host_shutdown)."""
    if action not in GPU_ACTIONS:
        raise Refused(f"only {', '.join(GPU_ACTIONS)} are signed")
    if action == "start":
        refuse_for(kind, "gpu", "starting the GPU model box")
        if detached:
            raise Refused("this process is detached from its chat turn, so root signs nothing for it")
    out = {"v": 1, "action": action, "via": via if isinstance(via, str) and re.fullmatch(r"[a-z_]{1,20}", via)
           else None, "exp": int(now) + GPU_TTL, "nonce": nonce or secrets.token_hex(16)}
    if action == "start" and runtime is not None:
        out["runtime"] = runtime
    out["sig"] = mac(key, GPU_DOMAIN, canonical(out))
    return out
