"""The chat bridge's running turns (lib/chat/telegram_bridge.py): lets /new on the main thread stop
a worker's provider_chat (its whole process group) and throw its result away; collect() waits
for its output and gives up on a killed one. Each worker thread knows its turn (current_turn()),
so calls that don't pass it along (unattended turns) still trace its queue wait."""

import json
import os
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import replace

import accounts
import job_routes
import named_profiles
from chat import chat_idle, chat_selection, conversations
from chat.chat_history import handoff_prompt, remember, with_summary
from chat.chat_reply import limit_note, parse_reply
from chat.text_turn import InboundText
from chat.telegram_format import notice
from ra_common import Failed, destinations
from tracing import tracing
from host_config import log  # same directory


def kill_group(proc, grace=5):
    """Stop provider_chat's whole process group (bash, the agent CLI and whatever it
    started): SIGTERM now, SIGKILL after `grace` seconds for anything still there."""
    def sig(s):
        try:
            os.killpg(proc.pid, s)
        except (ProcessLookupError, PermissionError):
            pass
    sig(signal.SIGTERM)
    t = threading.Timer(grace, sig, (signal.SIGKILL,))
    t.daemon = True
    t.start()


_local = threading.local()


def current_turn():
    """The Turn this worker thread is running (Bridge.work), or None."""
    return getattr(_local, "turn", None)


def set_current_turn(turn):
    _local.turn = turn


class Turn:
    """A message a worker is running, so /new (main thread) can throw it away.

    lock guards chat state, shared by the main thread (/new, /agent) and the workers.
    kind is "chat" (a turn of the chat's one conversation; /new aborts it) or "task"
    (a scheduled run: never aborted). sent is the message's SQS SentTimestamp: a /new only
    aborts or drops what was sent before it (SQS doesn't keep order)."""

    def __init__(self, key=None, kind="chat", lock=None, sent=0, body=None):
        self.key, self.kind, self.sent, self.body = key, kind, sent, body
        self.lock = lock or threading.RLock()
        self.aborted = False    # /new threw it away: send nothing, save nothing
        self.abort_reason = "new"  # the turn event's reason: "new" (/new, stay) or "stopping" (Bridge.drain)
        self.committed = False  # its result is already saved: too late to abort
        self.nudge_token = None  # size notice this turn is publishing after committing its reply
        self.proc = None
        self.metrics = {}       # the provider's metrics for this turn (run_agent; lib/chat/chat_idle.py)
        self.conv_id = None     # the conversation it runs in: RA_CONV_ID (agent-dev's job origin)
        self.started_at = time.monotonic()  # Bridge.next_message: when its worker took it
        self.exclusive = False  # a read-only turn that runs alone (Bridge.pick)
        self.queue = {}         # Bridge.next_message: queue_ms, slot_wait_ms, concurrency (turn trace event)
        self._plock = threading.Lock()

    @staticmethod
    def queue_of(turn):
        """The turn event's queue fields for the next provider_chat call of `turn` (None: {}). The waits go
        with the first call only (a fallback call didn't wait again); concurrency with every call."""
        q = getattr(turn, "queue", None)
        if not isinstance(q, dict) or not q:
            return {}
        out = dict(q)
        q.pop("queue_ms", None)
        q.pop("slot_wait_ms", None)
        return out

    def started(self, proc):
        with self._plock:
            self.proc = proc
            aborted = self.aborted
        if aborted:
            kill_group(proc)

    def abort(self, reason="new"):
        with self._plock:
            self.aborted, self.abort_reason = True, reason
            proc = self.proc
        if proc is not None:
            kill_group(proc)


RUN_TIMEOUT = 30 * 60
KILL_WAIT = 10  # after killing provider_chat, wait at most this long for its output pipes to close


@contextmanager
def route_diagnostics(env, ordered):
    """Give an ordered provider a temporary file descriptor for redacted event summaries (JSONL)."""
    env["RA_ROUTE_TRACE_FD"] = None
    spool, options = None, {}
    with ExitStack() as stack:
        if ordered:
            if not env["RA_ATTEMPT_ID"]:
                env["RA_ATTEMPT_ID"] = tracing.new_trace_id()
            try:
                spool = stack.enter_context(tempfile.TemporaryFile())
            except OSError:
                log("Couldn't open provider route diagnostics")
            if spool is not None:
                options["pass_fds"] = (spool.fileno(),)
                env["RA_ROUTE_TRACE_FD"] = str(spool.fileno())
        yield spool, options


def record_route_timeout(spool, agent, env, timed_out):
    """Finalize diagnostics from complete redacted rows the adapter flushed before termination."""
    if not timed_out or spool is None:
        return
    try:
        spool.seek(0)
        events = [json.loads(line) for line in spool if line.endswith(b"\n")]
    except (OSError, ValueError):
        log("Couldn't read provider route diagnostics")
        return
    if events:
        tracing.write_action(agent, "route.provider_timeout", "error", "timeout", env["RA_TRACE_ID"],
                             attempt_id=env["RA_ATTEMPT_ID"], events=events)


def collect(p, text, turn=None, timeout=RUN_TIMEOUT, kill_wait=10):
    """p.communicate(text) that also gives up on a killed turn: after `timeout` s (kills the
    group) or turn.abort(), it waits at most `kill_wait` s for the output pipes to close. A
    descendant that left the process group (setsid) could otherwise hold them open and stall
    its worker. -> (stdout, stderr, timed_out)."""
    deadline = time.monotonic() + timeout
    killed_at, timed_out, data = None, False, text
    while True:
        try:
            out, err = p.communicate(data, timeout=0.5)
            return out, err, timed_out
        except subprocess.TimeoutExpired:
            data = None  # input is sent once; retrying communicate keeps all output
        now = time.monotonic()
        if killed_at is None and now > deadline:
            timed_out = True
            kill_group(p)
        if killed_at is None and (timed_out or (turn and turn.aborted)):
            killed_at = now
        if killed_at is not None and now - killed_at > kill_wait:
            for f in (p.stdin, p.stdout, p.stderr):
                try:
                    if f:
                        f.close()
                except OSError:
                    pass
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            log(f"provider_chat (pid {p.pid}) left output pipes open after being stopped; gave up on them")
            return "", "", timed_out


def guard_replay(p, replay_check, turn, kill_wait):
    """Stop the wrapper before writing its prompt if cancellation is confirmed or cannot be checked."""
    cancelled = replay_check()
    if cancelled is False and not (turn and turn.aborted):
        return None
    kill_group(p)
    collect(p, "", turn, kill_wait, kill_wait)
    if turn and turn.aborted:
        return (None, "", None), "aborted", turn.abort_reason, ""
    if cancelled is True:
        return (None, "", None), "aborted", "cancelled", ""
    return (None, "", None), "error", "cancellation_unverified", ""


def provider_result(agent, p, out, err, timed_out, timeout, turn=None):
    """Translate a completed provider call into its reply and trace outcome."""
    if turn and turn.aborted:
        return (None, "", None), "aborted", turn.abort_reason, out
    if timed_out:
        duration = f"{timeout // 60} min" if timeout >= 60 and timeout % 60 == 0 else f"{timeout:g} s"
        return (None, f"{agent} took longer than {duration} and was stopped.", None), "error", "timeout", out
    result = parse_reply(agent, p.returncode, out, err)
    return (result, *tracing.reply_outcome(out, result[2] is not None), out)


def run_with_typing(run_agent, tg, agent, session, text, msg, turn=None, images=(), account=None, trace=None,
                    model=None, **options):
    """Run the provider turn while showing a typing indicator."""
    stop = threading.Event()
    threading.Thread(target=tg.typing_while, args=(msg["chat_id"], stop), daemon=True).start()
    try:
        extra = dict(options)
        if images:
            extra["images"] = images
        if account:
            extra["account"] = account
        if trace:
            extra["trace"] = trace
        if model:
            extra["model"] = model
        return run_agent(agent, session, text, msg["chat_id"], msg.get("user_id"), turn=turn, **extra)
    finally:
        stop.set()


def keep_for_stay(tb, tg, state, key, msg, turn, sw, text, brief, images, need, message=None, *,
                  preserve_route=False, saved_files=()):
    """Save the switched turn for Stay in Previous. If the owner already tapped while the files
    were downloading, go back now and return the restored (agent, session, account)."""
    with turn.lock:
        chat = state.get(key) or {}
        switch = chat.get("switch") or {}
        stay_trace_id = tracing.valid_trace_id(switch.get("stay_trace_id")) if switch.get("id") == sw else None
        back = None if turn.aborted else conversations.keep_prompt(chat, sw, text, brief, images, need, message,
                                                                  saved_files=saved_files, reply_to=msg.get("reply_to"))
        sel = tb.current_selection(state, key, preserve_route=preserve_route) if back else None
        tb.save_state(state)
    if stay_trace_id:
        tracing.write_action("bridge", "bridge.stay_apply", "ok" if back else "refused",
                             None if back else "superseded", stay_trace_id)
    if back:
        if stay_trace_id:
            msg["trace_id"] = stay_trace_id
        tg.send(msg["chat_id"], conversations.stay_notice(back[1], rerun=text is not None and not images))
    return sel


def load_route_state(trace_id):
    """Read one routing snapshot for reply selection and dispatch."""
    try:
        return job_routes.load()
    except job_routes.RouteError:
        job_routes.record(None, "error", "rules_unreadable", trace_id, kind="chat")
        return None


def plan_route(state, agent, account, model, profile_id, target):
    """Keep the selected destination first and snapshot the fallback order for this message."""
    mode = job_routes.chat_mode(state)
    alias = model or chat_selection.default_model(agent)
    if target is None:
        target = job_routes.destination(agent, account, alias, registry=named_profiles.registry({}))
    ref = destinations.Ref(profile_id) if profile_id else target.ref
    ids, _ = job_routes.fallback_order(state["chain"], ref.id, mode)
    back = (f"/new {profile_id}" if profile_id else
            chat_selection.new_text(target.agent, target.account, target.alias))
    selected = job_routes.make_selection("chat", target, "selected", "selected", ordered=True, ref=ref)
    return replace(selected, mode=mode), {"mode": mode, "remaining": ids, "back": back}


def next_route(tb, plan, limit, needs, agents, trace_id):
    """Advance this message's original chain, consuming each checked ID once."""
    plan.pop("target", None)
    if not limit.get("safe_retry"):
        return "The provider did not confirm a safe retry."
    if plan["mode"] == "none":
        return "Fallback is off for this chat."
    try:
        registry = named_profiles.registry(named_profiles.load())
    except Failed:
        job_routes.record(None, "error", "profiles_unreadable", trace_id, kind="chat", mode=plan["mode"])
        return "Saved profiles are unreadable."
    for sel in job_routes.chat_candidates(plan["remaining"], registry, plan["mode"]):
        id_ = plan["remaining"].pop(0)
        if job_routes.problem(sel, agents):
            job_routes.record(sel, "skipped", job_routes.skip_code(sel, agents), trace_id)
        elif needs and not needs.issubset(tb.agent_features(sel.agent, sel.settings.effective_alias)):
            job_routes.record(sel, "skipped", "unsupported_attachment", trace_id)
        else:
            plan.update(target=id_, label=sel.label(), offer=conversations.new_id())
            return None
    tracing.write_action("bridge", "route.exhausted", "refused", "no_eligible_candidate", trace_id,
                         kind="chat", mode=plan["mode"])
    return "Global chain exhausted."


def switch_agent(tb, tg, state, key, msg, agents, turn=None, why=None, trace_id=None, *,
                 inbound: InboundText | None = None):
    """'Continue with <agent>' was tapped: new conversation with it, history as context,
    then the message the previous agent couldn't answer. A stale button (the stalled message
    was answered since, or /new reset the chat) changes nothing. why: chat_turn's automatic
    handoff (the agent's model unavailable): one plain line with the reason instead of the notice."""
    turn = turn or Turn(key)
    trace_id = trace_id or tracing.valid_trace_id(msg.get("trace_id")) or tracing.new_trace_id()

    def record(outcome, reason=None):
        tracing.write_action("bridge", "bridge.fallback", outcome, reason, trace_id, automatic=bool(why))

    chat_id, agent = msg["chat_id"], msg.get("agent") or ""
    route, selected, options = None, None, {}
    with turn.lock:
        if turn.aborted or tb.older_than_new(state, key, turn):
            record("refused", "superseded")
            return
        old = state.get(key) or {}
        stalled, current = old.get("stalled"), old.get("agent") or tb.default_agent()
        route = (stalled or {}).get("route")
        offer = msg.get("route_offer")
        if route is not None or offer is not None:
            if not route or not offer or offer != route.get("offer") or agent != route.get("target"):
                record("refused", "nothing_waiting")
                tg.send(chat_id, notice("⚠️ Button out of date"))
                return
            route = dict(route, remaining=list(route["remaining"]))
        trace_id = tracing.valid_trace_id((stalled or {}).get("trace_id")) or trace_id
        old_account = tb.chat_account(old)
        old_model = chat_selection.chat_model(old, current)
        old_profile = old.get("profile_id")
    attachment_state = stalled or {}
    needs = set(attachment_state.get("needs") or ())
    if attachment_state.get("need"):  # stalled messages from older bridges
        needs.add(attachment_state["need"])
    if route:
        skip_reason = "preflight"
        try:
            registry = named_profiles.registry(named_profiles.load())
            selected, = job_routes.chat_candidates([agent], registry, route["mode"])
            problem = job_routes.problem(selected, agents)
            if not problem and needs and not needs.issubset(
                tb.agent_features(selected.agent, selected.settings.effective_alias)
            ):
                problem = "required attachment support is unavailable"
                skip_reason = "unsupported_attachment"
            if not problem:
                options = named_profiles.route_launch(selected)
        except (Failed, ValueError) as e:
            problem = str(e)
        if problem:
            job_routes.record(selected, "skipped", skip_reason, trace_id, mode=route["mode"])
            limit = {"unavailable": problem, "safe_retry": "provider_preflight", "resets": stalled.get("resets")}
            why = f"{route['label']} isn't available ({problem})"
            note = next_route(tb, route, limit, needs, agents, trace_id)
            with turn.lock:
                if turn.aborted or (state.get(key) or {}).get("stalled") is not stalled:
                    return
                stalled["route"] = route
                tb.save_state(state)
            if route.get("target"):
                return switch_agent(tb, tg, state, key, dict(msg, agent=route["target"], route_offer=route["offer"]),
                                    agents, turn, why, trace_id, inbound=inbound)
            tb.offer_fallback(tg, msg, current, limit, (None, None), old_account, routed=route, note=note)
            return
        target = selected.destination
        agent, account = target.agent, target.account
    else:
        if agent not in agents:
            record("refused", "agent_unavailable")
            tg.send(chat_id, notice("❌ Agent unavailable", ("Agent", agent), ("Chat agents", ", ".join(agents))))
            return
        account = accounts.pick(agent, old_account)
        target = named_profiles.chat_fallback(agent, account)
    with turn.lock:
        if turn.aborted or tb.older_than_new(state, key, turn) or (state.get(key) or {}).get("stalled") is not stalled:
            record("refused", "superseded")
            return
        model = target.alias if target else None
        if target:
            account = target.account
        refused = set()
        if not route and needs:
            features = tb.agent_features(agent, model) if model else tb.agent_features(agent)
            refused = needs.difference(features)
        if stalled and not refused:
            prev = stalled.get("agent") or old.get("agent") or tb.default_agent()
            # History goes only to the same kind of account it was written on (main vs alt).
            previous = None if route else named_profiles.chat_fallback(current, old_account, old_model)
            previous_account = (job_routes.binding(current, old.get("account", old_account)) if route else
                                previous.account if previous else old_account)
            same = account == previous_account
            history = list(old.get("history") or []) if same else []
            summary = old.get("previous_summary") if same else None
            # The assembled prompt and history brief can both include quotes from the old conversation.
            last = stalled.get("message") if route and not same else stalled.get("text")
            brief = last if route and not same else stalled.get("brief")
            # The limited conversation is parked (reachable by reply); the new one keeps its title.
            if route:
                old.pop("stalled", None)  # each offer belongs to one unanswered message
                turn.committed = False
            fields = {"profile_id": target.ref.id} if route and named_profiles.is_profile(target.ref.id) else {}
            conversations.start_new(state.setdefault(key, {}), agent, account, title=old.get("title"), **fields,
                                    history=list(history), **({"model": model} if model else {}),
                                    **({"previous_summary": summary} if summary else {}))
            tb.save_state(state)
    if refused:
        record("refused", "unsupported_attachment")
        tg.send(chat_id, notice("❌ Not switched", ("Agent", agent),
                                f"{agent} can't read {' or '.join(sorted(refused))}, so it can't answer that file.",
                                f"Still chatting with {current}; the file stays in ~/files."))
        return
    if not stalled:
        record("refused", "nothing_waiting")
        tg.send(chat_id, notice("⚠️ Button out of date", "Nothing is waiting for an answer.",
                                f"Still chatting with {current}; /new <agent> switches."))
        return
    resets = stalled.get("resets")
    back = f"{prev} resets {resets}. " if resets else ""
    # The chat now runs on `account`, so going back names the old one too (else /new prev
    # would keep the fallback's account).
    back_cmd = route["back"] if route else (f"/new {old_profile}" if old_profile else
                chat_selection.new_text(prev, old_account if old_account != account else None, old_model))
    moved = None
    if route and not same:
        moved = "Earlier context stays with its original login."
    elif not same and old_account != account:
        moved = (f"{agent} uses its gateway binding." if target and account is None else
                 f"{agent} has no {old_account} account, so this runs on {account}.")
    label = target.label if target else accounts.label(agent, account)
    if turn.aborted:  # a /new came in since: don't announce a switch it already undid
        record("refused", "superseded")
        return
    record("ok")
    if route:
        reason = why or stalled["route"]["reason"]
        tg.send(chat_id, notice("🔀 Switched agent", ("Agent", label), ("Reason", reason), moved,
                                f"{back_cmd} switches back."))
    elif why:
        tg.send(chat_id, " ".join(filter(None, (f"{why}, so {agent} answers this.", moved,
                                                f"{back_cmd} switches back."))))
    else:
        tg.send(chat_id, notice("🔀 Switched agent", ("Agent", label),
                                ("Context", f"the last {len(history)} messages"), moved,
                                f"{back}{back_cmd} switches back."))
    images = stalled.get("images") or []
    trace = {"trace_id": trace_id, "entry": "telegram", "fallback": True,
             "attachments": 1 if needs or images else 0}
    turn.conv_id = (state.get(key) or {}).get("conv_id")
    prompt = with_summary(handoff_prompt(prev, history, last), summary)
    if selected:
        options.update(model=model, ordered=True)
        job_routes.record(selected, "started", trace_id=trace_id)
    elif target and (target.account is None or old_profile):
        options = {"destination": target, "model": model}
    session, reply, limit = run_with_typing(tb.run_agent, tg, agent, None, prompt, msg, turn, images, account,
                                            trace, **options)
    note = None
    if selected and not turn.aborted:
        retry = (limit or {}).get("safe_retry")
        job_routes.record(selected, "retry" if retry else trace.get("outcome") or ("error" if limit else "ok"),
                          retry or trace.get("reason"), trace_id)
        if limit is not None:
            route["reason"] = limit_note(label, limit)
            note = next_route(tb, route, limit, needs, agents, trace_id)
    conv = None

    def update(chat):
        nonlocal conv
        if limit is not None:
            if last:
                chat["stalled"] = dict(stalled, text=last, brief=brief, agent=agent, resets=limit.get("resets"))
                if route is not None:
                    chat["stalled"]["route"] = route
        else:
            if trace.get("outcome") != "error":
                chat.pop("previous_summary", None)
            if last:
                remember(chat, "user", brief or last)
            remember(chat, "assistant", reply, agent)
        conv = conversations.record(chat, tb.default_agent(), last, chat_idle.context_of(turn.metrics)
                                    if limit is None else None)
    if not tb.commit_turn(state, key, turn, agent, account, session, "handoff", update):
        return
    if route is not None and limit is not None:
        return continue_route(tb, tg, state, key, msg, agents, turn, route, agent, account, limit, note, trace_id,
                              inbound=inbound)
    ids, parts = tb.send_turn_reply(tg, msg, tb.labeled(agent, reply, account), inbound, in_reply_to=False)
    conversations.save_reply(state, key, turn.lock, tb.save_state, conv, ids, reply, parts if limit is None else None)
    if limit is None and trace.get("outcome") != "error":
        chat_idle.nudge(tg, state, key, turn, tb.save_state, chat_id, conv, trace["trace_id"])


def continue_route(tb, tg, state, key, msg, agents, turn, route, agent, account, limit, note, trace_id, *,
                   inbound: InboundText | None = None):
    if limit.get("unavailable") and route.get("target"):
        return switch_agent(tb, tg, state, key, dict(msg, agent=route["target"], route_offer=route["offer"]),
                            agents, turn, route["reason"], trace_id, inbound=inbound)
    tb.offer_fallback(tg, msg, agent, limit, (None, None), account, routed=route, note=note)
