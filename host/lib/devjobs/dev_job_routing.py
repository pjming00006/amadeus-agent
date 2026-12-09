"""Profile selection for the first agent turn of a dev job."""

import job_routes
import named_profiles
import usage_limits
from devjobs.dev_job_cards import job_account
from ra_common import Failed, destinations
from ra_common.signed import JOB_ROUTE_FIELDS
from tracing import tracing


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
        """Try the signed launch order, advancing only on a verified pre-work refusal."""
        registry = None
        reasons = []
        mode = self.job.get("route_mode", "down")
        self.ordered_start = True
        try:
            try:
                return self.attempt(None, text, workdir, rules, readonly)
            except SafeStartFailure as e:
                reasons.append(str(e))
                self.record_route("retry", e.reason, self.route_id, mode)
            for id_ in self.job.get("route_remaining", ()):
                self.check_cancel()
                if registry is None:
                    try:
                        registry = named_profiles.registry(named_profiles.load())
                    except Failed as e:
                        self.record_route("refused", "rules_unreadable", id_, mode)
                        reasons.append(str(e))
                        break
                ref = destinations.Ref(id_)
                dest = destinations.resolve(ref, registry)
                sel = job_routes.make_selection("dev", dest, "chain", "chain", ordered=True, ref=ref,
                                                blocked=None if dest else "profile isn't available", root=self.route_root)
                why, reason = route_problem(sel, self.route_root)
                if why:
                    self.record_route("skipped", reason, id_, mode)
                    reasons.append(f"Skipped {sel.label()} · {why}")
                    continue
                self.agent, self.account, self.route_id = sel.agent, sel.account, id_
                self.dev_rules = self.with_dev_memory(self.base_dev_rules)
                self.update(run_profile_id=id_)
                self.record_route("started", None, id_, mode)
                self.note(f"Trying {sel.label()} after a launch refusal.")
                try:
                    return self.attempt(None, text, workdir, rules if readonly else self.dev_rules, readonly)
                except SafeStartFailure as e:
                    reasons.append(str(e))
                    self.record_route("retry", e.reason, id_, mode)
        finally:
            self.ordered_start = False
        self.record_route("refused", "no_eligible_candidate", self.route_id, mode)
        end = "Fallback is disabled." if mode == "none" else "Global chain exhausted."
        self.fail("\n".join([end, *reasons]))

    def record_route(self, outcome, reason, id_, mode):
        tracing.write_action("dev_job", "route.resolve", outcome, reason, self.job["trace_id"],
                             kind="dev", job_id=self.job["id"], candidate=id_, mode=mode)
