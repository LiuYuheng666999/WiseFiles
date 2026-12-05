"""Watch opted-in folders without putting potentially slow observer startup on Qt."""
from pathlib import Path
import os
import stat
from threading import Event, Lock, Thread

from .background import _under, scope_key
from .batch import _safe_chain

_EVENTS = {"created", "deleted", "modified", "moved", "closed"}
_LIMIT = 4096


class ChangeInbox:
    def __init__(self, roots, excludes=()):
        self.roots = {scope_key(root): str(root) for root in roots}
        self.excludes = tuple(scope_key(path) for path in excludes)
        self.lock = Lock()
        self.full = set()
        self.pending = {}

    def _scope(self, path):
        key = scope_key(path)
        if any(_under(key, part) for part in self.excludes):
            return None
        return next((root for root in self.roots if _under(key, root)), None)

    def mark_full(self, roots):
        with self.lock:
            for root in roots:
                key = scope_key(root)
                if key in self.roots:
                    self.full.add(key)
                    self.pending.pop(key, None)

    def record(self, event_type, is_directory, *paths):
        if event_type not in _EVENTS or (is_directory and event_type in {"modified", "closed"}):
            return
        entries = []
        for path in paths:
            if not path:
                continue
            path = os.path.abspath(os.fsdecode(path))
            root = self._scope(path)
            if root is not None:
                entries.append((root, path))
        case_only = (event_type == "moved" and len(entries) == 2 and entries[0][1] != entries[1][1]
                     and scope_key(entries[0][1]) == scope_key(entries[1][1]))
        with self.lock:
            for root, path in entries:
                if is_directory or case_only or scope_key(path) == root:
                    self.pending.pop(root, None)
                    self.full.add(root)
                elif root not in self.full:
                    group = self.pending.setdefault(root, {})
                    group[scope_key(path)] = path
                    if len(group) > _LIMIT:
                        self.pending.pop(root)
                        self.full.add(root)

    def ready(self):
        with self.lock:
            return bool(self.full or self.pending)

    def drain(self):
        """Repair dirty roots first, retaining changes for the other roots."""
        with self.lock:
            if self.full:
                full = tuple(self.roots[key] for key in sorted(self.full))
                self.full.clear()
                return full, ()
            paths = tuple(path for entries in self.pending.values() for path in entries.values())
            self.pending.clear()
            return (), paths

    def discard_known(self):
        with self.lock:
            self.full.clear()
            self.pending.clear()


class NativeChanges:
    def __init__(self, roots, excludes=()):
        self.inbox = ChangeInbox(roots, excludes)
        self._roots = tuple(roots)
        self._observer = None
        self._expected = 0
        self._stop = Event()
        self._thread = Thread(target=self._run, name="file-category-watch", daemon=True)
        self._thread.start()

    def _run(self):
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except ImportError:
            self.inbox.mark_full(self._roots)
            return
        inbox, stop = self.inbox, self._stop

        class Handler(FileSystemEventHandler):
            def on_any_event(self, event):
                if not stop.is_set():
                    inbox.record(event.event_type, event.is_directory, event.src_path,
                                 getattr(event, "dest_path", None))

        observer = Observer()
        count = 0
        try:
            for root in self._roots:
                if stop.is_set():
                    return
                try:
                    if not stat.S_ISDIR(_safe_chain(Path(root)).st_mode):
                        continue
                    observer.schedule(Handler(), root, recursive=True)
                    count += 1
                except (OSError, ValueError, RuntimeError):
                    continue
            if count and not stop.is_set():
                try:
                    observer.start()
                except (OSError, RuntimeError):
                    pass
                else:
                    self._expected = count
                    self._observer = observer
            if stop.is_set():
                return
            # Cover the gap before listeners attached, even if startup failed.
            inbox.mark_full(self._roots)
            if self._observer is not None:
                stop.wait()
        finally:
            self._observer = None
            observer.stop()
            if observer.is_alive():
                observer.join(1)

    @property
    def healthy(self):
        observer = self._observer
        if observer is None or self._expected != len(self._roots) or not observer.is_alive():
            return False
        emitters = tuple(observer.emitters)
        return len(emitters) == self._expected and all(emitter.is_alive() for emitter in emitters)

    def stop(self):
        # Do not block the main thread on an offline share.
        self._stop.set()
