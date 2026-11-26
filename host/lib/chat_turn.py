"""The chat bridge's running turn (lib/telegram_bridge.py): lets /new on the main thread stop
the worker's provider_chat (its whole process group) and throw its result away."""

import os
import signal
import threading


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
