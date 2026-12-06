"""Local virtual categories. Originals are never changed or moved."""
from contextlib import closing
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
from uuid import uuid4

from PIL import Image, UnidentifiedImageError

from . import photos
from .batch import _safe_chain
from .disk import ScanCancelled, _Issues, _SYSTEM, _SYSTEM_NAMES, _check, _walk, category_for

SCENES = (
    ("自然风景", "A landscape photo of mountains, forests, beaches, rivers or the sky"),
    ("人物合照", "A portrait or group photo with one or more people as the main subject"),
    ("动物宠物", "A photo of a pet, a wild animal or a bird as the main subject"),
    ("美食饮品", "A photo of a meal, dessert, groceries or beverages"),
    ("建筑街景", "A street scene with buildings, landmarks or city architecture"),
    ("交通出行", "A photo mainly showing a car, train, airplane, bicycle or boat"),
    ("截图文档", "A digital screenshot, document, receipt or slide primarily showing text"),
    ("活动运动", "A photo of a sports match, exercise, performance or public event"),
)
TAG_PROMPTS = (
    ("户外", "An outdoor photograph taken outside, in open air"),
    ("室内", "A photograph taken indoors inside a room"),
    ("多人", "A group photo of several people together"),
    ("自拍", "A selfie portrait photo taken with the front camera at arm's length"),
    ("猫", "A photograph mainly showing a cat"),
    ("狗", "A photograph mainly showing a dog"),
    ("雪山", "A photo of snow-covered mountains outdoors"),
    ("海滩", "A photograph of a sandy seaside beach with ocean waves"),
    ("日落", "A photo of a colorful sunset at dusk"),
    ("运动场", "A photo of a sports field, stadium or outdoor athletics track"),
    ("截图", "A digital screenshot of a phone screen or computer application"),
    ("文字文档", "An image of a text-heavy printed page or scanned document"),
)
_TAG_VERSION = photos._CACHE_VERSION + "/tags-v1"

PENDING = "待分析"
UNSURE = "待确认"
UNREADABLE = "不支持或无法读取"
# This keys tentative labels, not the generic photo embedding cache.
_VISUAL_VERSION = f"{photos._CACHE_VERSION}/scenes-v1"
_BATCH = 256


@dataclass
class ScanReport:
    files: int = 0
    updated: int = 0
    photos: int = 0
    skipped: int = 0
    cancelled: bool = False
    photo_error: str = ""
    deleted: int = 0
    retry_paths: tuple[str, ...] = ()
    index_complete: bool = False
    needs_full: bool = False
    photo_deferred: bool = False
    volume_changed: bool = False


class _VolumeChanged(Exception):
    pass


def scope_key(path):
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _under(key, parent):
    try:
        return os.path.commonpath((key, parent)) == parent
    except ValueError:
        return False


def validate_scope(path, existing, data_home):
    if not path or not Path(path).is_absolute():
        raise ValueError("请选择一个绝对目录。")
    resolved = Path(os.path.abspath(path))
    if not stat.S_ISDIR(_safe_chain(resolved).st_mode):
        raise ValueError("只能添加真实的文件夹。")
    key = scope_key(resolved)
    if _under(key, scope_key(data_home)):
        raise ValueError("应用的数据文件夹不能用作分类范围。")
    if any(_under(key, other) or _under(other, key) for other in map(scope_key, existing)):
        raise ValueError("已选目录不能互相包含。")
    return str(resolved)


def _connect(path):
    db = sqlite3.connect(path)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS entries(
              root TEXT NOT NULL, path TEXT NOT NULL, stamp TEXT NOT NULL,
              kind TEXT NOT NULL, size INTEGER NOT NULL, mtime REAL NOT NULL,
              image INTEGER NOT NULL, visual TEXT, model TEXT, seen TEXT NOT NULL,
              PRIMARY KEY(root,path));
            CREATE INDEX IF NOT EXISTS entry_kind ON entries(root,kind,mtime);
            CREATE INDEX IF NOT EXISTS entry_visual ON entries(root,image,visual,mtime);
            CREATE INDEX IF NOT EXISTS entry_seen ON entries(root,seen);
            CREATE TABLE IF NOT EXISTS photo_overrides(
              root TEXT NOT NULL, path TEXT NOT NULL, stamp TEXT NOT NULL, label TEXT NOT NULL,
              PRIMARY KEY(root,path));
            CREATE TABLE IF NOT EXISTS photo_auto_tags(
              root TEXT NOT NULL, path TEXT NOT NULL, stamp TEXT NOT NULL,
              version TEXT NOT NULL, tags TEXT NOT NULL, PRIMARY KEY(root,path));
            CREATE TABLE IF NOT EXISTS photo_manual_tags(
              root TEXT NOT NULL, path TEXT NOT NULL, stamp TEXT NOT NULL,
              tags TEXT NOT NULL, PRIMARY KEY(root,path));
            CREATE TABLE IF NOT EXISTS photo_manual_content(
              root TEXT NOT NULL, identity TEXT NOT NULL, digest TEXT NOT NULL,
              label TEXT, tags TEXT, PRIMARY KEY(root,identity,digest));
            CREATE TRIGGER IF NOT EXISTS photo_auto_delete_v2 AFTER DELETE ON entries BEGIN
              DELETE FROM photo_auto_tags WHERE root=OLD.root AND path=OLD.path;
            END;
            CREATE TRIGGER IF NOT EXISTS photo_auto_replace_v2 AFTER UPDATE OF stamp,image ON entries
              WHEN NEW.stamp != OLD.stamp OR NEW.image < 1 BEGIN
              DELETE FROM photo_auto_tags WHERE root=OLD.root AND path=OLD.path;
            END;
        """)
        for trigger in ("photo_tag_delete", "photo_tag_replace"):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?", (trigger,)).fetchone():
                db.execute(f"DROP TRIGGER {trigger}")
        return db
    except BaseException:
        db.close()
        raise


class _ScanIssues(_Issues):
    incomplete = False

    def add(self, path, reason):
        self.incomplete |= isinstance(reason, OSError)
        super().add(path, reason)


def best_scene(vector, prototypes):
    ranked = sorted(((photos._dot(vector, prototype), label) for label, prototype in prototypes), reverse=True)
    if len(ranked) < 2 or not all(math.isfinite(score) for score, _ in ranked):
        return UNSURE
    (score, label), (next_score, _) = ranked[:2]
    # Leave ambiguous guesses out of the named groups. Scores aren't probabilities.
    if score < 0.10 or score - next_score < 0.025:
        return UNSURE
    return label


_SCENE_TAGS = {
    "自然风景": {"户外", "雪山", "海滩", "日落"},
    "人物合照": {"户外", "室内", "多人", "自拍"},
    "动物宠物": {"户外", "室内", "猫", "狗"},
    "美食饮品": {"户外", "室内"},
    "建筑街景": {"户外", "室内", "日落"},
    "交通出行": {"户外", "室内"},
    "截图文档": {"截图", "文字文档"},
    "活动运动": {"户外", "室内", "多人", "运动场"},
}


def guess_tags(vector, prototypes, context):
    allowed = _SCENE_TAGS.get(context)
    if not allowed:
        return []
    scores = {name: photos._dot(vector, ref) for name, ref in prototypes if name in allowed}
    if not scores or not all(map(math.isfinite, scores.values())):
        return [context]
    floor = max(.19, max(scores.values()) - .07)
    # Inconsistent context or subject labels require a clear winner.
    for a, b in (("户外", "室内"), ("猫", "狗"), ("多人", "自拍"), ("雪山", "海滩")):
        if a in scores and b in scores:
            x, y = scores[a], scores[b]
            if abs(x - y) < .035:
                scores.pop(a)
                scores.pop(b)
            else:
                scores.pop(b if x > y else a)
    ranked = sorted(scores.items(), key=lambda entry: (-entry[1], entry[0]))
    return [context] + [name for name, score in ranked if score >= floor]


_UPSERT = """INSERT INTO entries VALUES (?,?,?,?,?,?,?,NULL,NULL,?)
  ON CONFLICT(root,path) DO UPDATE SET
    visual=CASE WHEN entries.stamp=excluded.stamp AND excluded.image=1 THEN entries.visual END,
    model=CASE WHEN entries.stamp=excluded.stamp AND excluded.image=1 THEN entries.model END,
    stamp=excluded.stamp,kind=excluded.kind,size=excluded.size,mtime=excluded.mtime,
    image=excluded.image,seen=excluded.seen
  WHERE entries.stamp IS NOT excluded.stamp OR entries.kind IS NOT excluded.kind
     OR entries.image IS NOT excluded.image"""


def _file_row(key, path, info, rules, mark):
    suffix = os.path.splitext(path)[1].casefold()
    known = category_for(path)
    kind = category_for(path, rules) if rules else known
    image = 1 if suffix in photos._FORMAT else 2 if known == "图片" else 0
    stamp = photos._signature(info)
    if image:
        try:
            stamp = photos.photo_stamp(path, info)
        except (OSError, ValueError):
            image = 2
            stamp = "unreadable:" + stamp
    return key, path, stamp, kind, info.st_size, info.st_mtime, image, mark


def _manual_identity(stamp):
    return ":".join(stamp.split(":", 3)[1:3])


def _manual_fingerprint(path, stamp, info=None):
    current, digest = photos.photo_stamp(path, info, fingerprint=True)
    if current != stamp:
        raise OSError("人工标记所对应的照片已变化")
    return _manual_identity(stamp), digest


def _restore_manual_photos(db, rows):
    for root, path, stamp, _, _, _, image, _ in rows:
        if not image or not stamp.startswith("v2:"):
            continue
        identity = _manual_identity(stamp)
        bindings = db.execute("""SELECT digest,label,tags FROM photo_manual_content
            WHERE root=? AND identity=? AND
            ((label IS NOT NULL AND NOT EXISTS
                   (SELECT 1 FROM photo_overrides WHERE root=? AND path=? AND stamp=?))
             OR (tags IS NOT NULL AND NOT EXISTS
                   (SELECT 1 FROM photo_manual_tags WHERE root=? AND path=? AND stamp=?)))""",
            (root, identity, root, path, stamp, root, path, stamp)).fetchall()
        if not bindings:
            continue
        try:
            _, digest = _manual_fingerprint(path, stamp)
        except (OSError, ValueError):
            continue
        for expected, label, tags in bindings:
            if expected != digest:
                continue
            if label is not None:
                db.execute("INSERT OR REPLACE INTO photo_overrides VALUES(?,?,?,?)", (root, path, stamp, label))
            if tags is not None:
                db.execute("INSERT OR REPLACE INTO photo_manual_tags VALUES(?,?,?,?)", (root, path, stamp, tags))


def _save_manual_content(db, root, identity, digest, *, field, value):
    if field == "label":
        db.execute("""INSERT INTO photo_manual_content(root,identity,digest,label) VALUES(?,?,?,?)
            ON CONFLICT(root,identity,digest) DO UPDATE SET label=excluded.label""", (root, identity, digest, value))
    else:
        db.execute("""INSERT INTO photo_manual_content(root,identity,digest,tags) VALUES(?,?,?,?)
            ON CONFLICT(root,identity,digest) DO UPDATE SET tags=excluded.tags""", (root, identity, digest, value))
    db.execute("DELETE FROM photo_manual_content WHERE root=? AND identity=? AND digest=? AND label IS NULL AND tags IS NULL",
               (root, identity, digest))



def _index_root(db, root, rules, excludes, cancel, report, progress, verify):
    key = scope_key(root)
    mark = uuid4().hex
    issues = _ScanIssues()
    rows = []

    def flush():
        if rows:
            _check(cancel)
            verify(root)
            with db:
                db.executemany("INSERT OR IGNORE INTO current_paths VALUES (?)", ((row[1],) for row in rows))
                changed = db.executemany(_UPSERT, rows).rowcount
                _restore_manual_photos(db, rows)
            report.updated += changed
            rows.clear()
            progress(f"正在核对文件变化 · 已更新 {report.updated:,} 项")
            if changed:
                cancel.wait(.02)

    walk = None
    try:
        verify(root)
        root_stat = _safe_chain(Path(root))
        if not stat.S_ISDIR(root_stat.st_mode):
            raise NotADirectoryError(root)
        with db:
            db.execute("CREATE TEMP TABLE IF NOT EXISTS current_paths(path TEXT PRIMARY KEY) WITHOUT ROWID")
            db.execute("DELETE FROM current_paths")
        walk = _walk(root, root_stat, cancel=cancel, issues=issues,
                     skip=lambda p: scope_key(p) in excludes,
                     device_only=root_stat.st_dev, before_directory=verify)
        for event, path, info, _ in walk:
            if event != "file":
                continue
            try:
                path.encode("utf-8")
            except UnicodeError:
                report.skipped += 1
                continue
            rows.append(_file_row(key, path, info, rules, mark))
            report.files += 1
            if len(rows) == _BATCH:
                flush()
        flush()
        _check(cancel)
        verify(root)
        if not issues.incomplete:
            with db:
                report.deleted += db.execute(
                    """DELETE FROM entries WHERE root=? AND NOT EXISTS
                       (SELECT 1 FROM current_paths WHERE current_paths.path=entries.path)""",
                    (key,),
                ).rowcount
    except (OSError, ValueError) as exc:
        issues.add(root, exc)
    finally:
        if walk is not None:
            walk.close()
        report.skipped += issues.count


def _regular_info(path, root):
    # Shared rule with the initial walk: do not open links/reparse points or
    # enter system folders. Scope and excludes are checked by the caller first.
    relative = Path(path).relative_to(root)
    if any(part.casefold() in _SYSTEM_NAMES for part in relative.parts):
        raise ValueError("跳过系统项目")
    info = _safe_chain(Path(path))
    if getattr(info, "st_file_attributes", 0) & _SYSTEM:
        raise ValueError("跳过系统项目")
    if os.name == "nt":
        # Windows system attributes may be present on ancestors whose names
        # aren't among the known system directory names.
        for parent in Path(path).parents:
            if scope_key(parent) == scope_key(root):
                break
            if getattr(parent.lstat(), "st_file_attributes", 0) & _SYSTEM:
                raise ValueError("跳过系统项目")
    return info


def _root_available(root):
    try:
        return stat.S_ISDIR(_safe_chain(root).st_mode)
    except (OSError, ValueError):
        return False


def _has_descendants(db, root_key, path):
    boundary = path.rstrip(os.sep) + os.sep
    next_prefix = boundary[:-1] + chr(ord(os.sep) + 1)
    return db.execute(
        "SELECT 1 FROM entries WHERE root=? AND path>=? AND path<? LIMIT 1",
        (root_key, boundary, next_prefix),
    ).fetchone() is not None


def _index_changes(db, roots, changes, rules, excludes, cancel, report, progress, retry, verify):
    mark = uuid4().hex
    seen = set()
    rows, removals = [], []
    by_key = {scope_key(root): Path(os.path.abspath(root)) for root in roots}

    def flush():
        if rows or removals:
            _check(cancel)
            for key in {row[0] for row in rows} | {item[0] for item in removals}:
                verify(by_key[key])
            with db:
                updated = db.executemany(_UPSERT, rows).rowcount
                _restore_manual_photos(db, rows)
                deleted = 0
                if removals:
                    deleted = db.executemany(
                        "DELETE FROM entries WHERE root=? AND path=?", removals).rowcount
            report.files += len(rows)
            report.updated += updated
            report.deleted += deleted
            rows.clear()
            removals.clear()
            if updated or deleted:
                progress(f"正在更新分类 · 已更新 {report.updated:,} 项")
            _check(cancel)

    if isinstance(changes, (str, os.PathLike)):
        changes = (changes,)
    for raw in changes:
        _check(cancel)
        try:
            if not Path(raw).is_absolute():
                raise ValueError("事件必须使用绝对路径")
            name = os.path.abspath(raw)
            name.encode("utf-8")
            if "\x00" in name:
                raise ValueError("路径包含无效字符")
        except (TypeError, ValueError):
            report.skipped += 1
            continue
        if name in seen:
            continue
        seen.add(name)
        key = scope_key(name)
        root_key = next((base for base in by_key if _under(key, base)), None)
        if root_key is None:
            report.skipped += 1
            continue
        if key == root_key:
            report.needs_full = True
            continue
        if any(_under(key, excluded) for excluded in excludes):
            removals.append((root_key, name))
        else:
            root = by_key[root_key]
            verify(root)
            try:
                info = _regular_info(name, root)
            except (FileNotFoundError, NotADirectoryError):
                # A missing leaf is deletion only if the selected root itself
                # is still reachable; loss of a drive/SMB share is not deletion.
                if not _root_available(root):
                    report.skipped += 1
                    retry.add(name)
                    continue
                report.needs_full |= _has_descendants(db, root_key, name)
                removals.append((root_key, name))
            except ValueError:
                report.skipped += 1
                if not _root_available(root):
                    retry.add(name)
                    continue
                report.needs_full |= _has_descendants(db, root_key, name)
                removals.append((root_key, name))
            except OSError:
                report.skipped += 1
                retry.add(name)
            else:
                if stat.S_ISREG(info.st_mode):
                    report.needs_full |= _has_descendants(db, root_key, name)
                    rows.append(_file_row(root_key, name, info, rules, mark))
                elif stat.S_ISDIR(info.st_mode):
                    report.needs_full = True
                    removals.append((root_key, name))
                else:
                    report.skipped += 1
                    report.needs_full |= _has_descendants(db, root_key, name)
                    removals.append((root_key, name))
        if len(rows) + len(removals) >= _BATCH:
            flush()
    flush()


def _classify_images(db, cache_path, roots, excludes, encoder, cancel, report, progress, retry,
                     allow_photos, verify):
    by_key = {scope_key(root): Path(os.path.abspath(root)) for root in roots}
    keys = tuple(by_key)
    marks = ",".join("?" for _ in keys)
    args = (*keys, _VISUAL_VERSION, _TAG_VERSION)
    privacy = _exclude_filter(db, excludes)
    sql = f"""SELECT e.root,e.path,e.stamp,e.visual,e.model FROM entries e
          WHERE e.root IN ({marks}) AND e.image=1 AND (
            e.visual IS NULL OR e.model IS NULL OR e.model!=? OR NOT EXISTS (
              SELECT 1 FROM photo_auto_tags t WHERE t.root=e.root AND t.path=e.path
                AND t.stamp=e.stamp AND t.version=?))
          {privacy} AND (e.root,e.path)>(?,?) ORDER BY e.root,e.path LIMIT 8"""
    first = db.execute(sql, (*args, "", "")).fetchall()
    if not first:
        return

    def allowed():
        if allow_photos():
            return True
        report.photo_deferred = True
        return False

    if not allowed():
        return
    if encoder is None:
        report.photo_error = "未安装本地照片模型"
        return

    # Use exactly the same embedding cache as natural language search.
    with photos.encoder_session(encoder, cancel), closing(photos.connect_vectors(cache_path)) as photo_db:
        prototypes = []
        for label, prompt in SCENES:
            _check(cancel)
            if not allowed():
                return
            prototypes.append((label, encoder.query(prompt)))
        tag_prototypes = []
        for label, prompt in TAG_PROMPTS:
            _check(cancel)
            if not allowed():
                return
            tag_prototypes.append((label, encoder.query(prompt)))
        rows = first
        while rows:
            _check(cancel)
            if not allowed():
                return
            updates, new, payloads, tag_rows = [], [], [], []

            def result(root, name, stamp, visual, model, vector=None):
                category = (visual if visual is not None and model == _VISUAL_VERSION else
                            UNREADABLE if vector is None else best_scene(vector, prototypes))
                if visual != category or model != _VISUAL_VERSION:
                    updates.append((category, _VISUAL_VERSION, root, name, stamp))
                tags = guess_tags(vector, tag_prototypes, category) if vector is not None else []
                tag_rows.append((root, name, stamp, _TAG_VERSION, json.dumps(tags, ensure_ascii=False)))

            for root, name, stamp, visual, model in rows:
                _check(cancel)
                path = Path(name)
                if not path.is_absolute():
                    report.skipped += 1
                    continue
                key = scope_key(path)
                if key == root or not _under(key, root) or any(_under(key, x) for x in excludes):
                    report.skipped += 1
                    continue
                verify(by_key[root])
                try:
                    current = _regular_info(path, by_key[root])
                    if not stat.S_ISREG(current.st_mode) or photos.photo_stamp(path, current) != stamp:
                        report.skipped += 1
                        retry.add(name)
                        continue
                except (OSError, ValueError):
                    report.skipped += 1
                    retry.add(name)
                    continue
                if visual == UNREADABLE and model == _VISUAL_VERSION:
                    result(root, name, stamp, visual, model)
                    continue
                cached = photo_db.execute(
                    "SELECT vector FROM photo_vectors WHERE model=? AND path=? AND signature=?",
                    (photos._CACHE_VERSION, name, stamp),
                ).fetchone()
                if cached and isinstance(cached[0], bytes) and len(cached[0]) == photos._VECTOR.size:
                    vector = photos._VECTOR.unpack(cached[0])
                    if all(map(math.isfinite, vector)):
                        result(root, name, stamp, visual, model, vector)
                        continue
                try:
                    payloads.append(photos._photo_bytes(path, stamp))
                except (UnidentifiedImageError, ValueError, Image.DecompressionBombError):
                    result(root, name, stamp, visual, model)
                    continue
                except OSError as exc:
                    # Common decode failures are OSError without an errno.
                    # Changed, withdrawn or temporarily busy files stay pending.
                    try:
                        current = _regular_info(path, by_key[root])
                        same = stat.S_ISREG(current.st_mode) and photos.photo_stamp(path, current) == stamp
                    except (OSError, ValueError):
                        same = False
                    if same and exc.errno is None:
                        result(root, name, stamp, visual, model)
                    else:
                        report.skipped += 1
                        retry.add(name)
                    continue
                new.append((root, name, stamp, visual, model))

            if new:
                _check(cancel)
                if not allowed():
                    return
                for root in {row[0] for row in new}:
                    verify(by_key[root])
                vectors = encoder.images(payloads)
                _check(cancel)
                for root in {row[0] for row in new}:
                    verify(by_key[root])
                with photo_db:
                    for (root, name, stamp, visual, model), vector in zip(new, vectors, strict=True):
                        photo_db.execute("INSERT OR REPLACE INTO photo_vectors VALUES (?,?,?,?)",
                                         (photos._CACHE_VERSION, name, stamp, photos._VECTOR.pack(*vector)))
                        result(root, name, stamp, visual, model, vector)
            _check(cancel)
            for root in {row[0] for row in tag_rows}:
                verify(by_key[root])
            with db:
                db.executemany("UPDATE entries SET visual=?,model=? WHERE root=? AND path=? AND stamp=?", updates)
                db.executemany("""INSERT OR REPLACE INTO photo_auto_tags
                    SELECT ?,?,?,?,? WHERE EXISTS (SELECT 1 FROM entries WHERE root=? AND path=? AND stamp=?)
                    """, (row + row[:3] for row in tag_rows))
            report.photos += len(tag_rows)
            progress(f"正在本地分析照片 · 本轮已处理 {report.photos:,} 张")
            if cancel.wait(.20):
                break
            rows = db.execute(sql, (*args, *rows[-1][:2])).fetchall()


def run_classification(catalog, cache, roots, excludes, rules, encoder, *, cancel,
                       progress=lambda _: None, changes=None, allow_photos=lambda: True,
                       expected_volumes=None, identify_volume=None):
    """Full metadata scan when changes is None, else exact paths (empty = photo backlog only)."""
    report = ScanReport()
    retry = set()
    if not roots or cancel.is_set():
        report.cancelled = cancel.is_set()
        return report
    excludes = {scope_key(path) for path in excludes}
    chosen = tuple(root for root in roots if not any(_under(scope_key(root), x) for x in excludes))
    if not chosen:
        report.index_complete = True
        return report
    # The UI supplies a pinned GUID for each selected Windows root. On other
    # platforms (and existing non-UI callers) classification remains read-only.
    def verify(path):
        _check(cancel)
        if expected_volumes is None:
            return
        key = Path(path).anchor.casefold()
        expected = expected_volumes.get(key)
        if not expected or identify_volume(path) != expected:
            raise _VolumeChanged(path)

    with closing(_connect(catalog)) as db:
        db.set_progress_handler(lambda: int(cancel.is_set()), 10000)
        try:
            if changes is None:
                for root in chosen:
                    _check(cancel)
                    _index_root(db, root, rules, excludes, cancel, report, progress, verify)
            else:
                _index_changes(db, chosen, changes, rules, excludes, cancel, report, progress, retry, verify)
            report.index_complete = True
            _check(cancel)
            if not report.needs_full and (not changes or report.updated):
                try:
                    _classify_images(db, cache, chosen, excludes, encoder, cancel, report,
                                     progress, retry, allow_photos, verify)
                except (RuntimeError, FileNotFoundError, PermissionError) as exc:
                    report.photo_error = str(exc)
        except _VolumeChanged:
            report.volume_changed = report.cancelled = True
        except ScanCancelled:
            report.cancelled = True
        except sqlite3.OperationalError:
            if not cancel.is_set():
                raise
            report.cancelled = True
    report.cancelled |= cancel.is_set()
    report.retry_paths = tuple(sorted(retry))
    return report


def correct_photo_group(catalog, roots, selection, label, *, excludes=()):
    """Only update virtual labels for the unchanged photos the user selected."""
    allowed = {title for title, _ in SCENES} | {UNSURE}
    if label is not None and label not in allowed:
        raise ValueError("不支持的照片分组。")
    unique = list(dict.fromkeys((row["path"], row["stamp"]) for row in selection))
    if not 1 <= len(unique) <= 50:
        raise ValueError("每次请选择 1–50 张照片。")
    keys = {scope_key(root): Path(root) for root in roots}
    blocked = tuple(map(scope_key, excludes))
    updates = []
    for name, stamp in unique:
        key = scope_key(name)
        root = next((candidate for candidate in keys if key != candidate and _under(key, candidate)), None)
        if root is None or any(_under(key, parent) for parent in blocked):
            continue
        try:
            info = _regular_info(name, keys[root])
            identity, digest = _manual_fingerprint(name, stamp, info)
        except (OSError, ValueError):
            continue
        updates.append((root, name, stamp, identity, digest))
    changed = 0
    with closing(_connect(catalog)) as db, db:
        for root, path, stamp, identity, digest in updates:
            row = db.execute("SELECT 1 FROM entries WHERE root=? AND path=? AND stamp=? AND image>0",
                             (root, path, stamp)).fetchone()
            if not row:
                continue
            if label is None:
                db.execute("DELETE FROM photo_overrides WHERE root=? AND path=?", (root, path))
            else:
                db.execute("""INSERT INTO photo_overrides VALUES (?,?,?,?)
                            ON CONFLICT(root,path) DO UPDATE SET stamp=excluded.stamp,label=excluded.label""",
                           (root, path, stamp, label))
            _save_manual_content(db, root, identity, digest, field="label", value=label)
            changed += 1
    return changed, len(unique) - changed


def verify_recycle_entry(path, info, stamp):
    """Reject a stale classification row before the file operation runs."""
    if Path(path).suffix.casefold() in photos._FORMAT:
        current = photos.photo_stamp(path, info)
    else:
        current = photos._signature(info)
    if not stat.S_ISREG(info.st_mode) or current != stamp:
        raise ValueError(f"文件自分类后已变化，请刷新或重新检查：{path}")


def forget_recycled_entries(catalog, rows):
    with closing(_connect(catalog)) as db, db:
        db.executemany("DELETE FROM entries WHERE root=? AND path=? AND stamp=?",
                       ((row["root"], row["path"], row["stamp"]) for row in rows))


def _exclude_filter(db, excludes):
    if not excludes:
        return ""
    blocked = frozenset(map(scope_key, excludes))
    # Match complete path components, not merely matching folder-name starts.
    # Normalize once per SQLite row and compare the precomputed boundaries.
    prefixes = tuple(parent if parent.endswith(os.sep) else parent + os.sep for parent in blocked)

    def allowed(path):
        try:
            key = scope_key(path)
            return key not in blocked and not key.startswith(prefixes)
        except (TypeError, ValueError):
            return False

    db.create_function("scope_visible", 1, allowed, deterministic=True)
    return " AND scope_visible(e.path)"


def overview(catalog, roots, *, mode="files", group=None, limit=300, offset=0, oldest_first=False, excludes=()):
    if mode not in {"photos", "files"} or not 1 <= limit <= 1000 or offset < 0:
        raise ValueError("不支持此分类视图。")
    if not roots or not Path(catalog).is_file():
        return [], []
    keys = tuple(map(scope_key, roots))
    marks = ",".join("?" for _ in keys)
    visual = "CASE WHEN e.image=2 THEN '不支持或无法读取' ELSE COALESCE(e.visual,'待分析') END"
    where = f"e.root IN ({marks})" + (" AND e.image>0" if mode == "photos" else "")
    uri = Path(catalog).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=.25)) as db:
        where += _exclude_filter(db, excludes)
        manual = (mode == "photos" and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='photo_overrides'"
        ).fetchone())
        source = "entries e"
        column = visual if mode == "photos" else "e.kind"
        flag = "0"
        if manual:
            source += " LEFT JOIN photo_overrides o ON e.root=o.root AND e.path=o.path AND e.stamp=o.stamp"
            column = f"COALESCE(o.label,{visual})"
            flag = "(o.label IS NOT NULL)"
        groups = db.execute(f"SELECT {column},count(*) FROM {source} WHERE {where} GROUP BY 1 ORDER BY 2 DESC,1", keys).fetchall()
        if not group:
            return groups, []
        direction = "ASC" if oldest_first else "DESC"
        query = f"""SELECT e.root,e.path,e.size,e.mtime,e.stamp,{column} AS category,{flag} AS manual
                   FROM {source} WHERE {where} AND {column}=?
                   ORDER BY e.mtime {direction},e.path LIMIT ? OFFSET ?"""
        db.row_factory = sqlite3.Row
        rows = [dict(row) for row in db.execute(query, (*keys, group, limit, offset))]
    return groups, rows


def photo_tags(catalog, roots, path, stamp, *, excludes=()):
    key = scope_key(path)
    if (not Path(catalog).is_file() or not roots
            or any(_under(key, scope_key(parent)) for parent in excludes)):
        return []
    with closing(_connect(catalog)) as db:
        row = db.execute("""SELECT COALESCE(m.tags,
                CASE WHEN a.version=? THEN a.tags END, '[]') FROM entries e
                LEFT JOIN photo_auto_tags a ON (a.root,a.path,a.stamp)=(e.root,e.path,e.stamp)
                LEFT JOIN photo_manual_tags m ON (m.root,m.path,m.stamp)=(e.root,e.path,e.stamp)
                WHERE e.path=? AND e.stamp=? AND e.root IN ("""
                         + ",".join("?" for _ in roots) + ")",
                         (_TAG_VERSION, path, stamp, *map(scope_key, roots))).fetchone()
    return json.loads(row[0]) if row and any(_under(scope_key(path), scope_key(r)) for r in roots) else []


def edit_photo_tags(catalog, roots, rows, tags, *, excludes=()):
    selected = list(dict.fromkeys((r["path"], r["stamp"]) for r in rows))
    if not 1 <= len(selected) <= 50:
        raise ValueError("每次选择 1–50 张照片。")
    keys = {scope_key(r): Path(r) for r in roots}
    blocked = tuple(map(scope_key, excludes))
    if tags is not None:
        tags = list(dict.fromkeys(t.strip() for t in tags if t.strip()))
        if len(tags) > 20 or any(len(t) > 32 or any(ord(c) < 32 for c in t) for t in tags):
            raise ValueError("最多 20 个标签，每个最多 32 字，不能含换行。")
        tags = json.dumps(tags, ensure_ascii=False)
    changed = 0
    with closing(_connect(catalog)) as db, db:
        for name, stamp in selected:
            key = scope_key(name)
            root = next((r for r in keys if r != key and _under(key, r)), None)
            if root is None or any(_under(key, e) for e in blocked):
                continue
            try:
                info = _regular_info(name, keys[root])
                identity, digest = _manual_fingerprint(name, stamp, info)
            except (OSError, ValueError):
                continue
            exists = db.execute(
                "SELECT 1 FROM entries WHERE root=? AND path=? AND stamp=? AND image>0",
                (root, name, stamp)).fetchone()
            if not exists:
                continue
            if tags is None:
                db.execute("DELETE FROM photo_manual_tags WHERE root=? AND path=?", (root, name))
            else:
                db.execute("INSERT OR REPLACE INTO photo_manual_tags VALUES(?,?,?,?)",
                           (root, name, stamp, tags))
            _save_manual_content(db, root, identity, digest, field="tags", value=tags)
            changed += 1
    return changed, len(selected) - changed


def tag_overview(catalog, roots, *, tag=None, limit=300, offset=0, oldest_first=False, excludes=()):
    if not roots or not Path(catalog).is_file():
        return [], []
    keys = tuple(map(scope_key, roots))
    where = "e.image>0 AND e.root IN (" + ",".join("?" for _ in keys) + ")"
    uri = Path(catalog).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=.25)) as db:
        where += _exclude_filter(db, excludes)
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='photo_auto_tags'").fetchone():
            return [], []
        join = """FROM entries e
               LEFT JOIN photo_auto_tags a ON (a.root,a.path,a.stamp,a.version)=(e.root,e.path,e.stamp,?)
               LEFT JOIN photo_manual_tags m ON (m.root,m.path,m.stamp)=(e.root,e.path,e.stamp)
               JOIN json_each(COALESCE(m.tags,a.tags,'[]')) t"""
        groups = db.execute(f"SELECT t.value,count(*) {join} WHERE {where} GROUP BY 1 ORDER BY 2 DESC,1",
                            (_TAG_VERSION, *keys)).fetchall()
        if not tag:
            return groups, []
        direction = "ASC" if oldest_first else "DESC"
        db.row_factory = sqlite3.Row
        results = db.execute(f"""SELECT e.root,e.path,e.stamp,e.size,e.mtime,
                       t.value AS category,m.tags IS NOT NULL AS manual,
                       COALESCE(m.tags,a.tags,'[]') AS labels
                       {join} WHERE {where} AND t.value=?
                       ORDER BY e.mtime {direction},e.path LIMIT ? OFFSET ?""",
                       (_TAG_VERSION, *keys, tag, limit, offset))
        return groups, [dict(row, category=" · ".join(json.loads(row["labels"]))) for row in results]
