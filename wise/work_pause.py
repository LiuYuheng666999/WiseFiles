"""In-memory cooperative pause. A stop wakes the worker and cannot be undone."""
from threading import Condition


class WorkPause:
    def __init__(self, on_pause=None):
        self._change = Condition()
        self._paused = False
        self._stopped = False
        self._on_pause = on_pause

    def is_set(self):
        with self._change:
            return self._stopped

    def set(self):
        with self._change:
            self._stopped = True
            self._paused = False
            self._change.notify_all()

    @property
    def paused(self):
        with self._change:
            return self._paused

    def set_paused(self, value):
        with self._change:
            if self._stopped:
                return False
            self._paused = bool(value)
            self._change.notify_all()
            return True

    def checkpoint(self):
        """Worker-only: await resume or stop, then report whether stopped."""
        with self._change:
            if self._paused:
                if self._on_pause is not None:
                    self._on_pause()  # UI receives this via a queued signal.
                self._change.wait_for(lambda: not self._paused or self._stopped)
            return self._stopped


def stop_only(token):
    """Return the same stop check, but without waiting inside a file transaction."""
    return token.is_set if isinstance(token, WorkPause) else token
