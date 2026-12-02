"""Transactional storage for the dashboard's rebuildable scan cache."""
from contextlib import closing
import json
import sqlite3
import time
import uuid


class SnapshotChanged(Exception):
    """Another dashboard committed a cache snapshot before this scan finished."""


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


_MAP_FIELDS = ("cache", "cwd_truth_map", "cwd_seq", "claude_stamps")
_SEEN_FIELD = "cwd_index_seen"


def _entry_maps(payload):
    return {**{name: payload[name] for name in _MAP_FIELDS},
            _SEEN_FIELD: dict.fromkeys(payload[_SEEN_FIELD], True)}


def _read_maps(conn):
    maps = {name: {} for name in (*_MAP_FIELDS, _SEEN_FIELD)}
    for kind, key, value in conn.execute("SELECT kind, key, value FROM entries ORDER BY rowid"):
        maps[kind][key] = json.loads(value)
    return maps


def read(path):
    """Read one committed snapshot, including when called by a read-only CLI."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        row = conn.execute("SELECT schema_version, codex_mtime, generation FROM settings").fetchone()
        if row is None:
            return None
        version, codex_mtime, generation = row
        maps = _read_maps(conn)
        return {**maps, _SEEN_FIELD: list(maps[_SEEN_FIELD]), "schema_version": version,
                "codex_session_index_mtime_ns": codex_mtime, "storage_generation": generation}


def write(path, payload, previous):
    """Commit a snapshot atomically, updating only changed rows when possible."""
    path.parent.mkdir(parents=True, exist_ok=True)
    before = path.stat() if path.is_file() else None
    try:
        return _write(path, payload, previous)
    except sqlite3.DatabaseError as exc:
        # Python 3.9 does not expose SQLite error codes. Lock/timeouts and permission
        # failures should be retried normally, without moving the existing database.
        if before is None or str(exc) not in ("file is not a database", "database disk image is malformed"):
            raise
        after = path.stat()
        if _file_identity(before) != _file_identity(after):
            raise
        path.rename(path.with_name(f"{path.name}.{time.time_ns()}.corrupt"))
        return _write(path, payload, None)


def _file_identity(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _write(path, payload, previous):
    maps = _entry_maps(payload)
    version = payload["schema_version"]
    codex_mtime = payload["codex_session_index_mtime_ns"]
    generation = uuid.uuid4().hex
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS settings (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            schema_version INTEGER NOT NULL, codex_mtime INTEGER, generation TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS entries (
            kind TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (kind, key))""")
        header = conn.execute("SELECT schema_version, codex_mtime, generation FROM settings").fetchone()
        if header is None or header[0] != version or previous is None:
            # Without a saved snapshot, the dashboard has imported or rebuilt the full cache.
            conn.execute("DELETE FROM entries")
            conn.execute("INSERT OR REPLACE INTO settings VALUES (1, ?, ?, ?)",
                         (version, codex_mtime, generation))
            old_maps = {}
        else:
            if header[2] != previous["storage_generation"]:
                raise SnapshotChanged()
            old_maps = _entry_maps(previous)
            conn.execute("UPDATE settings SET codex_mtime = ?, generation = ?",
                         (codex_mtime, generation))
        for kind, values in maps.items():
            old = old_maps.get(kind, {})
            conn.executemany("DELETE FROM entries WHERE kind = ? AND key = ?",
                             ((kind, key) for key in old.keys() - values.keys()))
            # Updating in place keeps insertion order across restart, including for cwd
            # collisions and equal-activity sessions whose original order decides a tie.
            conn.executemany("""INSERT INTO entries VALUES (?, ?, ?)
                ON CONFLICT(kind, key) DO UPDATE SET value = excluded.value""",
                             ((kind, key, _encode(value)) for key, value in values.items()
                              if key not in old or old[key] != value))
    return generation
