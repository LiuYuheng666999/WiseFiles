"""Per-user settings, favorites, recent locations and logical multi-tags."""

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from .background_scope import ALL_FIXED, CUSTOM, EXPANDED
from .search_presets import presets


def data_directory():
    override = os.environ.get("WISEFILES_HOME")
    if override:
        return Path(override).expanduser()
    return Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share") / "WiseFiles"


def path_key(path):
    return os.path.normcase(os.path.abspath(os.fspath(path)))


class State:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.file = self.directory / "settings.json"
        self.settings = {"favorites": [], "recent": [], "roots": [], "exclude": [],
                         "rules": {}, "dark": True, "dual": True, "verify": False,
                         "photo_root": "", "photo_translate": False, "search_presets": [],
                         "background_enabled": False, "background_roots": [],
                         "background_scope": ALL_FIXED, "background_exclude": [],
                         "background_volumes": {},
                         "background_battery_pause": False, "people_enabled": False}
        try:
            loaded = json.loads(self.file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.settings.update({k:v for k,v in loaded.items() if k in self.settings and type(v) == type(self.settings[k])})
                if loaded.get("background_scope") not in (ALL_FIXED, CUSTOM, EXPANDED):
                    # Preserve the old explicit directory list on upgrade.
                    old_roots = self.settings["background_roots"]
                    if any(isinstance(path, str) and Path(path).is_absolute() for path in old_roots):
                        self.settings["background_scope"] = CUSTOM
                    elif loaded.get("background_enabled") is True:
                        # A previous ON + empty list did not scan anything.
                        # Never start a new machine-wide scan without a fresh toggle.
                        self.settings["background_enabled"] = False
        except (OSError, ValueError):
            pass
        self.settings["search_presets"] = presets(self.settings["search_presets"])
        self.tag_db = self.directory / "labels.sqlite3"
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS labels(path TEXT, label TEXT COLLATE NOCASE,PRIMARY KEY(path,label))")
            db.execute("CREATE INDEX IF NOT EXISTS labels_by_name ON labels(label,path)")

    def save(self):
        # Atomic even if interrupted during writing; file closed before Windows replace.
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", dir=self.directory, encoding="utf-8", delete=False) as f:
                temporary = Path(f.name)
                json.dump(self.settings, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, self.file)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.tag_db)
        try:
            with db:
                yield db
        finally:
            db.close()

    def remember(self, key, path, limit=30):
        new = os.fspath(path)
        paths = [x for x in self.settings[key] if isinstance(x, str) and path_key(x) != path_key(new)]
        self.settings[key] = [new, *paths][:limit]
        self.save()

    def tags(self, path):
        with self.connect() as db:
            return [row[0] for row in db.execute("SELECT label FROM labels WHERE path=? ORDER BY label", (path_key(path),))]

    def set_tags(self, paths, tags):
        normalized = list(dict.fromkeys(t.strip() for t in tags if t.strip()))
        if len(normalized) > 30 or any(len(t) > 48 for t in normalized):
            raise ValueError("每个文件最多 30 个标签，每个标签最多 48 个字符。")
        with self.connect() as db:
            for path in paths:
                key = path_key(path)
                db.execute("DELETE FROM labels WHERE path=?", (key,))
                db.executemany("INSERT OR IGNORE INTO labels VALUES (?,?)", ((key,t) for t in normalized))

    def tagged(self, tag):
        with self.connect() as db:
            return [row[0] for row in db.execute("SELECT path FROM labels WHERE label=? ORDER BY path LIMIT 1000", (tag,))]
