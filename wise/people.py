"""Optional, offline face grouping. Names are always supplied by the user."""
from contextlib import closing
from dataclasses import dataclass
import base64
import json
import math
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import time
from threading import Event, Thread

from PIL import Image, UnidentifiedImageError

from . import photos
from .background import _under, scope_key

_ENGINE = "yunet-2023mar_sface-2021dec-1"
_VEC = struct.Struct("<128f")
_BOX = struct.Struct("<4f")
_MIN_SIMILARITY = .52
_MIN_MARGIN = .065
_BATCH = 12
_RETRY_SECONDS = 120
_MODELS = ("face_detection_yunet_2023mar.onnx", "face_recognition_sface_2021dec.onnx")


class FaceBackend:
    """Run OpenCV and the two local ONNX models in a separate CPU process."""
    def __init__(self, app_dir):
        folder = Path(app_dir) / "PeopleModels"
        self.models = folder / "models"
        python = ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        self.python = folder / "runtime" / python

    def available(self):
        return self.python.is_file() and all((self.models / model).is_file() for model in _MODELS)

    def detect(self, payloads, cancel):
        if not self.available():
            raise RuntimeError("请先按人物相册说明安装独立的本地识别组件。")
        request = json.dumps([base64.b64encode(p).decode("ascii") for p in payloads])
        cmd = [str(self.python), "-I", "-u", str(Path(__file__).with_name("people_worker.py")),
               *(str(self.models / p) for p in _MODELS)]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              encoding="utf-8", errors="replace",
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0) as proc:
            finished, result = Event(), []

            def exchange():
                try:
                    result.append(proc.communicate(input=request))
                except (OSError, ValueError) as exc:
                    result.append(exc)
                finally:
                    finished.set()

            # Drain the pipe exactly once. Retrying a timed-out communicate with
            # input=None on POSIX can stop writing a partially sent large input.
            channel = Thread(target=exchange, name="People model IPC", daemon=True)
            channel.start()
            deadline = time.monotonic() + 90
            while not finished.wait(.20):
                if cancel.is_set() or time.monotonic() >= deadline:
                    proc.kill()
                    channel.join()
                    if cancel.is_set():
                        return None
                    raise RuntimeError("人物识别超时，本次批次未写入。")
            if cancel.is_set():
                return None
            if not result or isinstance(result[0], Exception):
                raise RuntimeError("无法读取本地人物识别组件的响应。")
            out, err = result[0]
            if proc.returncode:
                detail = err.strip().splitlines()
                raise RuntimeError("人物识别组件出错。" + ((" " + detail[-1][:250]) if detail else ""))
        try:
            result = json.loads(out)
            if not isinstance(result, list) or len(result) != len(payloads):
                raise ValueError
        except (TypeError, ValueError):
            raise RuntimeError("人物识别组件返回了无效结果。") from None
        return result


def connect(db_path):
    db = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=rwc", uri=True, timeout=.5)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA secure_delete=ON")
        # DELETE journaling avoids a long-lived WAL holding deleted face vectors.
        db.executescript("""
            CREATE TABLE IF NOT EXISTS albums(
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL DEFAULT '',
                sealed INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS face_scans(
                root TEXT NOT NULL, path TEXT NOT NULL, stamp TEXT NOT NULL,
                model TEXT NOT NULL, retry REAL NOT NULL DEFAULT 0, PRIMARY KEY(root,path));
            CREATE TABLE IF NOT EXISTS faces(
                id INTEGER PRIMARY KEY AUTOINCREMENT, root TEXT NOT NULL, path TEXT NOT NULL,
                stamp TEXT NOT NULL, box BLOB NOT NULL, vector BLOB NOT NULL, album INTEGER NOT NULL,
                FOREIGN KEY(root,path) REFERENCES face_scans(root,path) ON DELETE CASCADE,
                FOREIGN KEY(album) REFERENCES albums(id));
            CREATE INDEX IF NOT EXISTS faces_album ON faces(album);
            CREATE INDEX IF NOT EXISTS faces_root ON faces(root,path);
        """)
        return db
    except BaseException:
        db.close()
        raise


def _attach(db, catalog):
    db.execute("ATTACH DATABASE ? AS catalog", (Path(catalog).resolve().as_uri() + "?mode=ro",))


def _scope(roots, excludes):
    excluded = tuple(map(scope_key, excludes))
    keys = tuple(dict.fromkeys(k for k in map(scope_key, roots)
                               if not any(_under(k, e) for e in excluded)))
    return keys, lambda path: not any(_under(scope_key(path), e) for e in excluded)


@dataclass
class PeopleReport:
    done: int = 0
    pending: int = 0
    retry: int = 0


def _unit(vector):
    if len(vector) != _VEC.size // 4 or not all(math.isfinite(v) for v in vector):
        return None
    length = math.sqrt(sum(v * v for v in vector))
    if not math.isfinite(length) or length < 1e-8:
        return None
    return tuple(v / length for v in vector)


def _features(raw):
    if not isinstance(raw, list):
        return
    for face in raw[:24]:
        try:
            box = tuple(map(float, face["box"]))
            vector = _unit(tuple(map(float, face["vector"])))
            if (vector and len(box) == 4 and all(math.isfinite(x) and 0 <= x <= 1 for x in box)
                    and box[2] > 0 and box[3] > 0 and box[0] + box[2] <= 1.00001 and
                    box[1] + box[3] <= 1.00001):
                yield _BOX.pack(*box), vector
        except (KeyError, TypeError, ValueError, OverflowError):
            continue


def _clear_empty(db):
    db.execute("DELETE FROM albums WHERE NOT EXISTS (SELECT 1 FROM faces WHERE album=albums.id)")


def _assign(db, vector, forbidden, gallery, blocked_sealed):
    scores = {}
    for album, refs in gallery.items():
        if album not in forbidden:
            scores[album] = max(photos._dot(vector, ref) for ref in refs)
    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    if ranked:
        group, score = ranked[0]
        runner = ranked[1][1] if len(ranked) > 1 else -1.
        corrections = max((photos._dot(vector, ref) for ref in blocked_sealed), default=-1.)
        if score >= _MIN_SIMILARITY and score - max(runner, corrections) >= _MIN_MARGIN:
            return group
    return db.execute("INSERT INTO albums DEFAULT VALUES").lastrowid


def scan_batch(db_path, catalog, roots, excludes, backend, cancel):
    """Only read already-cataloged, in-scope files; commit completed batches atomically."""
    keys, allowed = _scope(roots, excludes)
    if cancel.is_set() or not Path(catalog).is_file():
        return PeopleReport()
    if not keys and not Path(db_path).is_file():
        return PeopleReport()
    with closing(connect(db_path)) as db:
        _attach(db, catalog)
        with db:
            if not keys:
                db.execute("DELETE FROM face_scans")
                _clear_empty(db)
                return PeopleReport()
            marks = ",".join("?" for _ in keys)
            db.execute(f"""DELETE FROM face_scans AS s WHERE s.root NOT IN ({marks}) OR
              NOT EXISTS (SELECT 1 FROM catalog.entries e WHERE (e.root,e.path,e.stamp)=(s.root,s.path,s.stamp)
                          AND e.image=1) OR s.model!=?""", (*keys, _ENGINE))
            if excludes:
                db.executemany("DELETE FROM face_scans WHERE root=? AND path=?",
                               (r for r in db.execute("SELECT root,path FROM face_scans").fetchall()
                                if not allowed(r[1])))
            _clear_empty(db)
        stamp_time = time.time()
        waiting = """FROM catalog.entries e LEFT JOIN face_scans s
            ON (e.root,e.path,e.stamp)=(s.root,s.path,s.stamp)
            WHERE e.image=1 AND e.root IN (""" + marks + ") AND (s.path IS NULL OR (s.retry>0 AND s.retry<=?))"
        cursor = db.execute("SELECT e.root,e.path,e.stamp " + waiting + " ORDER BY e.root,e.path", (*keys, stamp_time))
        candidates = []
        for row in cursor:
            if cancel.is_set():
                return PeopleReport()
            if allowed(row[1]):
                candidates.append(row)
                if len(candidates) > _BATCH:
                    break
        cursor.close()
        if not candidates:
            return PeopleReport()
        if hasattr(backend, "available") and not backend.available():
            raise RuntimeError("请先按人物相册说明安装独立的本地识别组件。")
        images, ready, outcomes = [], [], {}
        for root, path, stamp in candidates[:_BATCH]:
            if cancel.is_set():
                return PeopleReport()
            key = root, path, stamp
            try:
                images.append(photos._photo_bytes(Path(path), stamp))
                ready.append(key)
            except (UnidentifiedImageError, ValueError, Image.DecompressionBombError):
                outcomes[key] = (0., [])
            except OSError:
                outcomes[key] = (stamp_time + _RETRY_SECONDS, [])
        if images:
            detected = backend.detect(images, cancel)
            if detected is None or cancel.is_set():
                return PeopleReport()
            for key, raw in zip(ready, detected, strict=True):
                outcomes[key] = (0., list(_features(raw)))
        report = PeopleReport(pending=max(0, len(candidates) - _BATCH))
        with db:
            # At most four sample vectors per album bound the matching work. Use local data only.
            gallery, blocked_sealed = {}, []
            for album, sealed, blob in db.execute("""
                    SELECT album,sealed,vector FROM (
                        SELECT f.album,a.sealed,f.vector,ROW_NUMBER() OVER(PARTITION BY f.album ORDER BY f.id) n
                        FROM faces f JOIN albums a ON a.id=f.album) WHERE n<=4"""):
                if isinstance(blob, bytes) and len(blob) == _VEC.size:
                    ref = _VEC.unpack(blob)
                    if sealed:
                        blocked_sealed.append(ref)
                    else:
                        gallery.setdefault(album, []).append(ref)
            for (root, path, stamp), (retry, faces) in outcomes.items():
                if cancel.is_set():
                    break
                try:
                    current = photos._safe_chain(Path(path))
                    if photos.photo_stamp(path, current) != stamp:
                        continue
                except (OSError, ValueError):
                    # Keep a retry row for temporarily unreadable files.
                    retry, faces = stamp_time + _RETRY_SECONDS, []
                if not db.execute("SELECT 1 FROM catalog.entries WHERE root=? AND path=? AND stamp=? AND image=1",
                                  (root, path, stamp)).fetchone():
                    continue
                db.execute("INSERT OR REPLACE INTO face_scans VALUES(?,?,?,?,?)", (root, path, stamp, _ENGINE, retry))
                forbidden = set()
                for box, vector in faces:
                    album = _assign(db, vector, forbidden, gallery, blocked_sealed)
                    db.execute("""INSERT INTO faces(root,path,stamp,box,vector,album) VALUES(?,?,?,?,?,?)""",
                               (root, path, stamp, box, _VEC.pack(*vector), album))
                    forbidden.add(album)
                    refs = gallery.setdefault(album, [])
                    if len(refs) < 4:
                        refs.append(vector)
                if retry:
                    report.retry += 1
                else:
                    report.done += 1
        return report


def overview(db_path, catalog, roots, excludes, album=None, *, limit=24, offset=0):
    keys, allowed = _scope(roots, excludes)
    if not keys or not Path(db_path).is_file() or not Path(catalog).is_file():
        return [], [], 0
    marks = ",".join("?" for _ in keys)
    with closing(connect(db_path)) as db:
        _attach(db, catalog)
        db.create_function("allowed", 1, allowed)
        source = """FROM faces f JOIN albums a ON a.id=f.album
                    JOIN catalog.entries e ON (e.root,e.path,e.stamp)=(f.root,f.path,f.stamp)
                    WHERE e.image=1 AND f.root IN (""" + marks + ") AND allowed(f.path)"
        groups = db.execute("SELECT a.id,a.name,count(DISTINCT f.path) " + source +
                            " GROUP BY a.id ORDER BY a.name='' ASC, count(DISTINCT f.path) DESC,a.id", keys).fetchall()
        if album is None:
            return groups, [], 0
        total = db.execute("SELECT count(*) " + source + " AND a.id=?", (*keys, album)).fetchone()[0]
        rows = db.execute("SELECT f.id,f.path,f.box,f.stamp " + source +
                          " AND a.id=? ORDER BY e.mtime DESC,f.id LIMIT ? OFFSET ?",
                          (*keys, album, limit, offset)).fetchall()
    return groups, [(i, p, _BOX.unpack(box), stamp) for i, p, box, stamp in rows], total


def rename(db_path, album, name):
    name = name.strip()
    if len(name) > 40 or any(ord(c) < 32 for c in name):
        raise ValueError("名字最多 40 字，不能包含换行。")
    with closing(connect(db_path)) as db, db:
        db.execute("UPDATE albums SET name=? WHERE id=?", (name, album))


def move_or_split(db_path, source, face_ids, destination=None):
    ids = tuple(dict.fromkeys(face_ids))
    if not ids or len(ids) > 200:
        raise ValueError("每次仅可移动 1–200 张人脸。")
    with closing(connect(db_path)) as db, db:
        marks = ",".join("?" for _ in ids)
        found = db.execute(f"SELECT count(*) FROM faces WHERE album=? AND id IN ({marks})",
                           (source, *ids)).fetchone()[0]
        if found != len(ids):
            raise ValueError("所选记录已变更，请刷新。")
        if destination is None:
            destination = db.execute("INSERT INTO albums(sealed) VALUES(1)").lastrowid
            db.execute("UPDATE albums SET sealed=1 WHERE id=?", (source,))
        elif destination == source or not db.execute("SELECT 1 FROM albums WHERE id=?", (destination,)).fetchone():
            raise ValueError("请选择其他有效人物相册。")
        db.execute(f"UPDATE faces SET album=? WHERE album=? AND id IN ({marks})", (destination, source, *ids))
        _clear_empty(db)
    return destination


def merge(db_path, source, destination):
    if source == destination:
        raise ValueError("请选择其他有效人物相册。")
    with closing(connect(db_path)) as db, db:
        if db.execute("SELECT count(*) FROM albums WHERE id IN (?,?)", (source, destination)).fetchone()[0] != 2:
            raise ValueError("人物列表已变化，请刷新。")
        db.execute("UPDATE albums SET sealed=MAX(sealed,(SELECT sealed FROM albums WHERE id=?)) WHERE id=?",
                   (source, destination))
        db.execute("UPDATE faces SET album=? WHERE album=?", (destination, source))
        _clear_empty(db)


def purge(db_path):
    """Erase the separate biometric database, not just the visible album entries."""
    db_path = Path(db_path)
    if not db_path.is_file():
        return
    # Committed secure_delete and VACUUM avoid preserving recoverable SQLite free pages.
    with closing(connect(db_path)) as db:
        with db:
            db.execute("DELETE FROM face_scans")
            db.execute("DELETE FROM albums")
        db.execute("VACUUM")
    db_path.unlink()
