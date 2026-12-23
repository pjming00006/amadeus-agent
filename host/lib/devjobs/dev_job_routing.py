"""Profile selection and sandbox resolution for dev job turns."""

import accounts
import execution_settings
import host_config
import job_routes
import model_capabilities
import named_profiles
import route_dispatch
import task_preferences
import usage_limits
from devjobs.dev_job_cards import job_account
from tracing import tracing
from ra_common import Failed, agent_profiles, destinations
from ra_common.signed import JOB_ROUTE_FIELDS


class SafeStartFailure(Exception):
    """The provider did no work, so the first turn can try another profile."""

    def __init__(self, message, reason):
        super().__init__(message)
        self.reason = reason


def route_fields(job):
    """Copy the signed route and explicit effort for retries and worker continuations."""
    return {key: job[key] for key in JOB_ROUTE_FIELDS if key in job}


def job_report(sel, readonly):
    """Inspect the model the adapter will launch for this role, including host defaults."""
    cfg = host_config.load()
    model = sel.settings.effective_alias
    if sel.agent in agent_profiles.NATIVE_MODEL_AGENTS:
        model = model_capabilities.adapter(sel.agent).job_model(
            host_config.settings(cfg), model, sel.destination.review_model if readonly else None,
            accounts.read_only(readonly))
    target = model_capabilities.Destination(sel.candidate.id, sel.agent, sel.destination.account, model)
    return model_capabilities.describe(target, cfg)


def effort_problem(sel, effort, review_only):
    """Check all applicable roles before committing to a profile, even when a review runs first."""
    if effort is None:
        return None
    try:
        task_preferences.validate({"reasoning_effort": effort})
    except ValueError as e:
        return str(e)
    if sel.destination is None:
        return None  # the worker checks unavailable profiles when walking the saved route
    for readonly in ((True,) if review_only else (False, True)):
        try:
            report = job_report(sel, readonly)
        except (OSError, ValueError):
            return f"Cannot check reasoning effort support on {sel.label()}."
        if not execution_settings.effort_control(report, effort):
            role = "reviewer" if readonly else "developer"
            return f"The {role} cannot request {effort} reasoning effort on {sel.label()}."
    return None


def route_problem(sel, root):
    why = job_routes.problem(sel, root=root)
    if why:
        return why, job_routes.skip_code(sel, root=root)
    if usage_limits.live_limit(sel.agent, sel.account, root):
        return "usage limit reached", "quota"
    return None, None


class RouteSteps:
    def init_route(self, job, root):
        self.dev_rules = None
        self.agent, self.account = job.get("agent"), job_account(job)
        self.model = self.review_model = self.selection = self.profile_effort = None
        self.route_id, self.route_root = job.get("route_id"), root
        self.ordered_start = False
        self.route_pending = bool(self.route_id or job.get("expected_head") or job.get("start_head"))
        self.resume_profile = None

    @host_config.turn_settings()
    def agent_turn(self, session, text, workdir, rules, readonly=False):
        if self.route_pending and (session is None or self.resume_profile):
            self.route_pending = False
            return self.first_turn(session, text, workdir, rules, readonly)
        sandbox = self.turn_sandbox(readonly)
        return self.attempt(session, text, workdir, rules, readonly, sandbox)

    def turn_execution(self, readonly):
        """Resolve the job override over the selected profile's default for this turn."""
        effort = self.job.get("reasoning_effort")
        if self.selection is None or not (effort or self.profile_effort):
            return None
        report = job_report(self.selection, readonly)
        target = report.destination
        control = execution_settings.effort_control(report, effort or self.profile_effort)
        defaults = {"reasoning_effort": self.profile_effort} if self.profile_effort else {}
        overrides = {"reasoning_effort": effort} if effort else {}
        resolved = execution_settings.resolve(defaults, overrides, execution_settings.Policy(None, effort_control=control))
        if effort:
            resolved.sources["reasoning_effort"] = "job"
        config = execution_settings.snapshot(target.id, target.provider, target.account, report.observed_model_alias,
                                             resolved.effective)
        return execution_settings.attempt_metadata(resolved, config, tracing.new_trace_id())

    def turn_launch_env(self, state):
        """Refuse a launch that would silently drop the job's explicit effort."""
        launch = execution_settings.launch_env(state["execution"])
        effort = self.job.get("reasoning_effort")
        if effort is not None and launch["RA_REASONING_EFFORT"] != effort:
            state.update(outcome="refused", reason="unsupported_effort")
            message = f"This profile cannot request {effort} reasoning effort for this turn."
            if self.ordered_start:
                raise SafeStartFailure(message, "missing_reasoning_control")
            self.fail(message, reason="unsupported_effort")
        return launch

    def turn_sandbox(self, readonly, destination=None):
        if accounts.read_only(readonly) or not self.route_id or self.agent not in agent_profiles.CODEX_AGENTS:
            return accounts.codex_sandbox(self.agent, readonly=readonly)
        # Keep the chosen login and models. Read the approved sandbox again for each launch.
        dest = destination
        if dest is None:
            try:
                registry = named_profiles.registry(named_profiles.load())
            except Failed as e:
                self.fail(str(e))
            dest = registry.get(destinations.Ref(self.route_id))
        if dest is None or (dest.agent, dest.binding(accounts.default())) != (self.agent, self.account):
            self.fail("The selected profile is unavailable or its login changed.")
        return accounts.codex_sandbox(self.agent, dest.sandbox)

    def with_dev_memory(self, rules):
        try:
            import agent_memory

            return agent_memory.with_memory(self.agent, rules)
        except Exception as e:  # noqa: BLE001 - memory must not stop the job
            self.note(f"shared memory section skipped: {e}")
            return rules

    def first_turn(self, session, text, workdir, rules, readonly):
        """Walk the signed launch order through route_dispatch, advancing only on a verified pre-work refusal."""
        mode = self.job.get("route_mode", "down")
        trace_id, meta = self.job["trace_id"], {"job_id": self.job["id"]}
        self.ordered_start = True
        try:
            try:
                profiles = named_profiles.load()
                if self.job.get("expected_head") or self.job.get("start_head"):
                    # A subscription grant (review or loop extension) never accepts routing options from the caller.
                    candidates = route_dispatch.plan("dev", host_config.default_agent(), root=self.route_root,
                                                     profiles=profiles)
                    mode = candidates[0].mode
                else:
                    candidates = route_dispatch.saved(self.job, "dev", root=self.route_root, profiles=profiles,
                                                      fresh=False)
                if self.resume_profile:
                    candidates = tuple(sel for sel in candidates if sel.candidate.id == self.resume_profile
                                       and (sel.agent, sel.account) == (self.agent, self.account))
                    if not candidates:
                        self.fail("The selected job profile is no longer available.")
            except (Failed, job_routes.RouteError) as e:
                job_routes.record(None, "refused", "rules_unreadable", trace_id, "dev_job", kind="dev",
                                  candidate=self.route_id, mode=mode, **meta)
                self.fail(str(e))

            def check(sel):
                self.check_cancel()
                why, reason = route_problem(sel, self.route_root)
                if why:
                    return route_dispatch.Skip(why, reason)
                why = effort_problem(sel, self.job.get("reasoning_effort"), self.job.get("review_only"))
                return route_dispatch.Skip(why, "unsupported_effort") if why else None

            def attempt(sel, _, step):
                self.agent, self.account, self.route_id = sel.agent, sel.account, sel.candidate.id
                self.model = sel.settings.effective_alias
                self.review_model = sel.destination.review_model
                self.selection = sel
                options = named_profiles.launch_args(profiles, sel.destination)
                self.profile_effort = options.get("execution_defaults", {}).get("reasoning_effort")
                self.update(run_profile_id=sel.candidate.id)
                self.note(f"Starting on {sel.label()}.")
                try:
                    sandbox = self.turn_sandbox(readonly, sel.destination)
                    step.started(sandbox=sandbox)
                    return route_dispatch.Attempt(
                        self.attempt(session, text, workdir, rules, readonly, sandbox),
                        "ok", "completed")
                except SafeStartFailure as e:
                    return route_dispatch.Attempt(retry=e.reason, note=str(e))

            result = route_dispatch.dispatch(candidates, attempt, trace_id=trace_id, check=check, tool="dev_job",
                                             meta=dict(meta, readonly=True) if accounts.read_only(readonly) else meta)
        finally:
            self.ordered_start = False
        if result.selection is None:
            end = "Fallback is disabled." if mode == "none" else "Global chain exhausted."
            self.fail("\n".join([end, *result.reasons]))
        return result.value
