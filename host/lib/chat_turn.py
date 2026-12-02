"""The chat bridge's running turn (lib/telegram_bridge.py): lets /new on the main thread stop
the worker's provider_chat (its whole process group) and throw its result away; collect() waits
for its output and gives up on a killed one."""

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


class Turn:
    """The message the worker is running, so /new (main thread) can throw it away.

    lock guards chat state, shared by the main thread (/new, /agent) and the worker.
    kind is "chat" (a turn of the chat's one conversation; /new aborts it) or "task"
    (a scheduled run: never aborted). sent is the message's SQS SentTimestamp: a /new only
    aborts or drops what was sent before it (SQS doesn't keep order)."""

    def __init__(self, key=None, kind="chat", lock=None, sent=0, body=None):
        self.key, self.kind, self.sent, self.body = key, kind, sent, body
        self.lock = lock or threading.RLock()
        self.aborted = False    # /new threw it away: send nothing, save nothing
        self.committed = False  # its result is already saved: too late to abort
        self.proc = None
        self.metrics = {}       # the provider's metrics for this turn (run_agent; lib/chat_idle.py)
        self.conv_id = None     # the conversation it runs in: RA_CONV_ID (agent-dev's job origin)
        self._plock = threading.Lock()

    def started(self, proc):
        with self._plock:
            self.proc = proc
            aborted = self.aborted
        if aborted:
            kill_group(proc)

    def abort(self):
        with self._plock:
            self.aborted = True
            proc = self.proc
        if proc is not None:
            kill_group(proc)


def collect(p, text, turn=None, timeout=30 * 60, kill_wait=10):
    """p.communicate(text) that also gives up on a killed turn: after `timeout` s (kills the
    group) or turn.abort(), it waits at most `kill_wait` s for the output pipes to close. A
    descendant that left the process group (setsid) could otherwise hold them open and stall
    the single worker. -> (stdout, stderr, timed_out)."""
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
