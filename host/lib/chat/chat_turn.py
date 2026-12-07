"""The chat bridge's running turns (lib/chat/telegram_bridge.py): lets /new on the main thread stop
a worker's provider_chat (its whole process group) and throw its result away; collect() waits
for its output and gives up on a killed one. Each worker thread knows its turn (current_turn()),
so calls that don't pass it along (unattended turns) still trace its queue wait."""

import os
import signal
import subprocess
import threading
import time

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


def collect(p, text, turn=None, timeout=30 * 60, kill_wait=10):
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


def run_with_typing(run_agent, tg, agent, session, text, msg, turn=None, images=(), account=None, trace=None, model=None, **options):
    """run_agent with a typing indicator. model: the conversation's (chat_selection.chat_model)."""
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



def execute_provider(tb, agent, session, text, chat_id, user_id, turn, images, account, trace_id, task_kind=None,
                     conv_id=None, model=None, execution=None, ordered=False):
    """Run one provider process with options scoped to that invocation."""
    extra = dict(RA_INSTRUCTIONS=tb.instructions(agent), RA_AGENT=agent, RA_TRACE_ID=trace_id,
                 RA_CHAT_ID=str(chat_id or ""), RA_USER_ID=str(user_id or ""), RA_IMAGES="\n".join(images),
                 RA_TASK_KIND=task_kind or None, RA_CONV_ID=conv_id or None, RA_MODEL=model or None,
                 RA_ORDERED_ROUTE="1" if ordered else None)
    effective = execution["effective"] if execution else {}
    if execution:
        extra.update(RA_ATTEMPT_ID=execution["attempt_id"],
                     RA_REASONING_EFFORT=effective.get("launch_reasoning_effort"))
    down = tb.gpu_wake.before_turn(tb.RA_ROOT, agent, tb.TG, chat_id, trace_id, extra)
    if down:
        if execution:
            execution.clear()
        if ordered:
            return tb.unavailable_before_dispatch(agent, down, ordered), "error", "unavailable", ""
        return (None, f"{agent} error: {agent} isn't available: {down}", {"resets": None, "unavailable": down}), \
            "error", "unavailable", ""
    try:
        p = tb.accounts.start_chat(agent, account or tb.accounts.DEFAULT, session, extra, tb.RA_ROOT, errors="replace")
    except (ValueError, OSError) as e:
        return (None, f"{agent} couldn't start: {e}", None), "error", "start_failed", ""
    if turn:
        turn.started(p)
    timeout = effective.get("bridge_timeout_seconds", tb.RUN_TIMEOUT)
    out, err, timed_out = tb.collect(p, tb.with_now(text, chat_id), turn, timeout, tb.KILL_WAIT)
    if turn and turn.aborted:
        return (None, "", None), "aborted", turn.abort_reason, out
    if timed_out:
        duration = f"{timeout // 60} min" if timeout >= 60 and timeout % 60 == 0 else f"{timeout:g} s"
        return (None, f"{agent} took longer than {duration} and was stopped.", None), "error", "timeout", out
    result = tb.parse_reply(agent, p.returncode, out, err)
    return (result, *tb.tracing.reply_outcome(out, result[2] is not None), out)
