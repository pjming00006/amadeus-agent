"""Profile selection for the first agent turn of a dev job."""

import job_routes
import route_dispatch
import usage_limits
from devjobs.dev_job_cards import job_account
from ra_common.signed import JOB_ROUTE_FIELDS


class SafeStartFailure(Exception):
    """The provider did no work, so the first turn can try another profile."""

    def __init__(self, message, reason):
        super().__init__(message)
        self.reason = reason


def route_fields(job):
    """Copy the signed profile selection when retrying or continuing a queued job."""
    return {key: job[key] for key in JOB_ROUTE_FIELDS if key in job}


def route_problem(sel, root):
    why = job_routes.problem(sel, root=root)
    if why:
        return why, job_routes.skip_code(sel, root=root)
    if usage_limits.live_limit(sel.agent, sel.account, root):
        return "usage limit reached", "quota"
    return None, None


class RouteSteps:
    def init_route(self, job, root):
        self.dev_rules = self.base_dev_rules = None
        self.agent, self.account = job.get("agent"), job_account(job)
        self.model = self.review_model = None
        self.sandbox = None
        self.route_id, self.route_root = job.get("route_id"), root
        self.ordered_start = False
        self.route_pending = bool(self.route_id)

    def agent_turn(self, session, text, workdir, rules, readonly=False):
        if self.route_pending and session is None:
            self.route_pending = False
            return self.first_turn(text, workdir, rules, readonly)
        return self.attempt(session, text, workdir, rules, readonly)

    def with_dev_memory(self, rules):
        try:
            import agent_memory

            return agent_memory.with_memory(self.agent, rules)
        except Exception as e:  # noqa: BLE001 - memory must not stop the job
            self.note(f"shared memory section skipped: {e}")
            return rules

    def first_turn(self, text, workdir, rules, readonly):
        """Walk the signed launch order through route_dispatch, advancing only on a verified pre-work refusal."""
        mode = self.job.get("route_mode", "down")
        trace_id, meta = self.job["trace_id"], {"job_id": self.job["id"]}
        self.ordered_start = True
        try:
            try:
                candidates = route_dispatch.saved(self.job, "dev", root=self.route_root, fresh=False)
            except job_routes.RouteError as e:
                job_routes.record(None, "refused", "rules_unreadable", trace_id, "dev_job", kind="dev",
                                  candidate=self.route_id, mode=mode, **meta)
                self.fail(str(e))

            def check(sel):
                self.check_cancel()
                why, reason = route_problem(sel, self.route_root)
                return route_dispatch.Skip(why, reason) if why else None

            def attempt(sel, _, step):
                self.agent, self.account, self.route_id = sel.agent, sel.account, sel.candidate.id
                self.model = sel.settings.effective_alias
                self.review_model = sel.destination.review_model
                self.sandbox = sel.destination.sandbox
                self.dev_rules = self.with_dev_memory(self.base_dev_rules)
                self.update(run_profile_id=sel.candidate.id)
                step.started()
                self.note(f"Starting on {sel.label()}.")
                try:
                    return route_dispatch.Attempt(
                        self.attempt(None, text, workdir, rules if readonly else self.dev_rules, readonly),
                        "ok", "completed")
                except SafeStartFailure as e:
                    return route_dispatch.Attempt(retry=e.reason, note=str(e))

            result = route_dispatch.dispatch(candidates, attempt, trace_id=trace_id, check=check, tool="dev_job",
                                             meta=dict(meta, readonly=True) if readonly else meta)
        finally:
            self.ordered_start = False
        if result.selection is None:
            end = "Fallback is disabled." if mode == "none" else "Global chain exhausted."
            self.fail("\n".join([end, *result.reasons]))
        return result.value
