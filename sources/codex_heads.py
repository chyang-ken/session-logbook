"""What the head of each compressed Codex rollout says, remembered across processes.

Every listing reads the head of every rollout: its session_meta (the id, lineage and
continuation boundary) and whether its first turn_context lines mark an auto-review run.
For a plain file that is a cheap read of the first lines. For a compressed one it is a
decompression, about a millisecond each; with thousands of compressed rollouts that made
each Agent CLI run seconds slower, because the CLI is a new process every time.

Codex compresses a rollout once it is finished writing it, so its head does not change.
The facts are stored per path with the file's (size, mtime_ns) and are used only while
those still match. They live in a SQLite file next to the other derived Logbook state,
written by the dashboard and the CLI alike, and are only a cache: losing or deleting it
costs time, never a result. The stored session_meta leaves out `base_instructions` and
`dynamic_tools`, tens of KB of prompt text no reader uses, and the reader returns the
same trimmed record whether or not it came from the cache.
"""
import atexit
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = 1
# session_meta fields no reader uses that hold most of its bytes.
TRIMMED_FIELDS = ("base_instructions", "dynamic_tools")
_FLUSH_EVERY = 200
_FLUSH_SECONDS = 5.0

_lock = threading.Lock()
_memo = {}         # path -> (size, mtime_ns, meta or None, auto_review)
_pending = {}      # path -> row not yet written
_state = {"loaded_from": None, "last_flush": 0.0}


_where = {}  # (configured value, Codex root) -> cache file or None


def store_path():
    """The cache file, or None to keep it in memory only.

    SESSION_LOGBOOK_CODEX_HEADS names the file (or "off"). Otherwise it sits beside the
    other derived state, and a process whose Codex root is not the user's real one (a test
    fixture) writes none, as for the history index. Asked for every rollout of a listing,
    so the answer is remembered per setting.
    """
    from sources import codex
    configured = os.environ.get("SESSION_LOGBOOK_CODEX_HEADS")
    key = (configured, str(codex.CODEX_ROOT))
    if key in _where:
        return _where[key]
    if configured == "off":
        found = None
    elif configured:
        found = Path(configured).expanduser()
    else:
        try:
            real = codex.CODEX_ROOT.resolve() == (Path.home() / ".codex" / "sessions").resolve()
        except OSError:
            real = False
        found = Path.home() / ".session-logbook" / "codex-heads.sqlite3" if real else None
    _where[key] = found
    return found


def trim(meta):
    if not isinstance(meta, dict):
        return meta
    return {key: value for key, value in meta.items() if key not in TRIMMED_FIELDS}


def _connect(location):
    location.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(location), timeout=2)
    connection.execute("CREATE TABLE IF NOT EXISTS heads (path TEXT PRIMARY KEY, size INTEGER, "
                       "mtime_ns INTEGER, meta TEXT, auto_review INTEGER, schema INTEGER)")
    return connection


def _load(location):
    """Read every stored head once per process and cache file."""
    if _state["loaded_from"] is location or _state["loaded_from"] == location:
        return
    _state["loaded_from"] = location
    if location is None or not location.exists():
        return
    try:
        connection = _connect(location)
        try:
            rows = connection.execute(
                "SELECT path, size, mtime_ns, meta, auto_review FROM heads WHERE schema=?",
                (SCHEMA,)).fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        return
    for path, size, mtime_ns, meta, auto_review in rows:
        if path in _memo:
            continue
        try:
            value = json.loads(meta) if meta is not None else None
        except ValueError:
            continue
        _memo[path] = (size, mtime_ns, value, bool(auto_review))


def lookup(path, st):
    """(meta, auto_review) remembered for this file as it is now, or None."""
    key = str(path)
    with _lock:
        _load(store_path())
        held = _memo.get(key)
    if held is None or held[0] != st.st_size or held[1] != st.st_mtime_ns:
        return None
    return held[2], held[3]


def remember(path, st, meta, auto_review):
    key = str(path)
    row = (st.st_size, st.st_mtime_ns, trim(meta), bool(auto_review))
    with _lock:
        _memo[key] = row
        _pending[key] = row
        due = (len(_pending) >= _FLUSH_EVERY
               or time.monotonic() - _state["last_flush"] > _FLUSH_SECONDS)
    if due:
        flush()


def flush():
    """Write remembered heads to the cache file; a failure only costs a later re-read."""
    with _lock:
        rows = list(_pending.items())
        _pending.clear()
        _state["last_flush"] = time.monotonic()
    location = store_path()
    if not rows or location is None:
        return
    try:
        connection = _connect(location)
        try:
            with connection:
                connection.executemany(
                    "INSERT OR REPLACE INTO heads VALUES (?, ?, ?, ?, ?, ?)",
                    [(path, size, mtime_ns, json.dumps(meta) if meta is not None else None,
                      int(auto_review), SCHEMA)
                     for path, (size, mtime_ns, meta, auto_review) in rows])
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        pass


def clear():
    """Forget everything held in memory (tests)."""
    with _lock:
        _memo.clear()
        _pending.clear()
        _state["loaded_from"] = None


atexit.register(flush)
