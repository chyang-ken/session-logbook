#!/usr/bin/env python3
"""Session Logbook - a minimal local retrieval layer for AI-agent sessions."""
import argparse
import json
import hashlib
import sqlite3
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

from sources import antigravity as ag_source
from sources import anchored_transcript
from sources import claude_events, claude_messages
from sources.claude_text import (SYSTEM_USER_PREFIXES_EVENT, SYSTEM_USER_PREFIXES_SKIP,
                                 anchored_user_text, human_turn_text, is_project_checkin,
                                 is_system_user_string, matches_project_id, normalize_record)
from sources.activity import activity_fields, activity_time
from sources import claude_history, claude_desktop, claude_window, history_index
from sources import codex as codex_source
from sources import devin as devin_source

from sources import kimi as kimi_source
from sources import markdown_plain, search_engine
from sources import pi as pi_source
from sources import handoff, redact
from sources import scan_cache, search_text
from sources import session_identity, session_feed, side_chat
from sources import transcript_io

# ---------- Config ----------
HOST = "127.0.0.1"
PORT = 47821
PROJECTS_DIR = Path.home() / ".claude" / "projects"

# The state file lives in its own home `~/.session-logbook/`. DEFAULT_STATE_FILE is the
# constant production path; STATE_FILE is the path actually in use, which tests can
# monkey-patch to a temp dir. Backup behavior only triggers when the two are equal,
# keeping tests isolated.
DEFAULT_STATE_FILE = Path.home() / ".session-logbook" / "state.json"
STATE_FILE = DEFAULT_STATE_FILE
BACKUP_DIR = DEFAULT_STATE_FILE.parent / "backups"  # `~/.session-logbook/backups/`
BACKUP_RETENTION_DAYS = 30  # backup retention in days; older backups are auto-cleaned

# bump this whenever extract_metadata schema changes, or whenever a fix changes the *values*
# it produces for already-scanned sessions (a stale cache is only refreshed on mtime change)
# 13 covers two independent shape changes that were developed in parallel and each claimed
# 12: conversation identity added head_session_id / compaction_parent_uuids to the metadata,
# and the Antigravity in-file rewind changed the turn counts it produces. A cache written by
# either one alone is wrong for the other, so the combined build takes a number of its own.
# 14: user_turn_count / single_turn follow the shared human-turn rule in sources/claude_text.py
# (an interrupt marker no longer counts; an image-only message and reminder-wrapped text do).
# 15: a compaction summary (`isCompactSummary`) is no longer a human turn, which moves
# user_turn_count / single_turn; and the card previews (first message, recent_msgs) ask the
# same record-level rule, so a harness note or a summary leaves them and a message with a
# picture attached enters them.
# 16: a Claude Project coordinator's relayed note is no longer a human turn, which moves
# user_turn_count for Project workers (single_turn stays false for a worker that got a
# check-in); and a Project wake envelope is shown unwrapped in the card previews (first
# message, recent_msgs), which the CLI title reads.
# 17: delivered Project relay attachments count as coordinator check-ins, so workers
# with one human turn and a mid-turn check-in are no longer suspected one-shot runs.
# 18: Antigravity recovers truncated text and recognizes explicit user turns.
# 19: Antigravity returns to the original single-turn filtering metadata.
# 20: record native user-fork evidence on cards, including Pi parent paths.
# 21: a Codex side chat's opening harness message is not a person's turn: it no longer
#     sets the card's first message, previews or turn count.
# 22: a Codex card's first message is found past the 64 KB head when the head holds none
#     (Codex Desktop's opening instructions often fill it), up to 1 MB into the file.
CACHE_SCHEMA_VERSION = 22
# SCAN_CACHE_FILE is the legacy import path and also determines the SQLite cache path.
SCAN_CACHE_FILE = Path.home() / ".session-logbook" / "scan-cache.json"
# Legacy timestamped backups are pruned for backward compatibility. New backups are not
# created because this cache is derived entirely from the original session sources.
SCAN_CACHE_BACKUP_DIR = Path.home() / ".session-logbook" / "scan-cache-backups"

DASHBOARD_DIR = Path(__file__).resolve().parent
INDEX_HTML = DASHBOARD_DIR / "index.html"
VENDOR_DIR = DASHBOARD_DIR / "vendor"

RECENT_USER_N = 3       # grab the last N real user messages from the tail
RECENT_ASSISTANT_N = 3  # grab the last N assistant text messages from the tail
RECENT_QA_N = 2         # grab the last N AskUserQuestion exchanges from the tail (QA is a conversation subtype)
SNIPPET_MAX = 180
TAIL_BUFFER = 300 * 1024  # read trailing 300KB so tool-heavy sessions still capture user input in the middle
DUSTY_AFTER_DAYS = 7  # v2: a session older than this many days and not starred moves to Dusty

# Conversation view limits
# user / assistant / skill body: the server sends full text and the frontend folds it
# by toggling between fold-summary and fold-full DOM nodes. A cap remains to prevent an
# abnormally huge paste from blowing up the response; 200KB is far beyond human scenarios.
# tool_result still uses hard head/tail truncation because tool blocks already have a caret
# fold and are collapsed by default.
CONV_USER_MAX = 200_000
CONV_ASSISTANT_MAX = 200_000
CONV_TOOL_RESULT_MAX = 1500
CONV_TOOL_INPUT_MAX = 300

# Transcript export
TRANSCRIPT_TOOL_RESULT_MAX = 200
BRIEF_TIMEOUT_SEC = 180  # claude -p call timeout; measured ~10-15s, leaving 12x headroom

# Search
SEARCH_SNIPPET_CONTEXT = 60   # how many characters to take on each side of a match
SEARCH_MAX_SNIPPETS = 3       # max snippets returned per session
SEARCH_PAGE_FIRST_SLICE = 24  # records searched for a page before the slice doubles
# A page also ends early on time. A rare phrase (say, the last message of a session) matches
# a handful of records, so waiting for `limit` matches meant searching the whole library
# before the first one was shown: over ten seconds on a busy machine. A page with at least
# one match returns once SEARCH_PAGE_SOON_S has passed, and any page returns after
# SEARCH_PAGE_MAX_S, empty or not; the cursor carries on from where it stopped.
SEARCH_PAGE_SOON_S = 0.5
SEARCH_PAGE_MAX_S = 3.0
# Slices stop doubling at this size. The clock is read only between slices, so an unbounded
# slice (3,200 records on the fifth step) could hold a page, and a match found early in it,
# for several seconds past SEARCH_PAGE_MAX_S on a busy machine.
SEARCH_PAGE_MAX_SLICE = 800
# Codex lines longer than this are not streamed by the line search; the few that can be
# messages are read from disk instead (see _codex_long_line). A rare phrase used to stream
# over a gigabyte of compaction archives and snapshots that merely mention it.
SEARCH_LONG_LINE_BYTES = 8192
# Source bytes one prefilter call may read to bring stale search-text sidecars up to date
# (a growing session appends a little; a cold build is the background thread's job).
SEARCH_TEXT_INLINE_BYTES = 32 * 1024 * 1024
# Keep each ripgrep argv comfortably below macOS ARG_MAX. Session paths can be long, and
# several thousand of them otherwise make subprocess startup fail with E2BIG.
MAX_JSON_BODY = 1024 * 1024   # local state updates should never need more than 1 MiB
RIPGREP_FALLBACK_PATHS = (
    Path("/opt/homebrew/bin/rg"),  # Apple Silicon Homebrew GUI/background services
    Path("/usr/local/bin/rg"),    # Intel Homebrew and common local installs
)
# Keep explicit path arguments well below the operating system's exec limit. The session
# corpus can contain thousands of long absolute paths; one giant argv eventually crosses
# macOS ARG_MAX and silently forces the much slower full-Python scan.
RIPGREP_ARG_CHUNK_BYTES = 256 * 1024 if os.name != "nt" else 24 * 1024

# ---------- In-memory state ----------
_cache = {}   # jsonl_path_str -> session meta dict
# One scan at a time. The server answers requests on parallel threads, and two scans that
# both find a vanished file both try to delete its cache key: the second raised KeyError,
# which closed that request's connection with no response. A request that arrives while a
# scan runs now waits for it and then finds the cache already current.
_SCAN_LOCK = threading.RLock()
# The (key, meta) pairs the cache held when the last scan finished. Search reads this
# instead of waiting while another request's scan holds _SCAN_LOCK: on a busy machine one
# scan takes several seconds, and a paged search used to wait for one on every page.
_search_snapshot = None
# When the last scan finished, and a lock that keeps at most one background scan running.
_last_scan_at = 0.0
_BACKGROUND_SCAN = threading.Lock()
# The reader asks for a background scan when the cache is older than this.
READER_RESCAN_S = 5
_state = {}   # session_id -> local user metadata (archive/star/note/title/human confirmation)
# Whether load_state() has run successfully. Distinguishes genuinely empty state from
# forgotten initialization. Every HTTP handler entry point falls back to load_state()
# (idempotent) to prevent startup paths such as `import server; ThreadingHTTPServer(...)`
# from skipping init and overwriting 260 disk entries with an empty _state.
# Root cause of the 5/17 data-loss incident.
_state_loaded = False

# Ground-truth reverse table: encode every seen cwd using Claude Code's rules
# ('/' -> '-', '.' -> '-') and map that key back to the original cwd literal. Deleting a
# worktree does not matter because cwd is historical data written by the Claude process.
_CWD_TRUTH_MAP = {}    # encoded_dir_name -> real_cwd
_CWD_INDEX_SEEN = set()  # jsonl_path_str values already peeked; reused by incremental scanning
_CWD_SEQ = {}  # jsonl_path_str -> list[str] order-preserving deduped cwd sequence for pick_project_path
_CLAUDE_CURSORS = {}  # Process-local complete-line facts for growing Claude transcripts.
_CLAUDE_STAMPS = {}  # Full file identity; deliberately separate from the metadata shown to clients.
# Codex stores most session titles outside each transcript. Persist the index version with
# the scan cache so a rename can invalidate cached metadata even when the transcript mtime
# itself does not change.
_codex_session_index_mtime_ns = None
# Mark dirty only when scanning actually changes the cache; frequent /api/sessions polling must not write repeatedly.
_scan_cache_dirty = False
_saved_scan_cache = (None, None)
_reload_scan_cache = False
_last_scan_result = None  # Reuse one result for overlapping refresh requests.
_published_scan = None  # Atomic (generation, items, completion time) for the list feed.
# Bumped on every scan-cache mutation so derived views (conversation identity) know when
# the underlying record set changed without diffing thousands of entries.
_cache_generation = 0


def _is_trusted_http_request(host: str, origin: str = "", fetch_site: str = "") -> bool:
    """Accept browser traffic only from this loopback server's own origin.

    Binding to 127.0.0.1 prevents network access, but does not stop a hostile web page
    from sending requests to localhost. Host validation blocks DNS rebinding, while
    Origin and Sec-Fetch-Site validation block ordinary cross-site browser requests.
    Command-line clients may omit Origin and Sec-Fetch-Site, but must still use a local
    Host header.
    """
    host = (host or "").strip().lower()
    if host not in {HOST, f"{HOST}:{PORT}", "localhost", f"localhost:{PORT}"}:
        return False

    if (fetch_site or "").strip().lower() == "cross-site":
        return False

    origin = (origin or "").strip()
    if not origin:
        return True
    try:
        parsed = urllib.parse.urlparse(origin)
        origin_port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "http"
        and parsed.hostname in {HOST, "localhost"}
        and origin_port == PORT
    )


# ---------- State persistence ----------
def _state_backup_dir():
    """Where backups of the state file in use belong.

    BACKUP_DIR is the production directory. When a test or a pre-merge smoke launcher
    rebinds STATE_FILE to a temp directory, the backups follow it instead of being skipped:
    an unbacked write is exactly the situation the backup exists for, and writing into the
    temp directory keeps the production directory untouched.
    """
    if STATE_FILE == DEFAULT_STATE_FILE:
        return BACKUP_DIR
    return STATE_FILE.parent / "backups"


def _backup_state_file(state_file, backup_dir, retention_days):
    """Copy state_file into backup_dir with a timestamp suffix and clean old backups.

    Backup failure must NEVER raise. The main flow's atomic write already succeeded; the
    backup is nice-to-have and must not make the save appear failed. A stderr warning is enough.
    """
    if not state_file.exists():
        return
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        shutil.copy2(state_file, backup_dir / f"state-{ts}.json")
        cutoff = time.time() - retention_days * 86400
        for p in backup_dir.glob("state-*.json"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass  # another process may race to read/delete; ignore
    except Exception as e:
        print(f"[warn] backup failed (state still saved): {e}", file=sys.stderr)


def load_state():
    """Load _state from disk. Idempotent: only the first call actually reads from disk.

    On parse failure, log loudly to stderr and leave _state_loaded as False so the next
    call retries instead of getting permanently stuck on a transient failure.
    """
    global _state, _state_loaded
    if _state_loaded:
        return
    if STATE_FILE.exists():
        try:
            _state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            _state_loaded = True
        except Exception as e:
            # Must not silently fall back to {}; that was one root cause of the 5/17 data loss.
            # Leaving _state_loaded=False lets later calls retry, while save_state's sanity check
            # refuses to overwrite a non-empty disk file with empty state.
            print(f"[critical] failed to load state from {STATE_FILE}: {e}. "
                  f"_state stays empty, save_state will refuse to overwrite non-empty disk file.",
                  file=sys.stderr)
    else:
        # A missing file is a valid initial state on first run; mark as loaded.
        _state_loaded = True


def save_state():
    """Persist _state to disk. Two sanity checks guard against overwriting user data.

    Primary: if load_state never succeeded (_state_loaded=False), refuse to write.
      Triggers: (1) starting the server while bypassing main(); (2) disk parse failure.
      In both cases _state is untrusted, so writing would be an overwrite.
    Secondary: if _state_loaded=True but _state is empty while disk is non-empty, refuse
      to write. This should not happen, but catches code bugs as defense in depth.
    """
    if not _state_loaded:
        print(f"[critical] save_state refused: _state has not been loaded from disk "
              f"(load_state() never succeeded). Possible causes: "
              f"(1) server started via `import server; ThreadingHTTPServer(...)` bypassing main(); "
              f"(2) state file at {STATE_FILE} is corrupted and parse failed. "
              f"Aborting save to protect user data.",
              file=sys.stderr)
        return
    if not _state and STATE_FILE.exists():
        try:
            disk_size = STATE_FILE.stat().st_size
        except OSError:
            disk_size = 0
        if disk_size > 100:
            print(f"[critical] save_state refused: empty _state would overwrite "
                  f"{disk_size}B disk file ({STATE_FILE}). _state_loaded=True but "
                  f"_state is empty — possible code bug, not auto-saving.",
                  file=sys.stderr)
            return
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(_state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)
    # Read the file back before calling the save a success. An atomic rename only proves the
    # rename happened; a full disk, a truncated write or a filesystem that reordered the data
    # all survive it silently, and this is the one file the user cannot reconstruct.
    verified = False
    try:
        verified = json.loads(STATE_FILE.read_text(encoding="utf-8")) == _state
    except Exception as e:
        print(f"[critical] save_state wrote {STATE_FILE} but could not read it back: {e}. "
              f"Treat the on-disk file as suspect and check "
              f"{_state_backup_dir()} before further writes.", file=sys.stderr)
    else:
        if not verified:
            print(f"[critical] save_state read-back mismatch at {STATE_FILE}: the file on disk "
                  f"does not match the state just written. Check "
                  f"{_state_backup_dir()} before further writes.", file=sys.stderr)
    # After a successful write, do a rotating backup. Failure never raises and does not
    # affect the main save path. The backup follows STATE_FILE rather than only guarding the
    # production path, so a rebound STATE_FILE (the prescribed pre-merge smoke test) still
    # gets one, next to the file it is actually protecting.
    _backup_state_file(STATE_FILE, _state_backup_dir(), BACKUP_RETENTION_DAYS)
    return verified


# ---------- Scan cache persistence ----------
def _mark_scan_cache_dirty():
    global _scan_cache_dirty, _cache_generation
    _scan_cache_dirty = True
    _cache_generation += 1


def _prune_legacy_scan_cache_backups():
    """Age out legacy cache backups without creating more derived copies.

    The scan cache is fully rebuildable from original session sources, unlike state.json.
    Timestamping every valid cache write caused active sessions to create gigabytes of copies.
    Keep the existing 30-day expiry for already-created files, but stop write amplification.
    """
    if not SCAN_CACHE_BACKUP_DIR.exists():
        return
    try:
        cutoff = time.time() - BACKUP_RETENTION_DAYS * 86400
        for p in SCAN_CACHE_BACKUP_DIR.glob("scan-cache-*.json"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass
    except Exception as e:
        print(f"[warn] legacy scan-cache backup cleanup failed: {e}", file=sys.stderr)


def _scan_cache_payload():
    return {
        "schema_version": CACHE_SCHEMA_VERSION,
        # Scan code replaces entries instead of mutating them. Keep these maps for the
        # next save so unchanged entries never need to be encoded or written again.
        "cache": dict(_cache),
        "cwd_truth_map": dict(_CWD_TRUTH_MAP),
        "cwd_index_seen": sorted(_CWD_INDEX_SEEN),
        "cwd_seq": dict(_CWD_SEQ),
        "claude_stamps": dict(_CLAUDE_STAMPS),
        "codex_session_index_mtime_ns": _codex_session_index_mtime_ns,
    }


def _validate_scan_cache_payload(payload):
    if not isinstance(payload, dict):
        return False, "payload is not an object"
    if payload.get("schema_version") != CACHE_SCHEMA_VERSION:
        return False, "schema version mismatch"
    cache = payload.get("cache")
    truth = payload.get("cwd_truth_map")
    seen = payload.get("cwd_index_seen")
    seq = payload.get("cwd_seq")
    stamps = payload.get("claude_stamps", {})
    codex_index_mtime = payload.get("codex_session_index_mtime_ns")
    if not isinstance(cache, dict):
        return False, "cache is not an object"
    if not isinstance(truth, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in truth.items()
    ):
        return False, "cwd_truth_map is not a string map"
    if not isinstance(seen, list) or not all(isinstance(v, str) for v in seen):
        return False, "cwd_index_seen is not a string list"
    if not isinstance(seq, dict) or not all(
        isinstance(k, str)
        and isinstance(v, list)
        and all(isinstance(item, str) for item in v)
        for k, v in seq.items()
    ):
        return False, "cwd_seq is not a string-list map"
    if codex_index_mtime is not None and not isinstance(codex_index_mtime, int):
        return False, "codex_session_index_mtime_ns is not an integer or null"
    if not isinstance(stamps, dict) or not all(
        isinstance(k, str) and isinstance(v, list) and len(v) == 5
        and all(isinstance(part, int) for part in v) for k, v in stamps.items()
    ):
        return False, "claude_stamps is not a file signature map"
    return True, ""


def load_scan_cache():
    """Restore the warm cache from SQLite or an existing JSON cache, without writing."""
    with _SCAN_LOCK:
        return _load_scan_cache_locked()


def _load_scan_cache_locked():
    global _cache, _CWD_TRUTH_MAP, _CWD_INDEX_SEEN, _CWD_SEQ, _CLAUDE_STAMPS
    global _codex_session_index_mtime_ns, _scan_cache_dirty, _saved_scan_cache, _cache_generation
    db = SCAN_CACHE_FILE.with_suffix(".sqlite3")
    for path, read in ((db, scan_cache.read),
                       (SCAN_CACHE_FILE, lambda p: json.loads(p.read_text(encoding="utf-8")))):
        if not path.is_file():
            continue
        try:
            payload = read(path)
        except (OSError, sqlite3.Error, ValueError, KeyError) as e:
            print(f"[warn] failed to load scan cache from {path}: {e}", file=sys.stderr)
            continue
        ok, reason = _validate_scan_cache_payload(payload)
        if ok:
            break
        print(f"[info] scan cache at {path} cannot be used: {reason}", file=sys.stderr)
    else:
        return False

    _cache = dict(payload["cache"])
    _CWD_TRUTH_MAP = dict(payload["cwd_truth_map"])
    _CWD_INDEX_SEEN = set(payload["cwd_index_seen"])
    _CWD_SEQ = {k: list(v) for k, v in payload["cwd_seq"].items()}
    _CLAUDE_CURSORS.clear()
    _CLAUDE_STAMPS = dict(payload.get("claude_stamps", {}))
    _codex_session_index_mtime_ns = payload["codex_session_index_mtime_ns"]
    _DECODE_DIR_CACHE.clear()
    _saved_scan_cache = (db, payload if path == db else None)
    _scan_cache_dirty = path != db  # The dashboard imports legacy data on its next save.
    _cache_generation += 1  # a wholesale cache replacement invalidates every derived view
    return True


def save_scan_cache():
    """Flush changed cache entries under the same lock that protects scanning."""
    with _SCAN_LOCK:
        return _save_scan_cache_locked()


def _save_scan_cache_locked():
    global _scan_cache_dirty, _saved_scan_cache, _reload_scan_cache
    db = SCAN_CACHE_FILE.with_suffix(".sqlite3")
    previous_db, previous_payload = _saved_scan_cache
    if not _scan_cache_dirty and (db != previous_db or db.is_file()):
        return False
    payload = _scan_cache_payload()
    ok, reason = _validate_scan_cache_payload(payload)
    if not ok:
        print(f"[critical] save_scan_cache refused: {reason}", file=sys.stderr)
        return False
    try:
        payload["storage_generation"] = scan_cache.write(
            db, payload, previous_payload if db == previous_db else None)
        _saved_scan_cache = (db, payload)
        _scan_cache_dirty = False
        _prune_legacy_scan_cache_backups()
        return True
    except scan_cache.SnapshotChanged:
        _reload_scan_cache = True
        return False
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as e:
        print(f"[warn] failed to save scan cache to {db}: {e}", file=sys.stderr)
        return False


# ---------- JSONL tail extraction ----------
def _assistant_text(content):
    """Extract text blocks from the assistant's block array and join them into one string."""
    if not isinstance(content, list):
        return ""
    parts = []
    for b in content:
        if isinstance(b, dict) and b.get("type") == "text":
            t = b.get("text", "")
            if t:
                parts.append(t)
    return " ".join(parts)


# The prefix lists and the predicate now live in sources/claude_text.py, because the
# anchored transcript and the history index have to apply the same rule; keeping a second
# copy here is how [U#] came to count notifications that user_turn_count already excluded.
_SYSTEM_USER_PREFIXES_SKIP = SYSTEM_USER_PREFIXES_SKIP
_SYSTEM_USER_PREFIXES_EVENT = SYSTEM_USER_PREFIXES_EVENT
_is_system_user_string = is_system_user_string


# There is deliberately no helper here that takes message *content*. Whether a person said
# something is decided by the record (`isMeta`, `isCompactSummary`, the record type), and a
# function handed only the content cannot see any of it: that is how hook feedback reached a
# card preview, and how a message with a picture attached went missing from search. Whether
# a record is a human turn is `anchored_user_text(record)`; previews show
# `human_turn_text(record)`, the same verdict with a Project wake envelope unwrapped; search
# asks `human_turn_words(record)`.


def _truncate(text: str, n: int) -> str:
    text = re.sub(r"[^\S\n]+", " ", text)  # collapse spaces/tabs while keeping \n
    text = re.sub(r"\n{3,}", "\n\n", text)  # collapse consecutive blank lines to at most one
    text = text.strip()
    if len(text) > n:
        return text[:n].rstrip() + "…"
    return text


def _extract_first_user_msg(f):
    """Read forward from the file head and return the first human turn. f is at the start."""
    for _ in range(500):  # scan at most 500 lines to avoid an oversized head
        line = f.readline()
        if not line:
            break
        try:
            d = normalize_record(json.loads(line))
        except Exception:
            continue
        preview = _first_user_preview(d)
        if preview:
            return preview
    return None


def _first_user_preview(record):
    text = human_turn_text(record)
    if text:
        return {"role": "user", "text": _truncate(text, SNIPPET_MAX),
                "ts": record.get("timestamp"), "is_first": True}
    return None


def _index_cwd(cwd: str):
    """Derive the corresponding directory name from a real cwd using Claude Code's encoding rules and store it in _CWD_TRUTH_MAP."""
    if not cwd or not isinstance(cwd, str):
        return
    encoded = cwd.replace("/", "-").replace(".", "-")
    if _CWD_TRUTH_MAP.get(encoded) != cwd:
        _CWD_TRUTH_MAP[encoded] = cwd
        _DECODE_DIR_CACHE.pop(encoded, None)
        _mark_scan_cache_dirty()


def _collect_cwds(jsonl_path: Path):
    """Read the full Claude facts once and cache its order-preserving cwd history."""
    facts = _scan_claude_facts(jsonl_path, include_cwds=True)
    _set_cwd_sequence(str(jsonl_path), facts.cwds)
    return facts.cwds


def _set_cwd_sequence(key, sequence):
    if _CWD_SEQ.get(key) != sequence:
        _CWD_SEQ[key] = sequence
        _mark_scan_cache_dirty()


def _rebuild_cwd_truth_map_from_seq():
    """Rebuild the truth map from current _CWD_SEQ so deleted/rewritten jsonl files do not leave stale cwd values."""
    new_truth = {}
    for cwds in _CWD_SEQ.values():
        for cwd in cwds:
            if cwd and isinstance(cwd, str):
                encoded = cwd.replace("/", "-").replace(".", "-")
                new_truth[encoded] = cwd
    if new_truth != _CWD_TRUTH_MAP:
        _CWD_TRUTH_MAP.clear()
        _CWD_TRUTH_MAP.update(new_truth)
        _DECODE_DIR_CACHE.clear()
        _mark_scan_cache_dirty()


def _remove_cwd_index_for_path(key: str):
    _CLAUDE_CURSORS.pop(key, None)
    removed = False
    if key in _CLAUDE_STAMPS:
        del _CLAUDE_STAMPS[key]
        removed = True
    if key in _CWD_INDEX_SEEN:
        _CWD_INDEX_SEEN.remove(key)
        removed = True
    if key in _CWD_SEQ:
        del _CWD_SEQ[key]
        removed = True
    if removed:
        _mark_scan_cache_dirty()
    return removed


def _claude_transcript_paths():
    """`<project dir>/*.jsonl` under PROJECTS_DIR, as strings, in directory order.

    What `PROJECTS_DIR.iterdir()` + `glob("*.jsonl")` produced, without pathlib's per-entry
    overhead: the walk covers a few thousand directories on every scan, and a scan runs every
    few seconds while a dashboard is open.
    """
    try:
        with os.scandir(PROJECTS_DIR) as entries:
            projects = []
            for entry in entries:
                try:
                    if entry.is_dir():
                        projects.append(entry.path)
                except OSError:
                    continue
    except OSError:
        return
    for project in projects:
        try:
            with os.scandir(project) as entries:
                names = [entry.path for entry in entries if entry.name.endswith(".jsonl")]
        except OSError:
            continue
        yield from names


def _build_cwd_map(force: bool = False):
    """Scan all jsonl files to build the dir_name -> cwd reverse map and cwd sequence cache.

    Incremental mode skips files already scanned. This must run before extract_metadata so
    fallback can see ground truth and does not cache the wrong path when a cwd-less worktree
    session is extracted first.
    """
    changed, seen = {}, set()
    if not PROJECTS_DIR.exists():
        return changed, seen
    cwd_seq_changed = False
    for key in _claude_transcript_paths():
        seen.add(key)
        try:
            stamp = os.stat(key)
        except FileNotFoundError:
            continue
        cached = _cache.get(key)
        signature = _claude_stamp(stamp)
        unchanged = (
            cached is not None
            and not cached.get("parse_error")
            and cached.get("mtime") == stamp.st_mtime
            and cached.get("size") == stamp.st_size
            and _CLAUDE_STAMPS.get(key, signature) == signature
            and key in _CWD_INDEX_SEEN
        )
        if not force and unchanged:
            if key not in _CLAUDE_STAMPS:  # Adopt the legacy warm cache without rereading.
                _CLAUDE_STAMPS[key] = signature
                _mark_scan_cache_dirty()
            continue
        jsonl_path = Path(key)
        try:
            previous = _CLAUDE_CURSORS.pop(key, None)
            facts, cursor = _scan_changed_claude(jsonl_path, signature, previous)
            if signature != _claude_stamp(jsonl_path.stat()):
                continue
        except OSError:
            continue  # The previous cache entry stays in place and is retried.
        changed[key] = (signature, facts, cursor)
        if key not in _CWD_INDEX_SEEN:
            _mark_scan_cache_dirty()
        _CWD_INDEX_SEEN.add(key)
        if _CWD_SEQ.get(key) != facts.cwds:
            _set_cwd_sequence(key, facts.cwds)
            cwd_seq_changed = True
    if cwd_seq_changed:
        _rebuild_cwd_truth_map_from_seq()
    return changed, seen


def _claude_stamp(stat):
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


# ---------- project_path selection ----------
# Philosophy: the folder name is Claude Code's encoded startup cwd, a naturally stable anchor.
# Agent cd commands during a session are implementation details, not project intent. See
# docs/decisions/2026-09-05-project-path-anchor-fix.md.
_PROJECT_PATH_SHALLOW = {"/", "/Users", "/home"}


def _is_shallow_root(path: str) -> bool:
    """True for paths too shallow to be a project root: '/', the user-container dirs, and a
    bare home directory such as /Users/alice. A commonpath landing here means the cwd values
    belong to unrelated projects, so it says nothing about which project the session is.
    """
    if path in _PROJECT_PATH_SHALLOW:
        return True
    return os.path.dirname(path) in ("/Users", "/home")


def _find_anchor_from_folder(folder_name: str, cwds_seq: list):
    """Find the cwd whose encoded form equals folder_name, i.e. the user's startup cwd.
    Return None when decoding is uncertain (directory names containing '-' or '.' are ambiguous),
    so the caller can use its fallback.
    """
    if not folder_name or not folder_name.startswith("-"):
        return None
    for c in cwds_seq:
        if c.replace("/", "-").replace(".", "-") == folder_name:
            return c
    return None


def pick_project_path(folder_name: str, cwds_seq: list):
    """Choose project_path from the full jsonl cwd sequence plus folder name.

    Priority:
      1. If the last cwd is under .claude/worktrees/, keep the last cwd (worktree work-root).
      2. If there is a single cwd, use it directly.
      3. For multiple cwd values, compute commonpath and compare it with the folder anchor
         (the session's startup cwd):
           - commonpath at or under the anchor -> use commonpath (agent cd'd within the project);
           - commonpath above the anchor -> keep the anchor. The agent visited an unrelated
             directory mid-session; the startup cwd still expresses the project intent, and
             the commonpath would otherwise collapse to a shared ancestor such as the home
             directory, which is not a project at all.
      4. Without a usable anchor, use commonpath unless it is too shallow to be a project
         root, in which case fall back to the last cwd.
    """
    if not cwds_seq:
        return None
    last = cwds_seq[-1]
    if "/.claude/worktrees/" in last or "/.worktrees/" in last:
        return last
    if len(cwds_seq) == 1:
        return last
    try:
        common = os.path.commonpath(cwds_seq)
    except ValueError:
        return last
    anchor = _find_anchor_from_folder(folder_name, cwds_seq)
    if anchor:
        if common == anchor or common.startswith(anchor + "/"):
            return common
        # commonpath escaped above the startup cwd: the agent stepped outside the project.
        return anchor
    # Without an anchor, guard against a commonpath too shallow to name a project.
    if _is_shallow_root(common):
        return last
    return common


_DECODE_DIR_CACHE = {}


def _decode_project_dir(dir_name: str):
    """Decode a Claude Code project directory name.

    Encoding replaces '/' and '.' with '-' while keeping original '-' characters, making
    the three cases ambiguous. Priority:
      1. _CWD_TRUTH_MAP lookup: ground truth derived from cwd fields in historical jsonl.
      2. Filesystem disambiguation fallback: walk from '/' one directory at a time. When
         walking cannot continue, keep the confirmed ancestor and naively decode the rest.

    Names not starting with '-' are treated as non-encoded and return None.
    """
    if not dir_name.startswith("-"):
        return None
    # 1. Ground-truth lookup
    truth = _CWD_TRUTH_MAP.get(dir_name)
    if truth:
        return truth
    # 2. Filesystem disambiguation
    if dir_name in _DECODE_DIR_CACHE:
        return _DECODE_DIR_CACHE[dir_name]

    def walk(cur: Path, rem: str):
        """Return (deepest_real_path, leftover_encoded_str).
        Empty leftover means decoding fully succeeded; non-empty means no matching filesystem
        path exists after that level.
        """
        if not rem:
            return cur, ""
        try:
            children = list(cur.iterdir())
        except (FileNotFoundError, PermissionError, NotADirectoryError, OSError):
            return cur, rem
        cands = []
        for c in children:
            enc = c.name.replace(".", "-")  # keep aligned with Claude Code encoding rules
            if rem == enc:
                cands.append((c, len(enc), True))
            elif rem.startswith(enc + "-"):
                cands.append((c, len(enc), False))
        cands.sort(key=lambda x: -x[1])  # try longer prefixes first
        best = (cur, rem)  # fallback for no match at this level: current path plus all remaining text
        for c, ln, exact in cands:
            if exact:
                return c, ""
            sub = walk(c, rem[ln + 1:])
            # choose the branch with the shortest leftover, i.e. deepest walk
            if len(sub[1]) < len(best[1]):
                best = sub
                if not sub[1]:
                    break  # fully matched; exit early
        return best

    deepest, leftover = walk(Path("/"), dir_name[1:])
    if leftover:
        # The leaf disappeared; naively decode '-' as '/' because '.' and original '-' are indistinguishable.
        decoded = str(deepest / leftover.replace("-", "/"))
    else:
        decoded = str(deepest)
    _DECODE_DIR_CACHE[dir_name] = decoded
    return decoded


def _clean_custom_title(raw):
    """Normalize customTitle: trim whitespace and filter injection prefixes that can leak from Claude Code auto titles."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.startswith(("<local-command-", "<command-", "<system-reminder>")):
        return None
    return s


@dataclass(frozen=True)
class _ClaudeScanFacts:
    cwds: list
    title: Optional[str]
    external_parents: list
    turns: int  # Only zero, one and two-or-more matter for the single-turn hint.
    checked_in: bool
    head_lines: int
    head_session_id: Optional[str]
    first_user_msg: Optional[dict]
    copied_from_record_id: Optional[str] = None
    reached_own_records: bool = False

    @property
    def single_turn(self):
        return self.turns == 1 and not self.checked_in


@dataclass(frozen=True)
class _ClaudeCursor:
    stamp: list
    offset: int
    samples: bytes
    facts: _ClaudeScanFacts


_UUID_FIELD = re.compile(rb'"uuid"\s*:\s*"([^"\r\n]*)"')
_CLAUDE_TITLE = b'"type":"custom-title"'
_CLAUDE_BOUNDARY = b'"compact_boundary"'


def _prefix_samples(stream, end):
    """Witnesses for ordinary appends; an overwrite between samples plus growth can escape."""
    width = min(4096, end)
    digest = hashlib.blake2b(digest_size=16)
    for start in sorted({0, (end - width) // 2, end - width}):
        stream.seek(start)
        digest.update(stream.read(width))
    return digest.digest()


def _scan_changed_claude(path, stamp, previous):
    with open(path, "rb") as stream:
        result = None
        if (previous and previous.stamp[:2] == stamp[:2] and stamp[2] > previous.stamp[2]
                and stamp[3] >= previous.stamp[3] and stamp[4] >= previous.stamp[4]
                and _prefix_samples(stream, previous.offset) == previous.samples):
            stream.seek(previous.offset)
            result = _read_claude_facts(stream, path.stem, True, previous.facts)
        if result is None:
            stream.seek(0)
            result = _read_claude_facts(stream, path.stem, True)
        facts, offset, complete = result
        # Small transcripts already fit in the preview read. Warm an append cursor only
        # for larger ones; missing process-local cursors rebuild on the next change.
        cursor = None
        if offset and stamp[2] > TAIL_BUFFER:
            cursor = _ClaudeCursor(stamp, offset, _prefix_samples(stream, offset), complete)
        return facts, cursor


def _scan_claude_facts(jsonl_path: Path, *, include_cwds=False):
    with open(jsonl_path, "rb") as stream:
        return _read_claude_facts(stream, jsonl_path.stem, include_cwds)[0]


def _read_claude_facts(stream, session_id, include_cwds, previous=None):
    """Return facts at EOF and at the last newline. None requests a full UUID history."""
    base = previous or _ClaudeScanFacts([], None, [], 0, False, 0, None, None)
    cwds, external = dict.fromkeys(base.cwds), list(base.external_parents)
    title, turns, checked_in = base.title, base.turns, base.checked_in
    head_lines, head_id, first_user = base.head_lines, base.head_session_id, base.first_user_msg
    parent_id, reached_own = base.copied_from_record_id, base.reached_own_records
    earlier_uuids = set()
    offset, complete = stream.tell(), None

    def snapshot():
        return _ClaudeScanFacts(list(cwds), title, list(external), turns, checked_in,
                                head_lines, head_id, first_user, parent_id, reached_own)

    for line in stream:
        if not line.endswith(b"\n"):
            complete = snapshot()  # Even a valid record without a newline may still change.
        else:
            offset += len(line)
        has_title = _CLAUDE_TITLE in line
        has_boundary = _CLAUDE_BOUNDARY in line
        if has_boundary and previous is not None:
            # A newly written compaction may point at any old UUID. Rebuild the same
            # exact ownership set as a cold scan instead of retaining one UUID per row.
            return None
        if include_cwds or has_title or has_boundary:
            strict_json = True
            try:
                record = json.loads(line)
            except UnicodeDecodeError:
                strict_json = has_title = has_boundary = False
                try:
                    record = json.loads(line.decode("utf-8", errors="replace")) if include_cwds else None
                except ValueError:
                    record = None
            except ValueError:
                record = None
            if isinstance(record, dict):
                if include_cwds:
                    cwd = record.get("cwd")
                    if isinstance(cwd, str) and cwd:
                        cwds[cwd] = None
                    if turns < 2 and not checked_in:
                        if _selection_user_turn(record):
                            turns += 1
                        elif is_project_checkin(record):
                            checked_in = True
                    if strict_json and not reached_own:
                        owner = record.get("sessionId")
                        if isinstance(owner, str) and owner:
                            if head_lines == 0:
                                head_id = owner
                            if owner == session_id:
                                reached_own = True
                            elif head_id:
                                # A nested fork inherits several stamps. Keep the last
                                # one before the first row written by this session.
                                parent_id = owner
                    if head_lines < 500 and first_user is None and strict_json:
                        first_user = _first_user_preview(normalize_record(record))
                if has_title and record.get("type") == "custom-title":
                    title = _clean_custom_title(record.get("customTitle")) or title
                elif has_boundary and not has_title and record.get("subtype") == "compact_boundary":
                    parent = record.get("logicalParentUuid")
                    if (isinstance(parent, str) and parent and parent not in external
                            and parent.encode("utf-8", "ignore") not in earlier_uuids):
                        external.append(parent)
            head_lines = min(500, head_lines + 1)
        if previous is None and b'"uuid"' in line:
            earlier_uuids.update(_UUID_FIELD.findall(line))
    facts = snapshot()
    return facts, offset, complete or facts


def _scan_title_and_compactions(jsonl_path: Path):
    """Return the last title and compaction links to records outside this transcript."""
    try:
        facts = _scan_claude_facts(jsonl_path)
    except OSError:
        return None, []
    return facts.title, facts.external_parents


def _uuid_pattern(uuid):
    """Match a record that *is* this uuid, tolerating whitespace around the colon.

    Deliberately not a plain substring of the uuid: the same value also appears as
    parentUuid on the record's children, and treating that as ownership would point a
    compaction link at the wrong file.
    """
    return re.compile(rb'"uuid"\s*:\s*"' + re.escape(uuid.encode("utf-8", "ignore")) + rb'"')


def _extract_custom_title(jsonl_path: Path):
    """Return only the effective custom title; kept for callers that want nothing else."""
    return _scan_title_and_compactions(jsonl_path)[0]


def _selection_user_turn(record):
    """Whether this record is a human turn, by the one rule the reader and [U#] also use."""
    return bool(anchored_user_text(record))


def extract_metadata(jsonl_path: Path, *, scan_facts=None):
    """Read jsonl head (first user message) plus tail, then merge a conversation preview.

    Key design: collect the recent N user and assistant messages on separate tracks, then
    merge by timestamp. This prevents assistant/tool-heavy sessions from using the whole
    preview budget and pushing user input out of view.
    """
    try:
        st = jsonl_path.stat()
    except FileNotFoundError:
        return None
    size = st.st_size
    mtime = st.st_mtime

    session_id = jsonl_path.stem
    project_path = None
    last_stop_reason = None
    first_user_msg = None

    head_session_id = None
    try:
        with open(jsonl_path, "rb") as f:
            if scan_facts is not None:
                head_session_id = scan_facts.head_session_id
                first_user_msg = scan_facts.first_user_msg
            else:
                # 0) The very first record's sessionId. A rewind or resume re-stamps every copied
                # record with the new id, so head == filename; a fork does not, so a head that
                # disagrees with the filename is the one fork signature visible in the file alone.
                try:
                    head = json.loads(f.readline() or b"{}")
                    if isinstance(head, dict) and isinstance(head.get("sessionId"), str):
                        head_session_id = head["sessionId"] or None
                except Exception:
                    head_session_id = None
                f.seek(0)
                # 1) Read the file head first to capture the first user message as the opener
                first_user_msg = _extract_first_user_msg(f)
                if head_session_id and head_session_id != session_id:
                    scan_facts = _scan_claude_facts(jsonl_path, include_cwds=True)

            # 2) Then read the tail
            if size > TAIL_BUFFER:
                f.seek(-TAIL_BUFFER, os.SEEK_END)
                f.readline()  # Drop the possibly incomplete first line
                tail_bytes = f.read()
            else:
                f.seek(0)
                tail_bytes = f.read()
    except Exception as e:
        print(f"[warn] read failed {jsonl_path}: {e}", file=sys.stderr)
        return {
            "id": session_id,
            "project_path": "",
            "jsonl_path": str(jsonl_path),
            "mtime": mtime,
            "mtime_iso": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(),
            "size": size,
            "recent_msgs": [],
            "last_stop_reason": None,
            "parse_error": str(e),
        }

    tail_text = tail_bytes.decode("utf-8", errors="replace")
    lines = [l for l in tail_text.split("\n") if l.strip()]

    # A persisted CLI branch selection also governs previews and turn counts.
    selected_branch = False
    if '"last-prompt"' in tail_text:
        selected_branch = claude_history.rewind_status(jsonl_path)['status'] == 'selected'
        if selected_branch:
            rows = [row for _, row in claude_history.records(jsonl_path)]
            lines = [json.dumps(row) for row in rows]
            first_user_msg = next(({'role': 'user',
                'text': _truncate(human_turn_text(row), SNIPPET_MAX),
                'ts': row.get('timestamp')} for row in rows
                if anchored_user_text(row)), None)

    # Count real user turns to detect claude -p one-shot sessions, which have only the head
    # user message. When tail covers the whole file (size <= TAIL_BUFFER), the count is exact;
    # otherwise the file is large enough to be multi-turn, so clamp to 2 to avoid one-shot
    # misclassification. tool_result array content and command/system-reminder injections do not count.
    # A Project worker the coordinator checked in on took more than its head message, even
    # when the person spoke once: a check-in is no human turn, and no one-shot run either.
    user_turn_count = 0
    checked_in = False
    for line in lines:
        try:
            d = normalize_record(json.loads(line))
        except ValueError:
            continue
        if _selection_user_turn(d):
            user_turn_count += 1
        elif is_project_checkin(d):
            checked_in = True
    single_turn = user_turn_count == 1 and not checked_in
    if size > TAIL_BUFFER and not selected_branch:
        if user_turn_count < 2 and not checked_in:
            try:
                if scan_facts is None:
                    scan_facts = _scan_claude_facts(jsonl_path, include_cwds=True)
                single_turn = scan_facts.single_turn
            except OSError:
                single_turn = None
        user_turn_count = max(user_turn_count, 2)

    # Track separately: take the last N user and assistant messages independently
    tail_users = []
    tail_asts = []

    for line in reversed(lines):
        try:
            d = normalize_record(json.loads(line))
        except Exception:
            continue
        t = d.get("type")
        if project_path is None:
            cwd = d.get("cwd")
            if cwd:
                project_path = cwd
                _index_cwd(cwd)  # also build the reverse table for cwd-less sibling sessions in the same scan batch
        if last_stop_reason is None and t == "assistant":
            last_stop_reason = d.get("message", {}).get("stop_reason")

        if t == "assistant" and len(tail_asts) < RECENT_ASSISTANT_N:
            text = _assistant_text(d.get("message", {}).get("content"))
            if text:
                tail_asts.append({
                    "role": "assistant",
                    "text": _truncate(text, SNIPPET_MAX),
                    "ts": d.get("timestamp"),
                })
        elif t == "user" and len(tail_users) < RECENT_USER_N:
            text = human_turn_text(d)
            if text:
                tail_users.append({
                    "role": "user",
                    "text": _truncate(text, SNIPPET_MAX),
                    "ts": d.get("timestamp"),
                })

        # Stop once both quotas are full
        if len(tail_users) >= RECENT_USER_N and len(tail_asts) >= RECENT_ASSISTANT_N:
            break

    # QA third track: scan the tail forward to pair AskUserQuestion tool_use with tool_result,
    # then keep the most recent RECENT_QA_N. This is a separate pass rather than part of the
    # reversed loop because QA spans two jsonl rows, so forward pairing is simpler. If
    # TAIL_BUFFER cuts an incomplete pair, drop it silently instead of displaying or crashing.
    qa_pending_meta = {}
    tail_qas = []
    for line in lines:
        try:
            d = normalize_record(json.loads(line))
        except Exception:
            continue
        tt = d.get("type")
        if tt == "assistant":
            content = d.get("message", {}).get("content")
            if isinstance(content, list):
                for b in content:
                    if (isinstance(b, dict) and b.get("type") == "tool_use"
                            and b.get("name") == "AskUserQuestion"):
                        qa_pending_meta[b.get("id", "")] = {
                            "input": b.get("input", {}),
                            "ts": d.get("timestamp", ""),
                        }
        elif tt == "user":
            msg_content = d.get("message", {}).get("content")
            if isinstance(msg_content, list):
                for b in msg_content:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        tid = b.get("tool_use_id", "")
                        if tid in qa_pending_meta:
                            pinfo = qa_pending_meta.pop(tid)
                            qa_unit = _build_qa_unit(
                                pinfo["input"], d.get("toolUseResult"))
                            if qa_unit:
                                tail_qas.append({
                                    "role": "qa",
                                    "ts": pinfo["ts"],
                                    "text": _format_qa_preview(qa_unit, SNIPPET_MAX),
                                })
                                if len(tail_qas) > RECENT_QA_N:
                                    tail_qas = tail_qas[-RECENT_QA_N:]

    # Upgrade project_path by reselecting from the full cwd sequence cached by _build_cwd_map,
    # correcting for cd drift. The reversed tail only sees 300KB and may miss early cwd values;
    # pick_project_path sees the full sequence.
    folder_name = jsonl_path.parent.name
    cwd_seq = _CWD_SEQ.get(str(jsonl_path))
    if cwd_seq:
        picked = pick_project_path(folder_name, cwd_seq)
        if picked:
            project_path = picked

    if project_path is None:
        decoded = _decode_project_dir(folder_name)
        project_path = decoded if decoded else folder_name

    # Merge the tail by timestamp ascending (old to new)
    all_tail = tail_users + tail_asts + tail_qas
    all_tail.sort(key=lambda m: m.get("ts") or "")

    if scan_facts is None:
        custom_title, compaction_parents = _scan_title_and_compactions(jsonl_path)
    else:
        custom_title, compaction_parents = scan_facts.title, scan_facts.external_parents

    # Prepend first_user_msg unless it is already in tail_users for a short session
    recent_msgs = []
    if first_user_msg:
        tail_user_ts = {m.get("ts") for m in tail_users}
        if first_user_msg.get("ts") not in tail_user_ts:
            recent_msgs.append(first_user_msg)
    recent_msgs.extend(all_tail)

    return {
        "id": session_id,
        "project_path": project_path,
        "jsonl_path": str(jsonl_path),
        "mtime": mtime,
        "mtime_iso": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(),
        "size": size,
        "recent_msgs": recent_msgs,
        **activity_fields((m.get("ts") for m in recent_msgs
                           if m.get("role") in ("user", "assistant")), mtime),
        "last_stop_reason": last_stop_reason,
        "user_turn_count": user_turn_count,
        "single_turn": single_turn,
        "custom_title": custom_title,
        "head_session_id": head_session_id,
        "copied_from_record_id": scan_facts.copied_from_record_id if scan_facts else None,
        "compaction_parent_uuids": compaction_parents,
    }


# ---------- Conversation extraction ----------
def _tool_input_summary(name, inp):
    """Generate a one-line summary of tool call input."""
    if not isinstance(inp, dict):
        return str(inp)[:CONV_TOOL_INPUT_MAX]
    if name in ('Read', 'Write'):
        return inp.get('file_path', '')
    if name == 'Edit':
        return inp.get('file_path', '')
    if name == 'Bash':
        return (inp.get('command') or '')[:CONV_TOOL_INPUT_MAX]
    if name == 'Grep':
        p = inp.get('pattern', '')
        d = inp.get('path', '')
        return f'{p}' + (f' in {d}' if d else '')
    if name == 'Glob':
        return inp.get('pattern', '')
    if name == 'Agent':
        return inp.get('description', '') or (inp.get('prompt') or '')[:100]
    if name in ('TaskCreate', 'TaskUpdate'):
        return inp.get('description', '') or inp.get('id', '')
    if name == 'Skill':
        return inp.get('skill', '')
    parts = []
    for k, v in list(inp.items())[:3]:
        parts.append(f'{k}={str(v)[:80]}')
    return ', '.join(parts)[:CONV_TOOL_INPUT_MAX]


def _truncate_conv(text, max_chars):
    """Truncate text, keeping the head."""
    if not text or len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip() + ' …'


# The parser moved to sources/claude_events.py so the anchored transcript renders the same
# events the reader does; these names stay for the call sites below and for tests.
_extract_inner_xml = claude_events.extract_inner_xml
_parse_system_event = claude_events.parse_system_user_event


def _truncate_tool_result(text, max_chars):
    """Truncate tool result, keeping head and tail."""
    if not text or len(text) <= max_chars:
        return text
    head = int(max_chars * 0.65)
    tail = max_chars - head - 25
    if tail < 50:
        return text[:max_chars].rstrip() + ' …'
    return text[:head].rstrip() + '\n⋯ truncated ⋯\n' + text[-tail:].lstrip()


# ---------- QA (AskUserQuestion) parsing ----------
# QA is a converged-conversation subtype at the same level as USER / ASSISTANT, not a truncated tool_result.
# Input = assistant tool_use(AskUserQuestion).input; output = the user jsonl row toolUseResult.

_build_qa_unit = claude_messages.build_qa


def _format_qa_transcript(qa_unit):
    """Render a QA unit as an export markdown block.

    When matched, omit option descriptions to save tokens. For Other, keep descriptions so
    the handoff agent can see what the user rejected. Answers are never truncated.
    """
    lines = []
    for q in qa_unit['questions']:
        lines.append(f"Q: {q['question']}")
        is_other = q['matched_option'] is None and q['answer']
        for i, opt in enumerate(q['options']):
            letter = chr(ord('A') + i)
            lines.append(f"  [{letter}] {opt['label']}")
            if is_other and opt['description']:
                lines.append(f"      {opt['description']}")
        if q['answer']:
            if q['matched_option'] is not None:
                letter = chr(ord('A') + q['matched_option'])
                lines.append(f"→ {letter} (selected): {q['answer']}")
            else:
                lines.append(f"→ Other: {q['answer']}")
        else:
            lines.append("→ (no answer)")
        lines.append("")
    return '\n'.join(lines).rstrip()


def _format_qa_preview(qa_unit, max_chars):
    """Render a compact QA preview: one Q line plus one A line, merging multiple questions."""
    parts = []
    for q in qa_unit['questions']:
        ans = q['answer'] or '(no answer)'
        is_other = q['matched_option'] is None and q['answer']
        prefix = '↳ Other: ' if is_other else '↳ '
        parts.append(f"Q: {q['question']}\n{prefix}{ans}")
    return _truncate('\n\n'.join(parts), max_chars)


def file_fingerprint(path) -> str:
    """Change signal for a session file and its observed history references.

    Taken *before* the file is parsed, so a write that lands mid-parse is still reported as a
    change on the next poll — the fingerprint can lag behind the content, never run ahead of it.
    """
    if codex_source.is_codex_path(path):
        from sources import codex_history
        return codex_history.fingerprint(path)
    if Path(PROJECTS_DIR).resolve() in Path(path).resolve().parents:
        return claude_history.describe(path)['history_fingerprint']
    if ag_source.is_antigravity_path(path):
        return ag_source.source_fingerprint(Path(path))
    st = os.stat(path)
    version = f"{st.st_mtime_ns}:{st.st_size}"
    return version


CONV_HARNESS_NOTE_MAX = 300
_BRANCH_SUMMARIES = OrderedDict()
_BRANCH_SUMMARY_LOCK = threading.Lock()


_BRANCH_VOICE_MARKER = re.compile(r"^[ \t]*<!--[ \t]*(?:reply(?:[ \t]+[0-9]+)?|attach)[ \t]*-->[ \t]*$", re.M)
_BRANCH_VOICE_REF = re.compile(r"<ref>\r?\n.*?\r?\n</ref>", re.S)
_BRANCH_QUOTED_REPLY = re.compile(r"\A(?:[ \t]*>[^\n]*(?:\n|$))+(?:[ \t]*\r?\n)*")
_BRANCH_CODE_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def _branch_preview(turn, length):
    if not turn.get("branch_user_verified", True):
        return ""
    text = turn.get("text", "")
    if not _BRANCH_VOICE_MARKER.match(text.lstrip()):
        return text[:length]
    # Only a known, standalone voice marker identifies the wrapper. Inside it,
    # quoted blocks have tag-delimited newlines; inline XML and code stay intact.
    pieces, prose, fence = [], [], ""
    reply_header = False

    def flush():
        value = _BRANCH_VOICE_REF.sub("", "".join(prose))
        if reply_header:
            value = _BRANCH_QUOTED_REPLY.sub("", value.lstrip("\r\n"))
        pieces.append(value)
        prose.clear()

    for line in text.splitlines(keepends=True):
        marker = _BRANCH_CODE_FENCE.match(line)
        if marker and not fence:
            flush()
            reply_header = False
            fence = marker[1]
            pieces.append(line)
        elif fence:
            pieces.append(line)
            if marker and line.strip() == marker[1] and marker[1].startswith(fence):
                fence = ""
        elif _BRANCH_VOICE_MARKER.fullmatch(line.rstrip("\r\n")):
            flush()
            reply_header = "reply" in line
        else:
            prose.append(line)
    flush()
    return "".join(pieces).strip()[:length]


def _message_anchor(index, turn):
    # Pin the displayed turn even if more messages arrive or the record is rewritten.
    content = json.dumps([turn.get('ts'), turn.get('text')], ensure_ascii=True)
    digest = hashlib.sha256(content.encode('ascii')).hexdigest()[:24]
    return f"{index}-{digest}"


def _resolve_message_anchor(turns, anchor):
    match = re.fullmatch(r"([0-9]{1,9})-[0-9a-f]{24}", anchor)
    if match:
        index = int(match[1])
        users = (turn for turn in turns if turn['type'] == 'user')
        for i, turn in enumerate(users):
            if i == index:
                return i if _message_anchor(i, turn) == anchor else None
    return None


def branch_summary(conv):
    users = [t for t in conv['turns'] if t['type'] == 'user']
    index = conv.get('fork_user_index')
    first = users[index] if type(index) is int and 0 <= index < len(users) else {}
    # Use the inherited prefix actually visible in this child. Its parent's
    # current tail can include work that happened long after the fork.
    shared = next((users[i] for i in range(index - 1, -1, -1)
                   if not users[i].get('branch_user_notice')), {}) if first else {}
    last_index = next((i for i in range(len(users) - 1, -1, -1)
                       if not users[i].get('branch_user_notice')), None)
    last = users[last_index] if last_index is not None else {}
    latest = _branch_preview(last, 500)
    return {'id': conv['id'], 'latest': latest,
            'latest_anchor': _message_anchor(last_index, last) if latest else None,
            'latest_verified': last.get('branch_user_verified', True) and bool(latest or not last),
            'first': _branch_preview(first, 180), 'shared': _branch_preview(shared, 180)}


def extract_conversation(jsonl_path, include_rewound=False, with_lines=False):
    """Present the shared Claude message model as browser turns.

    `with_lines` stamps each turn with the physical line of the entry that produced it, for
    a caller that joins turns to row-level facts (the conversation window tags).
    """
    model = claude_messages.read(jsonl_path, include_rewound=include_rewound)
    turns, suppressed = [], set()
    errors = claude_events.ApiErrorRun()

    def close_error_run():
        if errors.count:
            errors.slot['text'] = errors.summary()
            errors.slot['retries'] = errors.count
            errors.clear()

    # A copied prefix retains its source record's sessionId. Require the
    # transition and a stamp on every human row before the first child turn.
    saw_inherited = child_started = False
    first_child_user = None
    user_count = 0
    boundary_valid = not include_rewound
    stamped, entry_line = 0, None
    for entry in model['records']:
        if with_lines:
            for turn in turns[stamped:]:
                turn.setdefault('line', entry_line)
            stamped, entry_line = len(turns), entry['line']
        owner = entry['session_id']
        if owner == jsonl_path.stem:
            child_started = True
        elif owner:
            saw_inherited = True
            if child_started:
                boundary_valid = False
        body = entry.get('body') or {}
        side_notice = body.get('kind') == 'user' and body['text'].lstrip().startswith('<side-sessions-event>')
        if body.get('kind') == 'user':
            if first_child_user is None and not side_notice:
                if not owner:
                    boundary_valid = False
                elif owner == jsonl_path.stem and saw_inherited:
                    first_child_user = user_count
            user_count += 1
        kind, ts = entry['kind'], entry['timestamp']
        if kind == 'api_error':
            if errors.matches(entry['text']) and turns and turns[-1] is errors.slot:
                errors.extend(ts)
            else:
                close_error_run()
                slot = {'type': 'api_error', 'text': entry['text'], 'retries': 1, 'ts': ts}
                turns.append(slot)
                errors.open(entry['text'], ts, slot)
        elif kind == 'relay':
            event = entry['event']
            turns.append({**event, 'text': _truncate_conv(event['text'], CONV_USER_MAX), 'ts': ts})
        elif kind in ('notification', 'queued_input', 'compact_summary'):
            turn = {'type': 'system_notification' if kind == 'notification' else kind,
                    'text': _truncate_conv(entry['text'], CONV_USER_MAX), 'ts': ts}
            if kind == 'notification':
                turn['delivered'] = entry['delivered']
            turns.append(turn)
            if entry.get('suppressed'):
                suppressed.add(id(turn))
        elif kind == 'assistant':
            text_parts = []
            for block in entry['blocks']:
                if block['kind'] == 'text':
                    text_parts.append(block['text'])
                elif block['kind'] == 'tool':
                    message = block['message']
                    if 'spawn' in block:
                        turns.append({'type': 'subagent_spawn', 'name': block['spawn']['name'],
                                      'description': _truncate_conv(block['spawn']['description'], 500), 'ts': ts})
                    elif message and message['audience'] == 'session':
                        turn = {'type': 'tool', 'name': block['name'],
                                'summary': _tool_input_summary(block['name'], block['input']),
                                'message': message['text'],
                                'message_context': json.dumps(message['context'], ensure_ascii=False), 'ts': ts}
                        if block['receipt'] is not None:
                            receipt = block['receipt']
                            turn.update(result=_truncate_tool_result(receipt['text'], CONV_TOOL_RESULT_MAX),
                                        is_error=receipt['is_error'])
                        turns.append(turn)
                    elif message:
                        text_parts.append(message['text'])
            if text_parts:
                turns.append({'type': 'assistant',
                              'text': _truncate_conv('\n'.join(text_parts), CONV_ASSISTANT_MAX), 'ts': ts})
        elif kind == 'user_record':
            for result in entry['results']:
                call, receipt = result['call'], result['receipt']
                message = call['message'] if call else None
                if call and ('spawn' in call or (message and (
                        message['audience'] == 'session' or message['kind'] == 'CHANNEL_REPLY'))):
                    continue
                if receipt['qa']:
                    turns.append({'type': 'qa', 'questions': receipt['qa']['questions'],
                                  'ts': call['timestamp']})
                    continue
                summary = (f"tool_use_id={call['id']}" if message else
                           _tool_input_summary(call['name'], call['input']) if call else '')
                turns.append({'type': 'tool', 'name': call['name'] if call else '?',
                              'summary': summary, 'ts': call['timestamp'] if call else ts,
                              'result': _truncate_tool_result(receipt['text'], CONV_TOOL_RESULT_MAX),
                              'is_error': receipt['is_error']})
            body = entry['body']
            if body is None:
                continue
            if body['kind'] == 'event':
                event = body['event']
                turns.append({**event, 'text': _truncate_conv(event['text'], CONV_USER_MAX), 'ts': ts})
            elif body.get('resume_note'):
                turns.append({'type': 'system_notification', 'text': 'Continue from where you left off', 'ts': ts})
            elif body['kind'] == 'harness_note':
                turns.append({'type': 'system_notification', 'kind': 'harness_note',
                              'text': _truncate_conv(body['text'], CONV_HARNESS_NOTE_MAX), 'ts': ts})
            else:
                turn = {'type': body['kind'], 'text': _truncate_conv(body['text'], CONV_USER_MAX), 'ts': ts}
                if side_notice:
                    turn['branch_user_notice'] = True
                turns.append(turn)
    close_error_run()
    if with_lines:
        for turn in turns[stamped:]:
            turn.setdefault('line', entry_line)
    titles = [title for raw in model['custom_titles'] if (title := _clean_custom_title(raw))]
    return {
        'id': jsonl_path.stem,
        'project_path': model['project_path'],
        'total_lines': claude_history.summary(jsonl_path)['physical_lines'],
        'turns': [turn for turn in turns if id(turn) not in suppressed],
        'fork_user_index': first_child_user if boundary_valid else None,
        'custom_title': titles[-1] if titles else None,
        'source': 'claude',
        'include_rewound': include_rewound,
        'jsonl_path': str(jsonl_path),
        **claude_history.describe(jsonl_path),
    }


# Parsed Claude conversations. Opening a long Session parses every record of its file (about
# 2 s for an 80,000-line file); opening it again, in a second tab, or in the full page after the
# overlay reuses the parse while the file's own stat signature holds. Only the comparison with
# sibling files (claude_history.describe, memoized separately) is redone per request: a sibling
# growing must not throw away the parse of a file that did not change. Bounded by the text held.
_CONVERSATIONS = OrderedDict()  # (path, signature, include_rewound, with_lines) -> (weight, body)
_CONVERSATIONS_LOCK = threading.Lock()
CONVERSATION_CACHE_CHARS = 48_000_000
conversation_cache_stats = {"parsed": 0, "reused": 0}


def _conversation_weight(conv):
    return sum(len(turn.get("text") or "") + 200 for turn in conv["turns"])


def _cached_conversation(jsonl, include_rewound, with_lines):
    """`extract_conversation` through the cache. The caller owns the dict and its turns."""
    path = Path(jsonl).resolve()
    signature = tuple(history_index.signature(path))
    key = (str(path), signature, include_rewound, with_lines)
    with _CONVERSATIONS_LOCK:
        found = _CONVERSATIONS.get(key)
        if found is not None:
            _CONVERSATIONS.move_to_end(key)
    if found is None:
        body = _read_while_written(
            lambda: extract_conversation(jsonl, include_rewound=include_rewound,
                                         with_lines=with_lines))
        conversation_cache_stats["parsed"] += 1
        weight = _conversation_weight(body)
        # Keep the parse only if the file did not move while it was read, so a cached body is
        # never newer or older than the signature it is filed under.
        if weight <= CONVERSATION_CACHE_CHARS and tuple(history_index.signature(path)) == signature:
            with _CONVERSATIONS_LOCK:
                _CONVERSATIONS[key] = (weight, body)
                total = sum(w for w, _ in _CONVERSATIONS.values())
                while total > CONVERSATION_CACHE_CHARS and len(_CONVERSATIONS) > 1:
                    total -= _CONVERSATIONS.popitem(last=False)[1][0]
    else:
        body = found[1]
        conversation_cache_stats["reused"] += 1
    # Everything but the comparison with sibling files is read from this file alone; that
    # comparison is taken fresh (it replaces the cached copy's keys in place). Handlers stamp
    # window tags onto turns and request fields onto the dict, so they get copies.
    return {**body, "turns": [dict(turn) for turn in body["turns"]],
            **claude_history.describe(jsonl)}


_TRANSCRIPT_EVENT_LABELS = {
    'system_notification': 'NOTIFICATION',
    'bash_output': 'BASH-OUTPUT',
    'teammate_message': 'TEAMMATE',
}


def _transcript_event_block(event):
    label = _TRANSCRIPT_EVENT_LABELS.get(event['type'], 'SYSTEM')
    return f'## {label}\n{event["text"]}\n'


def extract_transcript(jsonl_path: Path, with_parent=False) -> str:
    """Present the shared Claude model as Markdown, retaining authored text in full.

    A side chat holds its own records under a pointer to its parent (sources/side_chat.py).
    """
    aside = side_chat.describe(jsonl_path, "claude")
    own_only = bool(aside and aside["verified"] and not with_parent)
    body, model = transcript_body(
        jsonl_path, records=side_chat.own_records(jsonl_path, aside) if own_only else None)
    project_path = model['project_path']
    total_lines = claude_history.summary(jsonl_path)['physical_lines']

    header = (f'# Session {jsonl_path.stem}\n'
              f'Project: {project_path or "(unknown)"}\n'
              f'Raw lines: {total_lines}\n\n')
    history = claude_history.describe(jsonl_path)
    if aside:
        header += side_chat.preface(aside, with_parent) + '\n\n'
    if own_only:
        history['source_files'] = side_chat.own_overlap(jsonl_path, aside, history['source_files'])
    header += ('History: selected file only; shared history does not establish '
               'continuation or fork. Other source branches are not merged.\n')
    for source in history.get('source_files', []):
        header += (f"Source ({source['relation']}): Session {source['session_id']} "
                   f"{source['path']} [L{source['first_line']}-L{source['last_line']}]\n")
    return header + '\n' + body


def transcript_body(jsonl_path: Path, records=None):
    """`(markdown, model)`: one record's Markdown blocks, or those of the given selected rows."""
    model = claude_messages.read(jsonl_path, records=records)
    out_blocks, suppressed = [], set()
    errors = claude_events.ApiErrorRun()

    def close_error_run():
        if errors.count:
            out_blocks[errors.slot] = '## CONNECTION-ERROR\n%s\n' % errors.summary()
            errors.clear()

    for entry in model['records']:
        kind = entry['kind']
        if kind == 'api_error':
            if errors.matches(entry['text']) and errors.slot == len(out_blocks) - 1:
                errors.extend(entry['timestamp'])
            else:
                close_error_run()
                out_blocks.append('## CONNECTION-ERROR\n%s\n' % entry['text'])
                errors.open(entry['text'], entry['timestamp'], len(out_blocks) - 1)
        elif kind == 'relay':
            out_blocks.append(_transcript_event_block(entry['event']))
        elif kind in ('notification', 'queued_input', 'compact_summary'):
            label = {'notification': 'NOTIFICATION', 'queued_input': 'QUEUED-INPUT',
                     'compact_summary': 'COMPACTION SUMMARY'}[kind]
            if kind == 'notification' and not entry['delivered']:
                label += ' (queued, delivery not confirmed)'
            elif kind == 'queued_input':
                label += ' (delivery not confirmed)'
            if entry.get('suppressed'):
                suppressed.add(len(out_blocks))
            out_blocks.append(f"## {label}\n{entry['text']}\n")
        elif kind == 'assistant':
            text_parts = []
            for block in entry['blocks']:
                if block['kind'] == 'text':
                    text_parts.append(block['text'])
                elif block['kind'] == 'tool' and block['message']:
                    message = block['message']
                    if message['audience'] == 'session':
                        context = json.dumps(message['context'], ensure_ascii=False)
                        out_blocks.append(f"## SESSION MESSAGE (tool_use_id={block['id']}; {context})\n{message['text']}\n")
                    else:
                        text_parts.append(message['text'])
            if text_parts:
                out_blocks.append('## ASSISTANT\n' + '\n'.join(text_parts) + '\n')
        elif kind == 'user_record':
            for item in entry['results']:
                call, receipt = item['call'], item['receipt']
                if receipt['qa']:
                    out_blocks.append('## QA\n' + _format_qa_transcript(receipt['qa']) + '\n')
                    continue
                result = receipt['text'].strip()
                if len(result) > TRANSCRIPT_TOOL_RESULT_MAX:
                    n = TRANSCRIPT_TOOL_RESULT_MAX
                    lines = result.count('\n') + 1
                    result = result[:n].rstrip() + f' …[+{len(result)-n} chars, ~{lines} lines]'
                err_tag = ' [ERROR]' if receipt['is_error'] else ''
                if call:
                    summary = (f"tool_use_id={call['id']}" if call['message'] and
                               call['message']['audience'] == 'session' else
                               _tool_input_summary(call['name'], call['input']))
                    head = f"[tool: {call['name']}({summary})]{err_tag}"
                else:
                    head = f"[tool: ?()]{err_tag}"
                out_blocks.append(head + ('\n' + result + '\n' if result else '\n'))
            body = entry['body']
            if body is None:
                continue
            if body['kind'] == 'event':
                out_blocks.append(_transcript_event_block(body['event']))
            elif body['kind'] == 'harness_note':
                out_blocks.append('## SYSTEM\n%s\n' % _truncate_conv(body['text'], CONV_HARNESS_NOTE_MAX))
            else:
                out_blocks.append('## %s\n%s\n' % (body['kind'].upper(), body['text']))
    close_error_run()
    out_blocks = [block for i, block in enumerate(out_blocks) if i not in suppressed]
    return '\n'.join(out_blocks), model


# Reader budgets for a handoff, in characters. Web: what a chat window reliably takes when
# pasted. Local: a file a tool on this machine reads. See sources/handoff.py and
# docs/decisions/2026-11-30-handoff-version.md.
HANDOFF_WEB_BUDGET = handoff.DEFAULT_BUDGET
HANDOFF_LOCAL_BUDGET = 300_000
_SOURCE_LABELS = {"claude": "Claude Code", "codex": "Codex", "kimi": "Kimi Code", "pi": "Pi",
                  "antigravity": "Antigravity", "devin": "Devin"}


def markdown_transcript(jsonl_path: Path, with_parent=False) -> str:
    """The human-readable Markdown export for any source.

    `with_parent` keeps the parent's part of a side chat; it changes nothing else.
    """
    if devin_source.is_devin_path(jsonl_path):
        return devin_source.extract_transcript(jsonl_path)
    if codex_source.is_codex_path(jsonl_path):
        return codex_source.extract_transcript(jsonl_path, with_parent=with_parent)
    if ag_source.is_antigravity_path(jsonl_path):
        return ag_source.extract_transcript(jsonl_path)
    if kimi_source.is_kimi_path(jsonl_path):
        return kimi_source.extract_transcript(jsonl_path)
    if pi_source.is_pi_path(jsonl_path):
        return pi_source.extract_transcript(jsonl_path)
    return extract_transcript(jsonl_path, with_parent=with_parent)


def anchored_body(jsonl_path: Path, with_parent=False):
    """(source, anchored transcript body) for any source, without the download header."""
    if devin_source.is_devin_path(jsonl_path):
        return "devin", devin_source.render_context(jsonl_path)
    if codex_source.is_codex_path(jsonl_path):
        return "codex", anchored_transcript.render_codex(jsonl_path, with_parent=with_parent)
    if ag_source.is_antigravity_path(jsonl_path):
        return "antigravity", anchored_transcript.render_antigravity(jsonl_path)
    if kimi_source.is_kimi_path(jsonl_path):
        return "kimi", anchored_transcript.render_kimi(jsonl_path)
    if pi_source.is_pi_path(jsonl_path):
        return "pi", anchored_transcript.render_pi(jsonl_path)
    return "claude", anchored_transcript.render_claude(jsonl_path, with_parent=with_parent)


def anchored_download(jsonl_path: Path, with_parent=False):
    """(source, anchored transcript with its self-describing header).

    The header goes on the download artifact only, never into the render body, which keeps
    byte-level parity with the offline pipeline. Devin's renderer carries its own header.
    """
    src, body = anchored_body(jsonl_path, with_parent)
    if src == "devin":
        return src, body
    quoted = "" if with_parent else side_chat.quoted_exchange(side_chat.describe(jsonl_path, src))
    header = anchored_transcript.digest_header(jsonl_path, src, with_parent=with_parent)
    return src, "\n\n".join(part for part in (header, quoted, body) if part or part is body)


def conversation_window(target):
    """`(window, facts, part index)` for a target in a Claude conversation saved as several records.

    `target` is a record id or a conversation id; a conversation id addresses its current
    record. Anything else -- a single-record session, another source, a member whose file
    is gone, a read that fails -- answers `(None, facts, None)`, and callers keep their
    single-record behaviour. See sources/claude_window.py.
    """
    # A record id is tried first and is never overridden: a conversation linked by compaction
    # alone takes its first record's id as its conversation id, and that id still names the record.
    record_id = target if conversation_for_record(target) else (conversation_index().get(target) or target)
    facts = conversation_for_record(record_id)
    records = (facts or {}).get("conversation_records") or []
    if len(records) < 2:
        return None, facts, None
    members, projects = [], Path(PROJECTS_DIR).resolve()
    for record in records:
        path = _find_jsonl(record["id"], resolve_conversation=False)
        if path is None or not Path(path).is_file() or projects not in Path(path).resolve().parents:
            return None, facts, None
        members.append({"id": record["id"], "relation": record.get("relation"), "path": path})
    try:
        window = claude_window.build(members)
    except (OSError, ValueError):
        return None, facts, None
    index = next((i for i, record in enumerate(records) if record["id"] == record_id), len(records) - 1)
    return window, facts, index


def export_window(sid, qs, with_parent=False):
    """The window an export covers, or None for a single-record export.

    A conversation id exports its whole window; a record id exports exactly that record.
    `scope=record` / `scope=window` override the default either way.
    """
    scope = (qs.get("scope") or [""])[0]
    if scope == "record":
        return None, None
    # Only an id that names no record reads as the whole conversation by default; an id that is
    # both (a conversation linked by compaction alone) keeps naming its record.
    is_conversation_id = (conversation_index().get(sid) not in (None, sid)
                          and not conversation_for_record(sid))
    if scope != "window" and not is_conversation_id:
        return None, None
    window, facts, _ = conversation_window(sid)
    if window is None:
        return None, None
    return (window if with_parent else claude_window.own_part(window),
            (facts or {}).get("conversation_id"))


class ExportRefused(ValueError):
    """The request asks for something this session does not have (HTTP 400)."""


def wants_parent(jsonl_path, qs):
    """Whether an export was asked to include a side chat's parent (`with_parent=1`).

    Refused for a session that is not a side chat: a parameter accepted and then ignored would
    pass for an answer.
    """
    if (qs.get("with_parent") or ["0"])[0] not in ("1", "true", "yes"):
        return False
    source = ("codex" if codex_source.is_codex_path(jsonl_path) else
              "claude" if Path(PROJECTS_DIR).resolve() in Path(jsonl_path).resolve().parents else None)
    if not side_chat.describe(jsonl_path, source):
        raise ExportRefused("with_parent only applies to a side chat")
    return True


def session_handoff(sid, jsonl_path, qs, reader):
    """`(masked text, info, masked count, window)`: one session's handoff, for the page or a file."""
    with_parent = wants_parent(jsonl_path, qs)
    window, conversation_id = export_window(sid, qs, with_parent)
    text, info = (window_handoff_text(window, conversation_id, reader, with_parent) if window is not None
                  else handoff_text(jsonl_path, reader, with_parent))
    text, masked = redact.mask(text)
    return text, info, masked, window


def handoff_headers(text, info, masked, window):
    """What a handoff did to the session, for the page to say (`/handoff`, `/export`)."""
    return {
        "X-Handoff-Mode": info["mode"],
        "X-Handoff-Chars": str(len(text)),
        "X-Full-Chars": str(info["full_chars"]),
        "X-Handoff-Recent": str(info.get("recent") or ""),
        "X-Handoff-Turns": str(info.get("turns") or ""),
        "X-Redacted": str(masked),
        "X-Window-Parts": str(len(window.parts) if window is not None else 1),
    }


def _export_dir():
    """Where the page saves exported files: beside the state file in use, so it follows a rebind."""
    return STATE_FILE.parent / "exports"


def export_file_name(title, sid, *variants):
    """`<title>-<session id>[-variant].txt`, safe to paste into a prompt or a shell.

    The name says which session and which variant, never when: exporting again replaces the
    same file with the newer text instead of piling up copies, and the path stays good.
    """
    def safe(value):
        return re.sub(r"[^\w.]+", "-", str(value or "")).strip("-._")
    stem = "-".join(part for part in (safe(title)[:50].strip("-._"), safe(sid)[:80], *variants) if part)
    return f"{stem}.txt"


def save_export(text, name):
    """Write one export for this user only and return its path; a partial file is never visible."""
    folder = _export_dir()
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    data = text.encode("utf-8")
    handle, temporary = tempfile.mkstemp(dir=folder, prefix=".export-")  # created 0600
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        if Path(temporary).stat().st_size != len(data):
            raise OSError("the export was not written completely")
        target = folder / name
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return target


def window_markdown(window, conversation_id=None, include_not_carried=True, with_paths=True,
                    with_parent=False):
    """The whole window as Markdown for people: every record once, in order, seams named.

    `with_paths=False` leaves local file paths out, for a copy that leaves the machine.
    """
    facts = window.manifest(conversation_id)
    totals, n = facts["totals"], len(window.parts)
    out = [f"# Conversation window {conversation_id or ''}\n"
           f"One Claude conversation saved as {n} files: {totals['user_turns']} user turns, "
           f"{totals['first_ts'] or '?'} -> {totals['last_ts'] or '?'}.\n"
           "Each record appears once: the copy a file opens with is left out"
           + (", and what a file did not carry into the next one is kept under its own heading.\n"
              if include_not_carried else
              ". What a file did not carry into the next one is left out and named at each seam.\n")]
    aside = side_chat.describe(window.parts[0]["path"], "claude")
    if aside:
        out.append(side_chat.preface(aside, with_parent, with_paths) + "\n")
    for k, part in enumerate(facts["parts"]):
        out.append(f"# File {k + 1} of {n}{' (current)' if part['is_current'] else ''}: "
                   f"{part['first_ts'] or '?'} -> {part['last_ts'] or '?'}, {part['user_turns']} user turns\n"
                   f"Session {part['id']}" + (f" {part['path']}" if with_paths else "") + "\n")
        body, _ = transcript_body(Path(part["path"]), records=window.feed(k))
        out.append(body)
        if k == n - 1:
            continue
        seam = window.seams[k]
        if include_not_carried and seam["not_carried_rows"]:
            dropped, _ = transcript_body(Path(part["path"]), records=window.feed(k, roles=("not_carried",)))
            out.append("## NOT CARRIED INTO THE NEXT FILE\n" + window.describe_seam(seam) + "\n")
            out.append(dropped)
        else:
            out.append("---\n" + window.describe_seam(seam) + "\n")
    return "\n".join(out)


def window_anchored_download(window, conversation_id=None, with_paths=True, with_parent=False):
    """The window as one anchored file for a tool on this machine."""
    aside = side_chat.describe(window.parts[0]["path"], "claude")
    pointer = side_chat.preface(aside, with_parent, with_paths) if aside else ""
    return "\n\n".join(part for part in (window.header(conversation_id, with_paths=with_paths),
                                         pointer, window.render_anchored()) if part)


def window_handoff_text(window, conversation_id=None, reader="web", with_parent=False):
    """`handoff_text` for a whole window; same budgets, same fitting, one header for all files."""
    if reader == "local":
        return handoff.fit(window_anchored_download(window, conversation_id, with_parent=with_parent),
                           HANDOFF_LOCAL_BUDGET)
    # A web chat cannot open local files, so no local path goes into its copy.
    markdown = window_markdown(window, conversation_id, include_not_carried=False, with_paths=False,
                               with_parent=with_parent)
    if len(markdown) <= HANDOFF_WEB_BUDGET:
        return markdown, {"mode": "full", "budget": HANDOFF_WEB_BUDGET,
                          "chars": len(markdown), "full_chars": len(markdown)}
    head_room = 400
    text, info = handoff.fit(window_anchored_download(window, conversation_id, with_paths=False,
                                                      with_parent=with_parent),
                             HANDOFF_WEB_BUDGET - head_room, anchored=False)
    head = (f"# HANDOFF of a Claude Code conversation saved as {len(window.parts)} files"
            + (", shortened to fit a chat window" if info["mode"] != "full" else "")
            + ". The FILE lines below list every part; read it, then continue the work it describes.\n")
    text = head + handoff.strip_anchors(text)
    info.update(chars=len(text), full_chars=len(markdown), budget=HANDOFF_WEB_BUDGET)
    return text, info


def handoff_text(jsonl_path: Path, reader: str = "web", with_parent=False):
    """`(text, info)`: the session sized for a reader without the Agent CLI.

    `web`: the Markdown export when it fits the chat budget; otherwise the anchored transcript
    compacted by `handoff.fit` with source anchors removed, since that reader cannot open them.
    `local`: the anchored download, compacted only when it exceeds the local budget.
    """
    if reader == "local":
        _, text = anchored_download(jsonl_path, with_parent)
        return handoff.fit(text, HANDOFF_LOCAL_BUDGET)
    markdown = markdown_transcript(jsonl_path, with_parent)
    if len(markdown) <= HANDOFF_WEB_BUDGET:
        return markdown, {"mode": "full", "budget": HANDOFF_WEB_BUDGET,
                          "chars": len(markdown), "full_chars": len(markdown)}
    src, body = anchored_body(jsonl_path, with_parent)
    label = _SOURCE_LABELS.get(src, src)
    # This reader gets no digest header, so a branch's pointer to its parent goes here.
    aside = side_chat.describe(jsonl_path, src)
    if aside:
        pointer = side_chat.sentence(aside, with_parent)
        if aside["verified"] and not with_parent:
            pointer += "\n# " + side_chat.location(aside)
            body = "\n\n".join(part for part in (side_chat.quoted_exchange(aside), body) if part)
    else:
        pointer = _codex_branch_sentence(jsonl_path) if src == "codex" else ""
    head_room = 300 + len(pointer)
    text, info = handoff.fit(body, HANDOFF_WEB_BUDGET - head_room, anchored=False)
    if info["mode"] == "full":
        # Dropping tool-output previews was enough; every message is still complete.
        head = (f"# HANDOFF of a {label} agent session. Every message is complete; tool output "
                f"is reduced to a status line. Read it, then continue the work it describes.\n")
    else:
        head = (f"# HANDOFF of a {label} agent session, shortened to fit a chat window. Read it, "
                f"then continue the work it describes.\n")
    if pointer:
        head += f"# {pointer}\n"
    text = head + handoff.strip_anchors(text)
    info.update(chars=len(text), full_chars=len(markdown), budget=HANDOFF_WEB_BUDGET)
    return text, info


def _codex_branch_sentence(jsonl_path: Path) -> str:
    """The pointer from a Codex fork or side chat to its parent, or '' for any other session."""
    if not (codex_source._read_session_meta(jsonl_path) or {}).get("history_base"):
        return ""
    from sources import codex_history
    branch = codex_history.export_scope(jsonl_path, codex_history.load(jsonl_path)).get("branch")
    return codex_history.branch_sentence(branch) if branch else ""


def get_or_generate_brief(sid: str, jsonl_path: Path, transcript_text: str):
    """Core brief cache: reuse on content-hash (size+mtime) hit, regenerate otherwise.

    Returns (brief_text, status, generated_at_iso), where status is one of
    {'cached', 'generated', 'regenerated', 'failed'}. Failures are not cached.
    """
    source_digest = None
    if devin_source.is_devin_path(jsonl_path) or codex_source.is_codex_path(jsonl_path):
        # The selected chain may change without a timestamp/size change.
        size = len(transcript_text.encode())
        mtime = (devin_source.extract_metadata(jsonl_path)["mtime"] if devin_source.is_devin_path(jsonl_path)
                 else jsonl_path.stat().st_mtime)
        source_digest = hashlib.sha256(transcript_text.encode()).hexdigest()
    else:
        st = jsonl_path.stat()
        size, mtime = st.st_size, st.st_mtime
    entry = _state.get(sid, {})
    cached = entry.get('brief')

    if (cached
            and cached.get('size_at_gen') == size
            and cached.get('source_digest') == source_digest
            and abs(cached.get('mtime_at_gen', 0) - mtime) < 0.001):
        return cached['text'], 'cached', cached.get('generated_at', '')

    is_regen = bool(cached)  # had a brief before, now stale -> regenerate
    text = generate_briefing(transcript_text)
    now_iso = datetime.now(timezone.utc).isoformat()

    # Do not cache failed [briefing ...] strings
    if text.startswith('[briefing '):
        return text, 'failed', now_iso

    entry = dict(entry)
    entry['brief'] = {
        'text': text,
        'size_at_gen': size,
        'mtime_at_gen': mtime,
        'source_digest': source_digest,
        'generated_at': now_iso,
    }
    _state[sid] = entry
    save_state()
    return text, ('regenerated' if is_regen else 'generated'), now_iso


def generate_briefing(transcript_text: str) -> str:
    """Call local `claude -p` to generate a state-of-the-world briefing.

    Failures do not raise; return a [briefing ...: reason] string for the caller to include
    in output as-is. This lets the brief endpoint return the transcript body even if the LLM
    call fails.
    """
    prompt = (
        "Below is a Claude Code session log in compact form with system noise removed. "
        "Write a state-of-the-world briefing in 250 words or fewer so a fresh agent can "
        "resume the work immediately. Cover: 1) the task/goal; 2) key decisions and "
        "changes already made, including rationale; 3) the current state of relevant files "
        "or code; 4) the concrete next step. Output plain text only, with no markdown "
        "heading and no greeting."
        "\n\n--- SESSION LOG START ---\n" + transcript_text + "\n--- SESSION LOG END ---"
    )
    try:
        result = subprocess.run(
            ['claude', '-p', '--model', 'opus'],
            input=prompt, capture_output=True, text=True,
            timeout=BRIEF_TIMEOUT_SEC,
        )
        if result.returncode != 0:
            return f"[briefing failed rc={result.returncode}: {result.stderr[:200].strip()}]"
        brief = result.stdout.strip()
        return brief if brief else f"[briefing empty: {result.stderr[:200].strip()}]"
    except subprocess.TimeoutExpired:
        return f"[briefing TIMEOUT after {BRIEF_TIMEOUT_SEC}s]"
    except FileNotFoundError:
        return "[briefing failed: `claude` CLI not found in PATH]"
    except Exception as e:
        return f"[briefing exception: {e}]"


def _find_jsonl(session_id, resolve_conversation=True):
    """Locate a JSONL file by session ID, checking cache first and filesystem fallback next.

    A record id always resolves to exactly its own file; that is checked first and never
    overridden. Only when nothing owns the id as a record is it tried as a conversation id,
    which resolves to that conversation's current record. Callers that report the result to
    a person or an Agent say which happened rather than swapping the target silently.

    When multiple files share a session_id, choose the largest one. Worktree ghost files are
    around 100B while real project copies are usually hundreds of KB; arbitrary traversal
    order can otherwise open the wrong modal. See _dedup_by_id.

    Codex fallback covers standalone-tab cold starts (`/?session=<id>`) where _cache has not
    been populated yet but the Codex session can be found on disk.
    """
    candidates = [m for m in list(_cache.values()) if m.get('id') == session_id]
    if any(m.get("source") == "codex" for m in candidates):
        # A warm cache may still name the previous rollout after a resume.
        p, _forked_child = codex_source.find_rollout_by_session_id(session_id)
        if p is not None:
            return p
    candidates.sort(key=lambda m: m.get('size', 0), reverse=True)
    for meta in candidates:
        p = Path(meta['jsonl_path'])
        if p.exists() or devin_source.is_devin_path(p):
            return p
    if session_id.startswith("devin:"):
        return devin_source.find_session(session_id)
    # Claude filesystem fallback
    if PROJECTS_DIR.exists():
        fs_candidates = []
        for pd in PROJECTS_DIR.iterdir():
            if not pd.is_dir():
                continue
            c = pd / f'{session_id}.jsonl'
            if c.exists():
                try:
                    fs_candidates.append((c.stat().st_size, c))
                except FileNotFoundError:
                    continue
        if fs_candidates:
            fs_candidates.sort(reverse=True)
            return fs_candidates[0][1]
    # Codex filesystem fallback: first direct-hit by session_meta.id; if that misses, follow
    # fork lineage downward because a Codex Desktop parent thread root has no rollout file of
    # its own. Search active and archived roots so archived sessions still work on standalone
    # cold starts. If nothing is found, return None rather than constructing a nonexistent path.
    p, _forked_child = codex_source.find_rollout_by_session_id(session_id)
    if p is not None:
        return p
    # Antigravity filesystem fallback; id is the brain directory name
    for root in ag_source.brain_roots():
        ag_tp = root / session_id / ".system_generated" / "logs" / "transcript.jsonl"
        if ag_tp.is_file():
            return ag_tp
    # Kimi filesystem fallback; id is the session directory name (session_<uuid>)
    kimi_wire = kimi_source.find_wire_by_session_id(session_id)
    if kimi_wire is not None:
        return kimi_wire
    found = pi_source.find_session(session_id)
    if found is not None:
        return found
    if resolve_conversation:
        current = conversation_index().get(session_id)
        if current and current != session_id:
            return _find_jsonl(current, resolve_conversation=False)
    return None


# ---------- Scope model (v2) ----------
def _effective_archived(session_meta, state_entry):
    """Final archived decision for a session.

    Priority: explicit archived value in dashboard state > codex_archived derived from Codex
    file location. If the user never touched archive state in the dashboard, fall back to
    codex_archived so sessions archived in Codex land in Archived by default. If the user
    manually archives or unarchives in the dashboard, the explicit True/False state overrides
    the derived value, so manually unarchiving a Codex-archived session keeps it active.
    """
    entry = state_entry or {}
    if "archived" in entry:
        return bool(entry["archived"])
    return bool((session_meta or {}).get("codex_archived"))


def compute_scope(session_meta, state_entry, now=None):
    """Compute a session's section from session meta plus user state.

    Priority: archived > starred > mtime-based (recent/dusty).
    """
    if now is None:
        import time as _time
        now = _time.time()
    entry = state_entry or {}
    if _effective_archived(session_meta, entry):
        return "archived"
    if entry.get("starred"):
        return "starred"
    mtime = activity_time(session_meta)
    cutoff = now - DUSTY_AFTER_DAYS * 86400
    if mtime >= cutoff:
        return "recent"
    return "dusty"


# ---------- Scanning ----------
def scan_sessions(force=False, *, coalesce=False):
    """Scan all Claude + Codex sessions, update cache incrementally, and return items by descending mtime."""
    global _search_snapshot, _last_scan_at, _last_scan_result, _published_scan
    previous = _last_scan_result
    with _SCAN_LOCK:
        if coalesce and not force and previous is not _last_scan_result:
            return _last_scan_result  # A scan finished while this request waited.
        items = _scan_sessions_locked(force)
        _search_snapshot = list(_cache.items())
        _last_scan_at = time.time()
        _last_scan_result = items
        _published_scan = _cache_generation, items, _last_scan_at
        return items


def _background_scan():
    try:
        scan_sessions(coalesce=True)
    except Exception as e:  # a failed refresh must not kill the thread silently
        print(f"[reader] background scan failed: {type(e).__name__}: {e}", file=sys.stderr)
    finally:
        _BACKGROUND_SCAN.release()


def _read_while_written(read, attempts=3):
    """Run `read`, retrying when the transcript grew while it was being read.

    The history readers refuse a file whose signature moved mid-read rather than return a
    torn view. A Session that is running right now - the one most often opened - is
    appended to every few seconds, so a single attempt failed often enough for the
    reader to come up empty. A fresh attempt reads the new, consistent file.
    """
    for attempt in range(attempts):
        try:
            return read()
        except ValueError as e:
            if 'changed during' not in str(e) or attempt == attempts - 1:
                raise
            time.sleep(0.05)


def _reader_items():
    """Session metas for the conversation reader, without waiting for a scan.

    The reader used to run a full scan on every open and on every live poll, so opening a
    Session waited for a scan of every file, or for a list refresh already holding the
    lock: several seconds on a busy machine. It now answers from the cache as it stands
    (the snapshot the last scan left while one is running) and, when that is older than
    READER_RESCAN_S, starts one scan in the background, so the next live poll sees a new
    record or a rewind. A cold cache still scans before answering.
    """
    items = [meta for _, meta in _search_cache_items()]
    if (time.time() - _last_scan_at >= READER_RESCAN_S
            and _BACKGROUND_SCAN.acquire(blocking=False)):
        threading.Thread(target=_background_scan, daemon=True).start()
    return sorted(items, key=activity_time, reverse=True)


def _read_metadata(extract, path, **kwargs):
    """Run one source's metadata reader; a file that cannot be read now returns None.

    A transcript that an agent is writing at this moment can change under the reader,
    which then raises (Claude's history index says "source changed during indexing").
    One such file used to fail the whole session list. Returning None leaves the file's
    previous cache entry in place with its old mtime, so the next scan reads it again.
    """
    try:
        return extract(path, **kwargs)
    except Exception as exc:  # one file must never take down the list
        print(f"[warn] skipped a session this scan, will retry: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return None


def _scan_sessions_locked(force):
    global _codex_session_index_mtime_ns, _reload_scan_cache
    if _reload_scan_cache:
        _load_scan_cache_locked()
        _reload_scan_cache = False
    if force:
        if _cache or _CWD_TRUTH_MAP or _CWD_INDEX_SEEN or _CWD_SEQ or _CLAUDE_STAMPS:
            _mark_scan_cache_dirty()
        _cache.clear()
        _CWD_TRUTH_MAP.clear()
        _CWD_INDEX_SEEN.clear()
        _CWD_SEQ.clear()
        _CLAUDE_STAMPS.clear()
        _CLAUDE_CURSORS.clear()
        _DECODE_DIR_CACHE.clear()

    # --- Claude paths ---
    # Build the cwd reverse table before extracting previews: a cwd-less orphan can
    # need another session's recorded cwd to resolve its project directory.
    changed, claude_seen = _build_cwd_map(force)
    for key, (signature, facts, cursor) in changed.items():
        jsonl_path = Path(key)
        try:
            if signature != _claude_stamp(jsonl_path.stat()):
                continue
            meta = _read_metadata(extract_metadata, jsonl_path, scan_facts=facts)
            if signature != _claude_stamp(jsonl_path.stat()):
                continue
        except FileNotFoundError:
            continue
        if meta and _cache.get(key) != meta:
            _cache[key] = meta
            _mark_scan_cache_dirty()
        if meta and not meta.get("parse_error"):
            if cursor:
                _CLAUDE_CURSORS[key] = cursor
            else:
                _CLAUDE_CURSORS.pop(key, None)
            if _CLAUDE_STAMPS.get(key) != signature:
                _CLAUDE_STAMPS[key] = signature
                _mark_scan_cache_dirty()

    # --- Codex paths ---
    current_codex_index_mtime_ns = codex_source.session_index_mtime_ns()
    codex_titles_changed = current_codex_index_mtime_ns != _codex_session_index_mtime_ns
    codex_index_titles = codex_source.session_index_titles() if codex_titles_changed else {}
    codex_seen = set()
    for jsonl_path in codex_source.scan_sessions():
        key = str(jsonl_path)
        codex_seen.add(key)
        try:
            cur_mtime = jsonl_path.stat().st_mtime
        except FileNotFoundError:
            continue
        cached = _cache.get(key)
        if force or cached is None or cached.get("mtime") != cur_mtime:
            meta = _read_metadata(codex_source.extract_metadata, jsonl_path)
            if meta and _cache.get(key) != meta:
                _cache[key] = meta
                _mark_scan_cache_dirty()

        # Most Codex titles live only in session_index.jsonl. Refresh just that cached field
        # when the roster changes instead of reparsing every transcript on every new title.
        cached = _cache.get(key)
        indexed_title = codex_index_titles.get((cached or {}).get("id"))
        if indexed_title and cached.get("custom_title") != indexed_title:
            updated = dict(cached)
            updated["custom_title"] = indexed_title
            _cache[key] = updated
            _mark_scan_cache_dirty()

    if codex_titles_changed:
        _codex_session_index_mtime_ns = current_codex_index_mtime_ns
        _mark_scan_cache_dirty()

    # --- Antigravity paths ---
    ag_seen = set()
    for jsonl_path in ag_source.scan_sessions():
        key = str(jsonl_path)
        ag_seen.add(key)
        try:
            fingerprint = ag_source.source_fingerprint(jsonl_path)
        except FileNotFoundError:
            continue
        cached = _cache.get(key)
        if force or cached is None or cached.get("antigravity_fingerprint") != fingerprint:
            meta = _read_metadata(ag_source.extract_metadata, jsonl_path)
            if meta and _cache.get(key) != meta:
                _cache[key] = meta
                _mark_scan_cache_dirty()

    # --- Devin Local database records (including committed WAL data) ---
    devin_seen = set()
    try:
        devin_paths = devin_source.scan_sessions()
        fingerprint = devin_source.fingerprint()
        for ref in devin_paths:
            key = str(ref)
            devin_seen.add(key)
            cached = _cache.get(key)
            if force or cached is None or cached.get("devin_fingerprint") != fingerprint:
                try:
                    meta = devin_source.extract_metadata(ref)
                    meta["devin_fingerprint"] = fingerprint
                    _cache[key] = meta
                    _mark_scan_cache_dirty()
                except (ValueError, OSError, sqlite3.Error) as exc:
                    print(f"[warn] Devin session could not be read: {type(exc).__name__}", file=sys.stderr)
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"[warn] Devin database unavailable: {type(exc).__name__}", file=sys.stderr)
        devin_seen = {p for p in _cache if devin_source.is_devin_path(p)}

    # --- Kimi paths ---
    kimi_seen = set()
    for jsonl_path in kimi_source.scan_sessions():
        key = str(jsonl_path)
        kimi_seen.add(key)
        try:
            cur_mtime = jsonl_path.stat().st_mtime
        except FileNotFoundError:
            continue
        cached = _cache.get(key)
        if force or cached is None or cached.get("mtime") != cur_mtime:
            meta = _read_metadata(kimi_source.extract_metadata, jsonl_path)
            if meta and _cache.get(key) != meta:
                _cache[key] = meta
                _mark_scan_cache_dirty()

    # --- Pi paths ---
    pi_seen = set()
    for path in pi_source.scan_sessions():
        key = str(path)
        pi_seen.add(key)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        cached = _cache.get(key)
        if force or cached is None or cached.get("mtime") != mtime:
            meta = _read_metadata(pi_source.extract_metadata, path)
            if meta:
                _cache[key] = meta
                _mark_scan_cache_dirty()

    # --- Clean stale cache keys per root prefix so sources do not delete each other. ---
    # Codex uses is_codex_path to recognize both roots (sessions + archived_sessions); otherwise
    # stale keys under the archived root would never be removed because they are not under CODEX_ROOT.
    projects_root_str = str(PROJECTS_DIR)
    cwd_index_removed = False
    # A key some source just listed is current; only the rest need the root predicates,
    # which resolve symlinks on every call (about 5 s for 7,600 keys on a busy machine).
    seen_now = claude_seen | codex_seen | devin_seen | ag_seen | kimi_seen | pi_seen
    for p in list(_cache.keys()):
        if p in seen_now:
            continue
        if p.startswith(projects_root_str) and p not in claude_seen:
            del _cache[p]
            _mark_scan_cache_dirty()
            cwd_index_removed = _remove_cwd_index_for_path(p) or cwd_index_removed
        elif codex_source.is_codex_path(p) and p not in codex_seen:
            del _cache[p]
            _mark_scan_cache_dirty()
        elif devin_source.is_devin_path(p) and p not in devin_seen:
            del _cache[p]
            _mark_scan_cache_dirty()
        elif ag_source.is_antigravity_path(p) and p not in ag_seen:
            del _cache[p]
            _mark_scan_cache_dirty()
        elif kimi_source.is_kimi_path(p) and p not in kimi_seen:
            del _cache[p]
            _mark_scan_cache_dirty()
        elif pi_source.is_pi_path(p) and p not in pi_seen:
            del _cache[p]
            _mark_scan_cache_dirty()
    for p in list(_CWD_SEQ.keys()):
        if p.startswith(projects_root_str) and p not in claude_seen:
            cwd_index_removed = _remove_cwd_index_for_path(p) or cwd_index_removed
    for p in list(_CWD_INDEX_SEEN):
        if p.startswith(projects_root_str) and p not in claude_seen:
            cwd_index_removed = _remove_cwd_index_for_path(p) or cwd_index_removed
    if cwd_index_removed:
        _rebuild_cwd_truth_map_from_seq()

    save_scan_cache()
    return _dedup_by_id(sorted(_cache.values(), key=activity_time, reverse=True))


def _dedup_by_id(metas):
    """When multiple files share a session_id, keep only the largest substantial copy.

    In the EnterWorktree flow, Claude Code can create a ~116B placeholder jsonl in the
    worktree-encoded directory containing only aiTitle and no cwd, while the real
    conversation continues in the main project session directory. With the same session_id,
    the dashboard would show two cards: a full main-project card and an empty worktree ghost,
    and _find_jsonl would be ambiguous. In observed data, ghosts were ~100B while real copies
    were 200KB+, so size comparison is a robust discriminator.
    """
    by_id = {}
    for m in metas:
        sid = m.get("id")
        if not sid:
            continue
        prev = by_id.get(sid)
        newer_codex = (prev is not None and m.get("source") == "codex"
                       and prev.get("source") == "codex"
                       and codex_source.rollout_rank(Path(m["jsonl_path"])) >
                       codex_source.rollout_rank(Path(prev["jsonl_path"])))
        if (prev is None or newer_codex or
                (m.get("source") != "codex" and m.get("size", 0) > prev.get("size", 0))):
            by_id[sid] = m
    # A later page of the same Codex session can omit its original declaration.
    # Carry it onto the selected card only when the pages agree.
    fork_sources = {}
    for m in metas:
        fork = m.get('codex_fork')
        if m.get('source') == 'codex' and fork:
            fork_sources.setdefault(m['id'], set()).add((fork['session_id'], fork['ordinal_exclusive']))
    # Preserve original order (descending mtime)
    seen_ids = set()
    result = []
    for m in metas:
        sid = m.get("id")
        if sid in seen_ids:
            continue
        winner = by_id.get(sid)
        if winner is m:
            origins = fork_sources.get(sid)
            if origins and m.get('source') == 'codex':
                parent, ordinal = next(iter(origins))
                m = dict(m, codex_fork={'session_id': parent, 'ordinal_exclusive': ordinal}
                         if len(origins) == 1 else None)
            result.append(m)
            seen_ids.add(sid)
    return result


# ---------- Conversation identity ----------
# A record is one transcript file and keeps its id, path and line anchors forever. A
# conversation is the ordered set of records a person would call one conversation: a Claude
# Desktop rewind, resume or cross-file compaction mints a new record id without starting a
# new conversation. See docs/decisions/2026-09-20-conversation-identity.md.
_COMPACTION_UUID_OWNERS = {}
# A project directory with more transcripts than this is not worth a linear scan for one
# uuid; the conversation stays split, which is the safe answer.
COMPACTION_SIBLING_CAP = 200
COMPACTION_READ_CAP = 64 * 1024 * 1024  # per sibling, for the ripgrep-less fallback
_conversation_memo = {"generation": None, "at": 0.0, "index": {}, "by_record": {}}
CONVERSATION_MEMO_TTL = 5.0  # seconds; Desktop descriptors change without touching _cache


def _uuid_owner_stems(directory, uuid):
    """Which transcripts in one project directory contain this record uuid.

    Bounded on purpose: siblings of the file that asked, never the whole library. The answer
    is memoized for the process because a record's uuid never moves between files.
    """
    key = (str(directory), uuid)
    if key in _COMPACTION_UUID_OWNERS:
        return _COMPACTION_UUID_OWNERS[key]
    pattern = r'"uuid"\s*:\s*"%s"' % re.escape(uuid)
    try:
        siblings = sorted(Path(directory).glob("*.jsonl"))
    except OSError:
        siblings = []
    stems = ()
    if siblings and len(siblings) <= COMPACTION_SIBLING_CAP:
        hits = None
        rg_executable = _find_ripgrep()
        if rg_executable:
            try:
                proc = subprocess.run(
                    [rg_executable, "-l", "--no-messages", "-e", pattern, "--"]
                    + [str(p) for p in siblings],
                    capture_output=True, timeout=30,
                )
                if proc.returncode in (0, 1):
                    hits = [Path(line) for line in
                            proc.stdout.decode("utf-8", "replace").splitlines() if line]
            except Exception:
                hits = None
        if hits is None:
            compiled = _uuid_pattern(uuid)
            hits = []
            for sibling in siblings:
                try:
                    if sibling.stat().st_size > COMPACTION_READ_CAP:
                        continue
                    if compiled.search(sibling.read_bytes()):
                        hits.append(sibling)
                except OSError:
                    continue
        stems = tuple(sorted({p.stem for p in hits}))
    _COMPACTION_UUID_OWNERS[key] = stems
    return stems


def compaction_links(metas):
    """Resolve (child, parent) record pairs for compactions that started a new file.

    A compact_boundary carries logicalParentUuid, the last record before the compaction.
    When that uuid is not in the boundary's own file, the conversation continued across a
    file boundary and the owning file is its predecessor. Ambiguous or unresolvable
    boundaries produce no link, so the records stay separate.
    """
    links = []
    for meta in metas:
        if meta.get("source", "claude") != "claude":
            continue
        parents = meta.get("compaction_parent_uuids") or []
        child = meta.get("id")
        path = meta.get("jsonl_path")
        if not parents or not child or not isinstance(path, str):
            continue
        for uuid in parents:
            owners = [stem for stem in _uuid_owner_stems(Path(path).parent, uuid)
                      if stem != child]
            if len(owners) == 1:
                links.append((child, owners[0]))
                break  # The first resolvable boundary names this file's predecessor.
    return links


def annotate_conversations(items, descriptor_root=None):
    """Stamp conversation identity onto cards. Pure with respect to the cards given."""
    memberships = claude_desktop.descriptor_memberships(descriptor_root)
    return session_identity.conversation_identity(items, memberships, compaction_links(items))


CONVERSATION_FIELDS = ("conversation_id", "conversation_current_id", "conversation_records",
                       "forked_from_record_id", "forked_from_conversation_id",
                       "spawned_from_conversation_id", "branch_parent_id", "branch_record_id",
                       "branch_children")


def _conversation_views():
    """(facts by record id, current record by conversation id) from the warm cache.

    Never rescans and never reads state: conversation identity is derived from the
    transcripts and the Desktop descriptors alone. Memoized against the scan-cache
    generation, plus a short clock so a descriptor written while the cache is idle is
    still picked up.
    """
    now = time.time()
    if (_conversation_memo["generation"] == _cache_generation
            and now - _conversation_memo["at"] < CONVERSATION_MEMO_TTL):
        return _conversation_memo["by_record"], _conversation_memo["index"]
    if not _cache:
        load_scan_cache()
    generation = _cache_generation
    metas = _dedup_by_id(sorted(_cache.values(), key=activity_time, reverse=True))
    by_record, index = identity_facts(metas)
    _conversation_memo.update(generation=generation, at=now,
                              by_record=by_record, index=index)
    return by_record, index


# key -> (facts by record id, current record by conversation id). Two slots: the list and the
# reader can ask with record sets a scan apart, and must not evict each other's answer.
_identity_memo = OrderedDict()
_identity_memo_lock = threading.Lock()
identity_stats = {"computed": 0, "reused": 0}


def identity_facts(metas, descriptor_root=None):
    """(facts by record id, current record by conversation id) for these record metas.

    Memoized on what identity actually reads -- the cards' IDENTITY_FIELDS and the Desktop
    descriptors -- rather than on the scan generation, which moves every time any transcript
    grows: on a machine where agents are writing, that was every few seconds, so identity
    for ~10,000 records was recomputed for nearly every list refresh and opened Session.
    The facts are shared between callers: read them, never change them.
    """
    signature, _ = claude_desktop.descriptor_snapshot(descriptor_root)
    key = (session_identity.identity_key(metas), signature, str(descriptor_root))
    with _identity_memo_lock:
        found = _identity_memo.get(key)
        if found is not None:
            _identity_memo.move_to_end(key)
            identity_stats["reused"] += 1
            return found
    by_record, index = {}, {}
    for item in annotate_conversations(metas, descriptor_root):
        facts = {k: item[k] for k in CONVERSATION_FIELDS if k in item}
        by_record[item["id"]] = facts
        conversation_id = facts.get("conversation_id")
        current = facts.get("conversation_current_id")
        if conversation_id and current and conversation_id != current:
            index[conversation_id] = current
    identity_stats["computed"] += 1
    with _identity_memo_lock:
        _identity_memo[key] = (by_record, index)
        while len(_identity_memo) > 2:
            _identity_memo.popitem(last=False)
    return by_record, index


def conversation_index():
    """{conversation_id: current record id}, for resolving a conversation id to a file.

    A record id is never looked up here: it already resolves to exactly its own file, and
    keeping that true is the whole contract.
    """
    return _conversation_views()[1]


def conversation_for_record(record_id):
    """Conversation facts for one record, using the warm cache and never rescanning."""
    return _conversation_views()[0].get(record_id)


def conversation_state_targets(record_id):
    """(current record to write, every record whose state counts) for one target.

    Accepts a conversation id or any member record id. A write lands on the current record;
    only un-star has to reach further, because a star set on a superseded record would
    otherwise resurrect the moment the conversation folds again.
    """
    resolved = conversation_index().get(record_id)
    target = resolved or record_id
    facts = conversation_for_record(target)
    if not facts:
        return target, [target]
    current = facts.get("conversation_current_id") or target
    members = [r["id"] for r in facts.get("conversation_records") or []] or [current]
    return current, members


def enriched_sessions():
    """Return all sessions without filtering, adding local user metadata.

    Also backfill source / cli_version / model for Claude-path metadata; Codex already
    includes them. The frontend labels cards by source.

    Order matters. Per-record state is resolved first so the Desktop rewind annotation can
    still title an ancestor from that record's own override. Conversation identity is
    computed next, and only then does the conversation-level state view replace the current
    record's fields. Superseded records keep their own values: they are evidence of what the
    user did to that file, not a second opinion about the conversation.
    """
    return _session_cards(scan_sessions(coalesce=True))


def _session_cards(items, conversation_facts=None, state=None):
    """Apply the list's card presentation and state to the supplied record metadata."""
    state = _state if state is None else state
    now = time.time()
    result = []
    for m in items:
        sid = m["id"]
        st = state.get(sid, {})
        scope = compute_scope(m, st, now=now)
        item = dict(m)
        item.setdefault("source", "claude")
        item.setdefault("cli_version", None)
        item.setdefault("model", None)
        item["scope"] = scope
        item["archived"] = _effective_archived(m, st)
        item["archived_at"] = st.get("archived_at")
        item["starred"] = bool(st.get("starred"))
        item["starred_at"] = st.get("starred_at")
        item["note"] = st.get("note", "")
        item["title_override"] = st.get("title_override", "")
        item["display_title"] = item["title_override"] or item.get("custom_title", "")
        item["human_confirmed"] = bool(st.get("human_confirmed"))
        result.append(item)
    if any(item["source"] == "claude" for item in result):
        result = claude_desktop.annotate_sessions(result, in_place=True)  # copies made above
    if conversation_facts is None:
        # Identity reads only IDENTITY_FIELDS, which the state applied above never touches,
        # so the memo answer for the bare records is the answer for these cards.
        conversation_facts = identity_facts(items)[0]
    for item in result:
        item.update(conversation_facts.get(item["id"], {}))
    for item in result:
        sid = item["id"]
        if (item.get("conversation_current_id") or sid) != sid:
            continue  # Superseded record: its card keeps reporting its own state.
        records = [r["id"] for r in item.get("conversation_records") or []] or [sid]
        merged = session_identity.merge_conversation_state(records, sid, state)
        item["archived"] = _effective_archived(item, merged["archived_entry"])
        item["archived_at"] = merged["archived_at"]
        item["starred"] = merged["starred"]
        item["starred_at"] = merged["starred_at"]
        item["note"] = merged["note"]
        item["older_notes"] = merged["older_notes"]
        item["title_override"] = merged["title_override"]
        item["title_override_source_id"] = merged["title_override_source_id"]
        item["display_title"] = item["title_override"] or item.get("custom_title", "")
        item["human_confirmed"] = merged["human_confirmed"]
        item["scope"] = compute_scope(
            item, dict(merged["archived_entry"], starred=merged["starred"]), now=now)
    return result


_feed_stamp = None
_feed_state = {}
_feed_descriptors = ()
_feed_descriptor_check = 0.0


def _feed_scan(refresh_after):
    """Use a completed scan, or the warm disk cache at startup, while background discovery runs."""
    global _published_scan
    published = _published_scan
    if published is None or (refresh_after is not None and published[2] < refresh_after):
        with _SCAN_LOCK:
            published = _published_scan
            if refresh_after is not None:
                if published is None or published[2] < refresh_after:
                    scan_sessions(coalesce=True)
            elif published is None:
                if _cache:
                    items = _dedup_by_id(sorted(_cache.values(), key=activity_time, reverse=True))
                    _published_scan = _cache_generation, items, 0
                else:
                    scan_sessions(coalesce=True)
            published = _published_scan
    if (time.time() - published[2] >= READER_RESCAN_S
            and _BACKGROUND_SCAN.acquire(blocking=False)):
        threading.Thread(target=_background_scan, daemon=True).start()
    return published[:2]


def _feed_cards(cold, refresh_after):
    """Publish cards once per source/state change; cursor pages need no source scan."""
    global _feed_stamp, _feed_state, _feed_descriptors, _feed_descriptor_check
    now = time.monotonic()
    generation, items = _feed_scan(refresh_after)
    if cold or refresh_after is not None or now - _feed_descriptor_check >= CONVERSATION_MEMO_TTL:
        _feed_descriptors = claude_desktop.descriptor_snapshot()[0]
        _feed_descriptor_check = now
    stamp = (generation, _feed_descriptors)
    state = _state.copy()  # State writers replace entries; keep the version this feed publishes.
    if not cold and stamp == _feed_stamp and state == _feed_state:
        return None
    cards = _session_cards(items, state=state)
    _feed_state, _feed_stamp = state, stamp
    return cards


_session_feed = session_feed.SessionFeed(_feed_cards)


def _search_result_cards(hits):
    """Build cards for the matched conversations without scanning or serving the full list."""
    if not hits:
        return []
    cached = _search_cache_items()
    facts = _search_conversations()
    current_ids = {hit.get("conversation_current_id") or hit["id"] for hit in hits}
    return _related_record_cards(cached, facts, current_ids, [hit["id"] for hit in hits])


def _related_record_cards(cached, facts, current_ids, additional_ids=()):
    members = set(current_ids)
    for sid in current_ids:
        members.update(r["id"] for r in facts.get(sid, {}).get("conversation_records", []))
    members.update(additional_ids)
    selected = [m for _, m in cached if m.get("id") in members]
    records = _dedup_by_id(sorted(selected, key=activity_time, reverse=True))
    return _session_cards(records, facts)


def branch_family(session_id):
    """Read one connected fork family, independently of the visible or filtered list."""
    cached = _search_cache_items()
    facts = _search_conversations()
    current = {f["conversation_id"]: sid for sid, f in facts.items()
               if f.get("conversation_current_id") == sid}
    origin = facts.get(session_id) or facts.get(current.get(session_id))
    if not origin:
        return None
    neighbors = {}
    for cid, sid in current.items():
        parent = facts[sid].get("branch_parent_id")
        if parent:
            neighbors.setdefault(parent, []).append(cid)
            neighbors.setdefault(cid, []).append(parent)
    pending, visited = [origin["conversation_id"]], set()
    while pending:
        cid = pending.pop()
        if cid not in visited:
            visited.add(cid)
            pending.extend(neighbors.get(cid, ()))
    ids = {current[cid] for cid in visited if cid in current}
    # The view needs titles, identity and physical record ids for evidence. Exclude
    # card bodies, transcript paths and personal notes from the family response.
    fields = ("id", "display_title", "conversation_id", "conversation_current_id",
              "conversation_records", "branch_parent_id", "branch_record_id", "branch_children")
    cards = [{key: m[key] for key in fields if key in m}
             for m in _related_record_cards(cached, facts, ids) if m["id"] in ids]
    return {"current": origin["conversation_id"], "cards": cards}


# ---------- Full-text search ----------
_search_fallback_warnings = set()


def _warn_search_fallback(reason: str):
    """Report a degraded search path once instead of silently becoming slow."""
    if reason in _search_fallback_warnings:
        return
    _search_fallback_warnings.add(reason)
    print(
        f"[warn] full-text search: {reason}; using slower Python fallback",
        file=sys.stderr,
    )


def _find_ripgrep():
    """Resolve ripgrep in shells and restricted GUI/background environments.

    Hammerspoon and launchd do not inherit the user's interactive-shell PATH. Prefer PATH
    when available, then probe the standard Homebrew locations used on macOS. Return an
    absolute executable path so subprocesses do not depend on their caller's environment.
    """
    found = shutil.which("rg")
    if found:
        return found
    for candidate in RIPGREP_FALLBACK_PATHS:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _search_codex_history(path, terms, metadata=None, messages=None):
    """Search a Codex session's effective history.

    messages, when given, replaces reading the history: an iterable of
    (source_path, line, role, text) in history order that must include every message
    whose text contains a term (search_sessions supplies only such messages).
    """
    meta = metadata or codex_source.extract_metadata(path) or {}
    sid = meta.get('id') or ''
    title = str(_state.get(sid, {}).get('title_override') or meta.get('custom_title') or '')
    found = {term for term in terms if term in title.lower()}
    snippets = [{'text': 'Session title: ' + title, 'role': '', 'term': ''}] if found else []
    stream = search_engine.messages(path, "codex", codex_messages=messages)
    hit_terms, snippets = search_engine.scan(terms, stream, _dashboard_snippet("codex"),
                                             snippets=snippets, limit=SEARCH_MAX_SNIPPETS)
    found |= hit_terms
    if any(term in sid.lower() for term in terms):
        return snippets or [{'text': 'Session ID: ' + sid, 'role': '', 'term': ''}]
    return snippets if len(found) == len(terms) else []


def _dashboard_snippet(source):
    """How the dashboard shows one message's hit, per source (search_engine.scan formatter).

    Labels and windows still differ by source here exactly as they did before the engine
    existed; making them one is a separate, declared change.
    """
    def window(text, term):
        shown, idx = text.find(term)
        return markdown_plain.snippet(shown, idx, len(term), SEARCH_SNIPPET_CONTEXT, SEARCH_SNIPPET_CONTEXT)

    if source == "codex":
        def codex(message, text, hits):
            return [{'text': window(text, hits[0]), 'role': 'you' if message.role == 'user' else '',
                     'term': hits[0], 'source_path': message.path, 'line': message.line}]
        return codex
    if source == "pi":
        def pi(message, text, hits):
            out = []
            for term in hits:
                shown, pos = text.find(term)
                out.append({"text": shown[max(0, pos - 60):pos + len(term) + 60], "role": message.role,
                            "term": term})
            return out
        return pi
    if source == "devin":
        def devin(message, text, hits):
            shown, first = search_engine.first_written(text, hits)
            start = max(0, first - 60)
            return [{'role': message.role, 'line': message.line, 'anchor_kind': 'N',
                     'text': shown[start:start + 320], 'term': hits[0]}]
        return devin

    def records(message, text, hits):
        if message.role == search_engine.QUEUED:
            role = search_engine.QUEUED
        elif message.role == "peer":
            role = "peer"
        else:
            role = "you" if source == "claude" and message.role == "user" else ""
        return [{"text": window(text, hits[0]), "role": role, "term": hits[0]}]
    return records


def _search_session(jsonl_path: Path, terms: list[str], session_meta: dict = None, lines=None):
    """Full-text search one session by scanning user/assistant messages and returning snippets.

    terms is a lowercase search-term list with AND semantics: every term must appear in the
    same session to count as a hit. Return [] for no match.

    lines, when given, replaces reading a Claude, legacy Antigravity or Kimi file: the
    (physical line number, raw line) pairs that contain at least one term, in file order.
    Every other line is skipped by the line prefilter below anyway, so the result is the
    same. The line number is what lets Antigravity drop rows a rewind abandoned. Other
    sources ignore it.
    """
    if codex_source.is_codex_path(jsonl_path):
        return _search_codex_history(jsonl_path, terms, session_meta)
    if _is_pi_path(jsonl_path):
        meta = session_meta or pi_source.extract_metadata(jsonl_path) or {}
        title_override = str(_state.get(meta.get("id"), {}).get("title_override") or "")
        titles = str(meta.get("custom_title") or "") + " " + title_override
        found = {term for term in terms if term in titles.lower()}
        snippets = [{"text": "Session title: " + (title_override or meta.get("custom_title", "")),
                     "role": "", "term": ""}] if found else []
        hit_terms, snippets = search_engine.scan(
            terms, search_engine.messages(jsonl_path, "pi"), _dashboard_snippet("pi"),
            snippets=snippets, limit=SEARCH_MAX_SNIPPETS)
        found |= hit_terms
        if any(term in str(meta.get("id", "")).lower() for term in terms):
            return snippets or [{"text": "Session ID: " + meta["id"], "role": "", "term": ""}]
        return snippets if len(found) == len(terms) else []
    # Claude filename = session id (jsonl_path.stem is the UUID). Codex filenames are
    # rollout-<date>-<uuid>.jsonl, so stem is not the ID shown on the card. Read it from
    # session_meta.payload.id, otherwise pasted Codex card IDs miss id_hit and fallback
    # snippets show the wrong Session ID.
    if devin_source.is_devin_path(jsonl_path):
        try:
            found, snippets = search_engine.scan(
                terms, search_engine.messages(jsonl_path, "devin"), _dashboard_snippet("devin"),
                limit=SEARCH_MAX_SNIPPETS)
            sid = devin_source.extract_metadata(jsonl_path)["id"]
            custom_title = str((session_meta or {}).get("custom_title") or "")
            title_override = str(_state.get(sid, {}).get("title_override") or "")
            title_terms = {
                term for term in terms
                if term in f"{custom_title} {title_override}".lower()
            }
            if title_terms:
                snippets.insert(0, {
                    "text": f"Session title: {title_override or custom_title}",
                    "role": "", "term": "",
                })
            if any(t in sid.lower() for t in terms):
                return snippets or [{"text": f"Session ID: {sid}", "role": "", "term": ""}]
            return snippets if len(set(found) | title_terms) == len(terms) else []
        except (ValueError, OSError, sqlite3.Error):
            return []
    is_codex = codex_source.is_codex_path(jsonl_path)
    is_ag = ag_source.is_antigravity_path(jsonl_path)
    if is_codex:
        meta = codex_source._read_session_meta(jsonl_path)
        session_id = (meta or {}).get('id') or jsonl_path.stem
    elif is_ag:
        # Antigravity filenames are transcript.jsonl; id is the brain/<id>/ directory name
        session_id = ag_source._conv_id(jsonl_path)
    elif kimi_source.is_kimi_path(jsonl_path):
        # Kimi filenames are wire.jsonl; id is the <session_id>/agents/main/ ancestor directory name
        session_id = kimi_source.session_id_for_path(jsonl_path)
    else:
        session_id = (session_meta or {}).get("id") or jsonl_path.stem

    # 1) Session ID match: any term matching the ID returns a snippet
    id_lower = session_id.lower()
    id_hit = any(t in id_lower for t in terms)

    # 2) Titles are metadata, and Codex commonly stores them only in the separate
    # session_index.jsonl roster. Seed the match before scanning transcript messages.
    custom_title = str((session_meta or {}).get("custom_title") or "")
    title_override = str(_state.get(session_id, {}).get("title_override") or "")
    title_blob = f"{custom_title} {title_override}".lower()
    title_terms = {term for term in terms if term in title_blob}
    snippets = []
    if title_terms:
        matched_title = title_override or custom_title
        snippets.append({"text": f"Session title: {matched_title}", "role": "", "term": ""})
    term_found = set(title_terms)  # track terms found in title or message text
    if len(term_found) == len(terms):
        return snippets

    # Cheap line-level prefilter: test the raw line first and skip expensive json.loads
    # for lines that cannot match. Body text is contained in the raw line, so if the raw
    # line cannot hold a term (as written, or split by Markdown syntax - see
    # markdown_plain), the body cannot contain it either. Queries holding a character JSON
    # escapes parse every line instead. This helps common high-frequency terms that rg
    # cannot narrow at file level but most lines still do not contain.
    prefilter_safe = not any(c in t for t in terms for c in '"\\\n\r\t')
    admits = markdown_plain.line_test(terms) if prefilter_safe and lines is None else None
    source = "antigravity" if is_ag else "kimi" if kimi_source.is_kimi_path(jsonl_path) else "claude"
    # A Project worker is also known by its thread's id, which only its envelopes carry.
    project_ids = set()
    try:
        stream = search_engine.messages(jsonl_path, source, lines=lines, admits=admits,
                                        project_ids=project_ids)
        # A Project worker that edits its reply repeats the same words; one snippet of
        # them is enough (dedupe).
        hit_terms, snippets = search_engine.scan(
            terms, stream, _dashboard_snippet(source), snippets=snippets,
            limit=SEARCH_MAX_SNIPPETS, dedupe=True, stop_when_full=True, found=term_found)
    except Exception as e:
        print(f"[warn] search read failed {jsonl_path}: {e}", file=sys.stderr)
        return []
    term_found |= hit_terms

    project_terms = {term for term in terms if matches_project_id(term, project_ids)}
    if project_terms:
        matched = sorted(value for value in project_ids
                         if any(matches_project_id(term, [value]) for term in project_terms))
        snippets.insert(0, {"text": "Project id: " + ", ".join(matched), "role": "", "term": ""})
        term_found |= project_terms

    # AND semantics: unless the ID matched, every term must appear in text
    if id_hit:
        return snippets or [{"text": f"Session ID: {session_id}", "role": "", "term": ""}]
    if len(term_found) < len(terms):
        return []
    return snippets


def _raw_forms(term):
    """Return the forms a term can take in raw JSONL bytes (markdown_plain.raw_forms).

    Project envelopes HTML-escape message bodies before JSON escapes the record.
    Match both encodings in prefilters; the decoded body still decides the final hit.
    """
    return markdown_plain.raw_forms(term)


def _rg_prefilter(terms, paths):
    """Use ripgrep to quickly prefilter file paths whose content contains every term.

    rg searches raw file bytes, so the hit set is a superset of true text hits: terms may
    appear only in tool output or JSON keys. Final correctness is enforced by downstream
    _search_session; rg only narrows thousands of files to a candidate set and avoids JSON
    parsing for files that cannot match.

    No-miss proof: user/assistant text is contained in raw file content, so every file that
    _search_session can match in message text must contain the term in raw content and will
    be selected by rg -l. Session-id matches are handled separately by the caller.

    Return set[str] path strings, or None when rg is unavailable/fails so the caller can
    fall back to a full scan.
    """
    rg_executable = _find_ripgrep()
    if not rg_executable:
        _warn_search_fallback("ripgrep executable not found")
        return None
    path_strs = [str(p) for p in paths if not devin_source.is_devin_path(p)]
    # Different terms can live in different copies. Map each file's hits back to
    # the primary transcript before intersecting the per-term candidate sets.
    companions = {}
    for path in map(Path, path_strs):
        if path.name == "transcript.jsonl" and ag_source.is_antigravity_path(path):
            full = ag_source.full_transcript_path(path)
            if full is not None:
                companions[str(full)] = str(path)
    path_strs.extend(companions)
    if not path_strs:
        return set()
    # A compressed rollout answers through its search-text sidecar when one is fresh, read
    # only: ripgrep must decompress the whole file for every term, about 20 s for 8,000
    # Codex rollouts, while the sidecar holds the same message text in a few KB.
    indexed_hits = set()
    zipped = [p for p in path_strs if transcript_io.is_compressed(p)]
    if zipped:
        known = _fresh_sidecar_prefilter(terms, zipped)
        if known is not None:
            indexed_hits, covered = known
            path_strs = [p for p in path_strs if p not in covered]
    zip_args, zip_env = _rg_zip(path_strs)
    if zip_args is None:
        return None
    candidate = None  # None = unconstrained so far; intersect per term to implement AND
    for term in terms:
        # -i is case-insensitive, aligned with _search_session's lower()+substring
        # semantics. The pattern also admits the term split by Markdown syntax, in every
        # raw spelling of its characters (markdown_plain.raw_pattern).
        if _rg_gap_ok(rg_executable):
            pattern = ["-i", "--no-messages", "-e", markdown_plain.raw_pattern(term)]
        else:
            pattern = ["-i", "-F", "--no-messages"]
            for form in _raw_forms(term):
                pattern += ["-e", form]
        # Later terms only need the files every earlier term was found in: a two-word
        # query used to read the whole library once per word.
        if candidate is not None:
            path_strs = [p for p in path_strs if companions.get(p, p) in candidate]
        # A compressed file is listed with -c, not -l: -l stops reading at the first match,
        # the zstd process ripgrep reads from then fails on a closed pipe, and ripgrep
        # reports that as an error (exit 2) and can drop the file from its listing.
        groups = (([p for p in path_strs if not transcript_io.is_compressed(p)], ["-l"]),
                  ([p for p in path_strs if transcript_io.is_compressed(p)],
                   [*zip_args, "-c", "-H", "--null"]))
        batches = []
        for group, mode in groups:
            fixed = [rg_executable, *mode, *pattern, "--"]
            fixed_bytes = sum(len(os.fsencode(arg)) + 1 for arg in fixed)
            batch, batch_bytes = [], fixed_bytes
            for path_str in group:
                arg_bytes = len(os.fsencode(path_str)) + 1
                if batch and batch_bytes + arg_bytes > RIPGREP_ARG_CHUNK_BYTES:
                    batches.append((fixed, batch))
                    batch, batch_bytes = [], fixed_bytes
                batch.append(path_str)
                batch_bytes += arg_bytes
            if batch:
                batches.append((fixed, batch))

        term_hits = set()
        for fixed, path_batch in batches:
            cmd = [*fixed, *path_batch]
            counted = "-c" in fixed
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=60 if counted else 20,
                                   env=zip_env if counted else None)
            except subprocess.TimeoutExpired:
                _warn_search_fallback("ripgrep prefilter timed out")
                return None
            except (FileNotFoundError, OSError) as e:
                _warn_search_fallback(f"ripgrep prefilter could not start ({type(e).__name__})")
                return None
            # rg exit codes: 0=matches, 1=no matches (both normal), >=2=real error
            if r.returncode not in (0, 1):
                _warn_search_fallback(f"ripgrep prefilter exited with status {r.returncode}")
                return None
            for ln in r.stdout.splitlines():
                if counted:
                    ln = ln.partition(b"\0")[0]
                if ln:
                    term_hits.add(os.fsdecode(ln) if counted else ln.decode("utf-8", "replace"))
        term_hits = {companions.get(p, p) for p in term_hits}
        candidate = term_hits if candidate is None else (candidate & term_hits)
        if not candidate:
            break  # one term already has no intersection, so AND result is empty
    return (candidate or set()) | indexed_hits


def _fresh_sidecar_prefilter(terms, paths):
    """(paths whose fresh sidecar holds every term, paths a fresh sidecar answered for).

    Reads sidecars only: never builds, refreshes or queues one, so the Agent CLI stays
    read-only. None when no sidecar store or ripgrep is available.
    """
    store = _search_text_dir()
    rg_executable = _find_ripgrep()
    if store is None or not rg_executable:
        return None
    items = _search_text_items(paths)
    indexed = search_text.prefilter(terms, items, store, rg_executable, 0,
                                    RIPGREP_ARG_CHUNK_BYTES, gaps=_rg_gap_ok(rg_executable),
                                    readonly=True)
    if indexed is None:
        return None
    hits, unindexed = indexed
    return hits, {source for source, _ in items}.difference(unindexed)


def _rg_zip(path_strs):
    """ripgrep arguments and environment for searching these paths, compressed ones included.

    ripgrep reads a `.zst` file with -z by running the `zstd` command, which a GUI or
    background launcher may not have on PATH; its line numbers and byte offsets are then
    those of the decompressed content, the coordinates every reader uses. Return
    ([], None) when no path is compressed, and (None, None) when some are but no `zstd`
    command exists, so the caller falls back to reading files itself.
    """
    if not any(transcript_io.is_compressed(p) for p in path_strs):
        return [], None
    env = transcript_io.search_zip_env()
    if env is None:
        _warn_search_fallback("compressed sessions need the zstd command for ripgrep")
        return None, None
    return ["-z"], env


def _search_text_dir():
    """Where search-text sidecars live, or None to search raw files only.

    SESSION_LOGBOOK_SEARCH_TEXT names the directory (or "off"), mirroring
    SESSION_LOGBOOK_HISTORY_INDEX. Otherwise the sidecars sit next to the state file, so a
    launcher that rebinds STATE_FILE gets its own. A process whose source roots are not
    the user's real ones (a test fixture) writes none unless the variable is set.
    """
    configured = os.environ.get("SESSION_LOGBOOK_SEARCH_TEXT")
    if configured == "off":
        return None
    if configured:
        return Path(configured).expanduser()
    if (PROJECTS_DIR != Path.home() / ".claude" / "projects"
            or codex_source.CODEX_ROOT != Path.home() / ".codex" / "sessions"):
        return None
    return STATE_FILE.parent / "search-text"


def _search_text_items(paths):
    """(source path string, kind) for every path that gets a sidecar.

    Devin, Pi and Antigravity are handled outside the sidecars. Antigravity's
    searchable content can change when its companion changes independently.
    """
    items = []
    roots = (str(codex_source.CODEX_ROOT), str(codex_source.CODEX_ARCHIVED_ROOT),
             str(pi_source.PI_SESSIONS_ROOT), str(devin_source.DEVIN_ROOT),
             *map(str, ag_source.brain_roots()))
    for p in paths:
        key = (str(p), roots)
        kind = _SEARCH_TEXT_KINDS.get(key)
        if kind is None:
            if len(_SEARCH_TEXT_KINDS) > 100_000:
                _SEARCH_TEXT_KINDS.clear()
            if (devin_source.is_devin_path(p) or _is_pi_path(p)
                    or (Path(p).name == "transcript.jsonl" and ag_source.is_antigravity_path(p))):
                kind = ""
            else:
                kind = "codex" if codex_source.is_codex_path(p) else "generic"
            _SEARCH_TEXT_KINDS[key] = kind
        if kind:
            items.append((key[0], kind))
    return items


_SEARCH_TEXT_KINDS = {}  # remembered per path and source roots: asked for every file per search


def _text_index(terms, paths):
    """(paths whose sidecar holds every term, paths a fresh sidecar answered for), or None.

    None when no sidecar can be used at all (no store, no ripgrep, a ripgrep failure);
    every path is then the raw-file prefilter's to answer.
    """
    store = _search_text_dir()
    rg_executable = _find_ripgrep()
    if store is None or not rg_executable:
        return None
    items = _search_text_items(paths)
    indexed = search_text.prefilter(terms, items, store, rg_executable,
                                    SEARCH_TEXT_INLINE_BYTES, RIPGREP_ARG_CHUNK_BYTES,
                                    gaps=_rg_gap_ok(rg_executable))
    if indexed is None:
        _warn_search_fallback("search-text sidecars unusable for this query")
        return None
    hits, unindexed = indexed
    return hits, {source for source, _ in items}.difference(unindexed)


def _text_prefilter(terms, paths):
    """Paths whose searchable text may hold every term; same contract as _rg_prefilter.

    Uses the search-text sidecars where they are fresh (see sources/search_text.py) and
    the raw-file prefilter for every other path, so a missing or stale sidecar costs time,
    never a result. None when ripgrep is unavailable, as for _rg_prefilter.

    """
    index = _text_index(terms, paths)
    if index is None:
        return _rg_prefilter(terms, paths)
    hits, covered = index
    keys = [str(p) for p in paths]
    rest = [p for p, key in zip(paths, keys) if key not in covered]
    raw = _rg_prefilter(terms, rest) if rest else set()
    if raw is None:
        return None
    return {key for key in keys if key in hits} | raw


def build_search_text(paths=None):
    """Build every search-text sidecar now; return (fresh, total). For scripts."""
    store = _search_text_dir()
    if store is None:
        return 0, 0
    if paths is None:
        paths = [Path(m["jsonl_path"]) for _, m in _search_order()]
    items = _search_text_items(paths)
    return search_text.build(items, store), len(items)


_RG_PCRE2 = {}
_RG_GAP_OK = {}
# ripgrep before 14.1.1 can miss lines a regex with inner literals should match (BurntSushi/
# ripgrep#2884, a grep-regex optimization): exactly the shape of markdown_plain's gap
# patterns. With such a ripgrep, search keeps the literal patterns it used before Markdown
# syntax was ignored, so it is never worse than before; a term Markdown split apart is then
# found only where ripgrep is not used.
RIPGREP_GAP_MIN_VERSION = (14, 1, 1)


def _rg_gap_ok(rg_executable):
    """Whether this ripgrep can run markdown_plain's gap patterns without missing lines."""
    if rg_executable not in _RG_GAP_OK:
        version = None
        try:
            r = subprocess.run([rg_executable, "--version"], capture_output=True, timeout=5)
            m = re.match(rb"ripgrep (\d+)\.(\d+)\.(\d+)", r.stdout)
            if m:
                version = tuple(int(x) for x in m.groups())
        except (OSError, subprocess.TimeoutExpired):
            pass
        ok = version is not None and version >= RIPGREP_GAP_MIN_VERSION
        if not ok:
            print(f"[warn] full-text search: ripgrep {version or 'of unknown version'} is older "
                  f"than {'.'.join(map(str, RIPGREP_GAP_MIN_VERSION))}; words split by Markdown "
                  "syntax are found only where ripgrep is not used", file=sys.stderr)
        _RG_GAP_OK[rg_executable] = ok
    return _RG_GAP_OK[rg_executable]


def _rg_has_pcre2(rg_executable):
    if rg_executable not in _RG_PCRE2:
        try:
            r = subprocess.run([rg_executable, "--pcre2-version"], capture_output=True, timeout=5)
            _RG_PCRE2[rg_executable] = r.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            _RG_PCRE2[rg_executable] = False
    return _RG_PCRE2[rg_executable]


def _rg_matching_lines(terms, paths, long_line_paths=()):
    """Yield (path, line_number, byte_offset, raw_line) for lines containing any term.

    Lines of one file arrive together and in file order; ripgrep prints each file's
    matches as one block. Matching is case-insensitive and admits a term split by
    Markdown syntax, like the file-level prefilter. Raises RuntimeError when ripgrep is
    unavailable or fails, so the caller can fall back to reading whole files.

    For a path in `long_line_paths`, a line longer than SEARCH_LONG_LINE_BYTES is not
    sent through the pipe: raw_line is None and the caller reads it from byte_offset if
    it needs it.
    """
    rg_executable = _find_ripgrep()
    if not rg_executable:
        raise RuntimeError("ripgrep executable not found")
    zip_args, zip_env = _rg_zip(paths)
    if zip_args is None:
        raise RuntimeError("compressed sessions need the zstd command for ripgrep")
    fixed = [rg_executable, "--no-messages", "-a", "-i", "-n", "-b", "-H", "--null",
             "--no-heading", "--color", "never", *zip_args]
    gaps = _rg_gap_ok(rg_executable)
    if _rg_has_pcre2(rg_executable):
        # Skip occurrences inside JSON keys ("timestamp", "sessionId", ...), which appear
        # on nearly every line. Inside a JSON string a quote is always escaped, so a term
        # followed by identifier characters and '":' can only be (part of) a key.
        fixed.append("-P")
        for term in terms:
            for regex in ([markdown_plain.raw_pattern(term)] if gaps
                          else [re.escape(form) for form in _raw_forms(term)]):
                fixed += ["-e", regex + '(?![A-Za-z0-9_]*":)']
    elif gaps:
        for term in terms:
            fixed += ["-e", markdown_plain.raw_pattern(term)]
    else:
        fixed.append("-F")
        for term in terms:
            for form in _raw_forms(term):
                fixed += ["-e", form]
    long_line_paths = set(long_line_paths)
    short = [*fixed, "--max-columns", str(SEARCH_LONG_LINE_BYTES), "--"]
    fixed.append("--")
    batches = []
    for group, args in (([p for p in paths if p not in long_line_paths], fixed),
                        ([p for p in paths if p in long_line_paths], short)):
        fixed_bytes = sum(len(os.fsencode(arg)) + 1 for arg in args)
        batch, batch_bytes = [], fixed_bytes
        for path_str in group:
            arg_bytes = len(os.fsencode(path_str)) + 1
            if batch and batch_bytes + arg_bytes > RIPGREP_ARG_CHUNK_BYTES:
                batches.append((args, batch))
                batch, batch_bytes = [], fixed_bytes
            batch.append(path_str)
            batch_bytes += arg_bytes
        if batch:
            batches.append((args, batch))
    for args, path_batch in batches:
        try:
            proc = subprocess.Popen([*args, *path_batch], stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, env=zip_env)
        except OSError as e:
            raise RuntimeError(f"ripgrep could not start ({type(e).__name__})")
        try:
            for raw in proc.stdout:
                path, sep, rest = raw.partition(b"\0")
                number, _, rest = rest.partition(b":")
                offset, _, content = rest.partition(b":")
                if not sep or not number.isdigit() or not offset.isdigit():
                    raise RuntimeError("unexpected ripgrep output")
                if content.endswith(b"\n"):
                    content = content[:-1]
                # A JSONL line starts with "{", so this can only be ripgrep's placeholder
                # for a line longer than --max-columns.
                if args is short and content.startswith(b"[Omitted long"):
                    content = None
                yield os.fsdecode(path), int(number), int(offset), content
        finally:
            proc.stdout.close()
            code = proc.wait()
        # rg exit codes: 0=matches, 1=no matches (both normal), >=2=real error
        if code not in (0, 1):
            raise RuntimeError(f"ripgrep exited with status {code}")


# One copy of the Codex message test, shared with the search-text sidecars.
_codex_message = search_text.codex_message
_CODEX_LINE_HEAD = search_text.CODEX_LINE_HEAD


def _codex_long_line(path, offset):
    """The Codex line at `offset` when it could be a message, else None.

    Most long Codex lines are compaction archives, world-state snapshots and tool output,
    which _codex_message rejects after parsing up to a megabyte each. The first bytes name
    the record type; only a line they do not rule out is read in full. The returned line
    keeps a missing final newline missing, so the caller still skips an unfinished record.
    """
    try:
        with transcript_io.open_binary(path) as f:
            f.seek(offset)
            if search_text.codex_ruled_out(f.read(512)):
                return None
            f.seek(offset)
            line = f.readline()
    except OSError:
        return None
    return line[:-1] if line.endswith(b"\n") else line


def _codex_long_lines(path, offsets):
    """{offset: line} for each offset _codex_long_line would return a line for.

    Reads the content forward once, so a compressed file is decompressed once however many
    of its long lines matched. Offsets must be line starts, as ripgrep reports them.
    """
    found = {}
    if not offsets:
        return found
    try:
        with transcript_io.open_stream(path) as f:
            position = 0
            for offset in sorted(set(offsets)):
                while position < offset:
                    chunk = f.read(min(offset - position, 1 << 20))
                    if not chunk:
                        return found
                    position += len(chunk)
                line = f.readline()
                position += len(line)
                if not line or search_text.codex_ruled_out(line[:512]):
                    continue
                found[offset] = line[:-1] if line.endswith(b"\n") else line
    except OSError:
        pass
    return found


def _search_by_matching_lines(terms, entries, chains, read=None):
    """Search entries using only lines that contain a term; return {path: read's result}.

    entries: [(meta, jsonl_path, kind)] with kind "generic", "codex" or "full".
    chains: {str(codex path): [(resolved file, last line or None)]} in history order.
    read(meta, jsonl_path, lines=None, codex_messages=None) searches one session: from the
    given lines (generic), the given Codex messages, or the whole file when neither is
    given. The dashboard's read is _search_session / _search_codex_history; the Agent CLI
    passes its own, so both select lines the same way. Every candidate file is streamed: a
    session may match one term by title or id and another in content. A file ripgrep
    reports in two separate blocks is read in full.
    """
    if read is None:
        def read(meta, jsonl_path, lines=None, codex_messages=None):
            if codex_messages is not None:
                return _search_codex_history(jsonl_path, terms, meta, messages=codex_messages)
            return _search_session(jsonl_path, terms, meta, lines=lines)
    by_path = {str(path): (meta, path) for meta, path, kind in entries if kind == "generic"}
    codex_files = {f for chain in chains.values() for f, _ in chain}
    stream_files = sorted(set(by_path) | codex_files)
    results, codex_hits, finished, reread = {}, {}, set(), set()
    sizes = {}

    def lines_of(first, rest):
        yield first
        yield from rest

    records = _rg_matching_lines(terms, stream_files, codex_files)
    failure = []

    def advance():
        # A matcher below swallows exceptions from its line source, so a ripgrep
        # failure must be recorded here and re-raised after the stream ends.
        try:
            return next(records, None)
        except RuntimeError as e:
            failure.append(e)
            return None

    pending = advance()
    while pending is not None:
        path = pending[0]

        def same_file():
            nonlocal pending
            while pending is not None and pending[0] == path:
                yield pending
                pending = advance()

        if path in finished:
            reread.add(path)
            for _ in same_file():
                pass
            continue
        finished.add(path)
        if path in by_path:
            meta, jsonl_path = by_path[path]
            rows = ((number, raw.decode("utf-8", "replace"))
                    for _, number, _, raw in same_file() if raw is not None)
            results[path] = read(meta, jsonl_path, lines=rows)
            for _ in same_file():  # drain lines left after an early stop
                pass
        else:
            if path not in sizes:
                try:
                    sizes[path] = transcript_io.content_size(path)
                except OSError:
                    sizes[path] = 0
            rows = same_file()
            if transcript_io.is_compressed(path):
                # Fetch every long line of a compressed file in one decompressing pass:
                # one read per line decompressed the whole file again for each, which for
                # a large archive was minutes per search.
                rows = list(rows)
                long_lines = _codex_long_lines(path, [r[2] for r in rows if r[3] is None])
                rows = [(r[0], r[1], r[2], long_lines.get(r[2]) if r[3] is None else r[3])
                        for r in rows]
            for _, number, offset, raw in rows:
                if raw is None and not transcript_io.is_compressed(path):
                    raw = _codex_long_line(path, offset)
                if raw is None:
                    continue
                # A final line without a newline is still being written; the history
                # reader skips it, so search does too.
                if offset + len(raw) + 1 > sizes[path]:
                    continue
                message = _codex_message(raw)
                if message and search_engine.holds_any(message[1], terms):
                    codex_hits.setdefault(path, []).append((number, *message))

    if failure:
        raise failure[0]
    for path in reread:
        if path in by_path:
            meta, jsonl_path = by_path[path]
            results[path] = read(meta, jsonl_path)
    for meta, jsonl_path, kind in entries:
        key = str(jsonl_path)
        if kind == "generic" and key not in results:
            results[key] = read(meta, jsonl_path, lines=[])
        elif kind == "codex":
            chain = chains[key]
            if any(f in reread for f, _ in chain):
                results[key] = read(meta, jsonl_path)
                continue
            # A branch's parent pages belong to the parent: search only this session's own.
            own_id = (_codex_head_meta(jsonl_path) or {}).get("id")
            messages = [(f, number, role, text)
                        for f, last in chain
                        if own_id is None or (_codex_head_meta(Path(f)) or {}).get("id") == own_id
                        for number, role, text in codex_hits.get(f, ())
                        if last is None or number <= last]
            results[key] = read(meta, jsonl_path, codex_messages=messages)
        elif kind == "full":
            results[key] = read(meta, jsonl_path)
    return results


def _search_order():
    """(key, meta) for every searchable record, newest activity first.

    Ties are broken by key so that a paging cursor names one exact position.
    """
    snapshot = _search_cache_items()
    ordered = sorted(snapshot, key=lambda kv: (activity_time(kv[1]), kv[0]), reverse=True)
    from sources import codex_history
    selected = {str(path) for path in codex_history.canonical_paths(
        [Path(m['jsonl_path']) for _, m in ordered], read_meta=_codex_head_meta)}
    return [(key, meta) for key, meta in ordered if str(meta['jsonl_path']) in selected]


def _search_cache_items():
    """(key, meta) pairs of the session cache, without waiting behind a running scan.

    When no scan is running the cache is read as it is now. While one is running (a list
    refresh from any open dashboard), the pairs the previous scan left are used: at most
    one scan old, and the page refreshes the list after a search to catch anything newer.
    Only a search that finds no earlier snapshot at all waits for the scan.
    """
    global _search_snapshot
    if _SCAN_LOCK.acquire(blocking=False):
        try:
            # Prefer the known session list in cache, with disk scan fallback
            if not _cache:
                scan_sessions()
            _search_snapshot = list(_cache.items())
            return _search_snapshot
        finally:
            _SCAN_LOCK.release()
    snapshot = _search_snapshot
    if snapshot is not None:
        return snapshot
    with _SCAN_LOCK:  # a scan on another thread is changing the cache
        if not _cache:
            scan_sessions()
        return list(_cache.items())


def _search_conversations():
    """Conversation facts by record id for search hits, without waiting behind a scan.

    _conversation_views reads the cache, which a running scan is changing; while one runs,
    the views the last completed computation left are used, matching the snapshot
    _search_cache_items returns in that case.
    """
    if _SCAN_LOCK.acquire(blocking=False):
        try:
            return _conversation_views()[0]
        finally:
            _SCAN_LOCK.release()
    if _conversation_memo["generation"] is not None:
        return _conversation_memo["by_record"]
    with _SCAN_LOCK:
        return _conversation_views()[0]


def search_sessions(query: str):
    """Full-text search all sessions. Return [{id, snippets}, ...] sorted by activity descending."""
    terms = [t.lower() for t in query.split() if t]
    if not terms:
        return []
    return _search_slice(terms, _search_order())


def _encode_search_cursor(key, meta):
    return f"{activity_time(meta)!r}|{key}"


def _decode_search_cursor(cursor):
    """Return (activity, key) or None for a malformed cursor."""
    stamp, sep, key = str(cursor or "").partition("|")
    if not sep or not key:
        return None
    try:
        return float(stamp), key
    except ValueError:
        return None


def search_sessions_page(query: str, limit: int, cursor=None):
    """Search newest-first and stop once `limit` sessions have matched.

    Most searches are for recent work, and searching every file costs time proportional
    to how many of them match. This walks the same order search_sessions returns, in
    growing slices, and returns {"hits", "next"}: `next` is an opaque cursor naming the
    last record searched, or None once the whole library has been covered. Concatenating
    every page gives exactly search_sessions(query) for a library that did not change
    in between; a record whose activity moves past the cursor between pages is searched
    on the next fresh query, not on this one.

    `searched` and `total` say how far through the library this page reached (records,
    counted from the newest), so the page can show how much of a search is done.
    """
    terms = [t.lower() for t in query.split() if t]
    if not terms:
        return {"hits": [], "next": None, "searched": 0, "total": 0}
    ordered = _search_order()
    total = len(ordered)
    if cursor:
        after = _decode_search_cursor(cursor)
        if after is None:
            raise ValueError("invalid search cursor")
        ordered = [(key, meta) for key, meta in ordered
                   if (activity_time(meta), key) < after]
    hits, start, size = [], 0, SEARCH_PAGE_FIRST_SLICE
    began = time.monotonic()
    while start < len(ordered) and len(hits) < limit:
        chunk = ordered[start:start + size]
        hits.extend(_search_slice(terms, chunk))
        start += len(chunk)
        size = min(size * 2, SEARCH_PAGE_MAX_SLICE)
        spent = time.monotonic() - began
        if spent >= SEARCH_PAGE_MAX_S or (hits and spent >= SEARCH_PAGE_SOON_S):
            break
    nxt = _encode_search_cursor(*ordered[start - 1]) if start < len(ordered) else None
    return {"hits": hits, "next": nxt, "searched": total - len(ordered) + start, "total": total}


_PI_PATH_MEMO = {}


def _is_pi_path(path):
    """pi_source.is_pi_path, remembered per path: it resolves symlinks on every call."""
    key = (str(path), str(pi_source.PI_SESSIONS_ROOT))
    if key not in _PI_PATH_MEMO:
        if len(_PI_PATH_MEMO) > 100_000:
            _PI_PATH_MEMO.clear()
        _PI_PATH_MEMO[key] = pi_source.is_pi_path(path)
    return _PI_PATH_MEMO[key]


_CODEX_HEAD_MEMO = {}


def _codex_head_meta(path):
    """codex_source._read_session_meta, remembered while the file is unchanged.

    A rollout's first line can carry the whole base prompt, so reading it for thousands of
    files on every search is a measurable cost. Search only reads the result.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = str(path)
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    held = _CODEX_HEAD_MEMO.get(key)
    if held is None or held[0] != stamp:
        if len(_CODEX_HEAD_MEMO) > 100_000:
            _CODEX_HEAD_MEMO.clear()
        held = (stamp, codex_source._read_session_meta(Path(path)))
        _CODEX_HEAD_MEMO[key] = held
    return held[1]


def _continuation_files(paths):
    """{continuation: [physical files its history reads]} for every one whose files are known.

    A complete chain lists its pages; an incomplete one (say, a parent that cannot be
    verified) lists the files its full read would draw from. Either way a term missing
    from all of them cannot be in that history's messages. None for a continuation the
    index cannot plan (or no index at all): it must be read in full.
    """
    from sources import codex_history, history_index
    incomplete = {}
    chains = history_index.segment_paths(paths, codex_history.resolve, incomplete)
    if chains is None:
        return {}, {}
    files = {path: [f for f, _ in chain] for path, chain in chains.items() if chain}
    files.update(incomplete)
    return chains, files


def _chain_term_hits(terms, files_by_path, prefilter=None):
    """Search each term across the physical files of this slice's continuations.

    A list of file sets, one per term, or None when the prefilter cannot answer. The Agent
    CLI passes the raw-file prefilter (_rg_prefilter), which writes nothing.
    """
    prefilter = prefilter or _text_prefilter
    chain_files = sorted({f for files in files_by_path.values() for f in files})
    term_hits = []
    for term in terms:
        hits = prefilter([term], [Path(f) for f in chain_files]) if chain_files else set()
        if hits is None:
            term_hits = None
            break
        term_hits.append(hits)
    return term_hits


def _named_by_terms(meta, path, terms):
    """Whether a term is in the session's id, file name or title, which file content may lack.

    The file prefilter searches content, so a session found only by a pasted id or by its
    title would be skipped. The dashboard and the Agent CLI both keep such a file; the
    session matcher then decides. meta may be {} when no scan entry exists.
    """
    id_blob = (str(meta.get("id") or "") + " " + path.stem).lower()
    title_blob = (str(meta.get("custom_title") or "") + " "
                  + str(_state.get(meta.get("id"), {}).get("title_override") or "")).lower()
    return any(t in id_blob or t in title_blob for t in terms)


def _line_entries(candidates, inherited, chains):
    """How each candidate session is read when lines are streamed: (entries, line_chains).

    The input of _search_by_matching_lines, for the dashboard and the Agent CLI alike.
    candidates: [(meta, path)]; inherited: the Codex continuations among them; chains:
    _continuation_files' chains. Claude, Kimi and Antigravity are read line by line from
    ripgrep ("generic"); Codex through its history's pages ("codex"); Pi, Devin, an
    Antigravity log with a full transcript beside it and a continuation whose pages are
    unknown are read whole ("full").
    """
    entries, line_chains = [], {}
    for meta, jsonl_path in candidates:
        key = str(jsonl_path)
        if (devin_source.is_devin_path(jsonl_path) or _is_pi_path(jsonl_path)
                or (meta.get("source") == "antigravity"
                    and ag_source.full_transcript_path(jsonl_path) is not None)):
            entries.append((meta, jsonl_path, "full"))
        elif codex_source.is_codex_path(jsonl_path):
            if jsonl_path in inherited:
                chain = chains.get(jsonl_path)
                if not chain:
                    entries.append((meta, jsonl_path, "full"))
                    continue
                line_chains[key] = [(f, last) for f, last in chain[:-1]] + [(chain[-1][0], None)]
            else:
                line_chains[key] = [(str(jsonl_path.resolve()), None)]
            entries.append((meta, jsonl_path, "codex"))
        else:
            entries.append((meta, jsonl_path, "generic"))
    return entries, line_chains


def _search_slice(terms, ordered):
    """Search only this slice's sources and inherited segments, retaining activity order."""
    # A cached transcript may have been removed since the last scan. Passing it to
    # ripgrep makes the entire batch fail and sends every live record through Python.
    entries = [(meta, Path(meta["jsonl_path"])) for _, meta in ordered]
    live = [(meta, path) for meta, path in entries if devin_source.is_devin_path(path) or path.is_file()]
    if not live:
        return []
    paths = [path for _, path in live]
    prefiltered = _text_prefilter(terms, paths)
    inherited = {path for path in paths if codex_source.is_codex_path(path)
                 and (_codex_head_meta(path) or {}).get("history_base")}
    chains, chain_hit = {}, {}
    if inherited and prefiltered is not None:
        # A continuation's text lives in its own page and the pages it inherits, so it is
        # prefiltered through all of them: complete chains and incomplete ones alike. One
        # whose files are unknown is read in full.
        chains, files_by_path = _continuation_files(inherited)
        term_hits = _chain_term_hits(terms, files_by_path)
        if term_hits is not None:
            for path, files in files_by_path.items():
                chain_hit[str(path)] = all(any(f in hits for f in files) for hits in term_hits)

    candidates = []
    for meta, jsonl_path in live:
        is_devin = devin_source.is_devin_path(jsonl_path)
        passed = chain_hit.get(str(jsonl_path))
        if passed is None:
            passed = (is_devin or jsonl_path in inherited or prefiltered is None
                      or str(jsonl_path) in prefiltered)
        if not passed and not _named_by_terms(meta, jsonl_path, terms):
            continue
        candidates.append((meta, jsonl_path))

    # Read only the lines that contain a term instead of whole files, whose size is
    # mostly tool output. Every matcher already skips other lines, so results are
    # unchanged. Terms that JSON escapes are also matched in their escaped raw form.
    found = None
    line_mode = prefiltered is not None
    if line_mode:
        entries, line_chains = _line_entries(candidates, inherited, chains)
        try:
            found = _search_by_matching_lines(terms, entries, line_chains)
        except RuntimeError as e:
            _warn_search_fallback(f"line search unavailable ({e})")
            found = None

    # A hit keeps its own record id, path and line anchors so the evidence stays traceable,
    # and carries the conversation it belongs to so a caller can fold hits without losing
    # which physical file each snippet came from.
    conversations = None

    results = []
    for meta, jsonl_path in candidates:
        if found is not None:
            snippets = found.get(str(jsonl_path), [])
        else:
            snippets = _search_session(jsonl_path, terms, meta)
        if snippets:
            if conversations is None:
                try:
                    conversations = _search_conversations()
                except Exception as e:  # Identity is additive; keep every hit on failure.
                    print(f"[warn] conversation identity unavailable for search: {e}", file=sys.stderr)
                    conversations = {}
            facts = conversations.get(meta["id"]) or {}
            results.append({"id": meta["id"], "snippets": snippets,
                            "conversation_id": facts.get("conversation_id", meta["id"]),
                            "conversation_current_id":
                                facts.get("conversation_current_id", meta["id"])})

    return results


# ---------- Recent files (project-level) ----------
# Exclude list for non-git-repo fallback traversal
_FALLBACK_EXCLUDE_DIRS = {
    ".git", "node_modules", ".venv", "venv", "__pycache__",
    ".next", ".nuxt", "dist", "build", "out", ".turbo",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".cache",
    ".gradle", ".idea", ".vscode-test", "target",
}
_FALLBACK_EXCLUDE_FILES = {".DS_Store"}


def _resolve_known_project_root(root: str):
    """Resolve root only when it belongs to a project discovered from a session.

    The Files panel intentionally reads project files, but an HTTP caller must not be
    able to replace that project root with an arbitrary directory such as the user's
    home directory. Return the canonical Path or None when it is not in the session
    cache.
    """
    if not _cache:
        scan_sessions()
    for meta in list(_cache.values()):
        project_path = meta.get("project_path")
        # The frontend receives this exact value from session metadata and returns it.
        # Do not construct a Path from the HTTP value; select the trusted cached value.
        if not project_path or root != project_path:
            continue
        try:
            return Path(project_path).resolve()
        except (OSError, RuntimeError):
            return None
    return None


def _stat_safe(p: Path):
    try:
        return p.stat()
    except OSError:
        return None


def _get_file_status_map(root_path: Path):
    """Run `git status --porcelain=v1 -b -z` to get per-file status.

    Return (branch, {rel_path: status_char}). For non-git repos or command failures, return
    (None, {}). Status character rules:
      - `XY == '??'` -> '??' (untracked)
      - `XY == '!!'` -> skip ignored files
      - X != ' ' (including A/M/D/R/C) wins as staged status
      - otherwise use Y as unstaged status
    Rename/copy records (X or Y is R/C) are followed by a NUL-separated from-path; skip it.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(root_path), "status", "--porcelain=v1", "-b", "-z"],
            capture_output=True, timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None, {}
    if result.returncode != 0:
        return None, {}

    parts = result.stdout.split(b"\0")
    branch = None
    if parts and parts[0].startswith(b"## "):
        head = parts[0][3:].decode("utf-8", errors="replace")
        # "main...origin/main [ahead 1, behind 2]", "main", or "HEAD (no branch)"
        m = re.match(r"^([^.\s]+)", head)
        if m:
            branch = m.group(1)
        records = parts[1:]
    else:
        records = parts

    status_map = {}
    skip_next = False
    for r in records:
        if skip_next:
            skip_next = False
            continue
        if len(r) < 3:
            continue
        x, y = chr(r[0]), chr(r[1])
        rel = r[3:].decode("utf-8", errors="replace")
        if x in ("R", "C") or y in ("R", "C"):
            # rename / copy: next NUL record is from-path; skip it
            skip_next = True
        xy = x + y
        if xy == "!!":
            continue  # ignored; skip as requested
        if xy == "??":
            status_map[rel] = "??"
            continue
        # staged wins: X column is non-empty
        if x != " ":
            status_map[rel] = x
        else:
            status_map[rel] = y

    return branch, status_map


def list_recent_files(root: str, limit: int = 50, include_ignored: bool = False):
    """List recently modified files under root, honoring .gitignore by default.

    Prefer `git ls-files` to collect tracked and untracked files. On failure or outside a git
    repo, fall back to os.walk with the exclude list. Merge git status markers in the same pass.

    Arguments:
      include_ignored=False (default): ls-files uses --exclude-standard and honors gitignore.
      include_ignored=True: omit --exclude-standard so ignored files appear, then filter obvious
                            noisy directories with _FALLBACK_EXCLUDE_DIRS.

    Return {root, git, branch, files:[{rel, path, mtime, size, status}, ...]}.
    """
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        return {
            "root": str(root_path), "git": False, "branch": None,
            "files": [], "error": "root not a directory",
        }

    # Get the per-file status map first; command failure is non-fatal and leaves the map empty
    branch, status_map = _get_file_status_map(root_path)

    files = []
    used_git = False
    try:
        ls_cmd = ["git", "-C", str(root_path), "ls-files", "--cached", "--others"]
        if not include_ignored:
            ls_cmd.append("--exclude-standard")
        ls_cmd.append("-z")
        result = subprocess.run(ls_cmd, capture_output=True, timeout=10)
        if result.returncode == 0:
            used_git = True
            seen = set()
            for rel_b in result.stdout.split(b"\0"):
                if not rel_b:
                    continue
                rel = rel_b.decode("utf-8", errors="replace")
                # In include_ignored mode, run the Python-side exclude list to avoid node_modules/.next noise
                if include_ignored and any(
                    seg in _FALLBACK_EXCLUDE_DIRS for seg in rel.split("/")
                ):
                    continue
                full = root_path / rel
                st = _stat_safe(full)
                if not st or not full.is_file():
                    continue
                seen.add(rel)
                files.append({
                    "rel": rel,
                    "path": str(full),
                    "mtime": st.st_mtime,
                    "size": st.st_size,
                    "status": status_map.get(rel, ""),
                })
            # Add deleted files present in status_map but missing from ls-files (deleted worktree / staged delete)
            if status_map:
                import time as _time
                now = _time.time()
                for rel, status in status_map.items():
                    if rel in seen:
                        continue
                    if status != "D":
                        continue
                    full = root_path / rel
                    files.append({
                        "rel": rel,
                        "path": str(full),
                        "mtime": now,
                        "size": 0,
                        "status": "D",
                    })
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass

    if not used_git:
        for dirpath, dirnames, filenames in os.walk(root_path):
            dirnames[:] = [d for d in dirnames if d not in _FALLBACK_EXCLUDE_DIRS]
            for fn in filenames:
                if fn in _FALLBACK_EXCLUDE_FILES:
                    continue
                full = Path(dirpath) / fn
                st = _stat_safe(full)
                if not st:
                    continue
                rel = str(full.relative_to(root_path))
                files.append({
                    "rel": rel,
                    "path": str(full),
                    "mtime": st.st_mtime,
                    "size": st.st_size,
                    "status": status_map.get(rel, ""),
                })

    files.sort(key=lambda x: x["mtime"], reverse=True)
    return {
        "root": str(root_path),
        "git": used_git,
        "branch": branch if used_git else None,
        "files": files[:limit],
    }


def find_files_by_name(root: str, query: str, limit: int = 300, include_ignored: bool = False):
    """Search for files by filename across the whole root subtree using fd.

    This aligns ignored-file semantics with list_recent_files. It is separate from Recent
    files, which lists by mtime; this answers "I know a file named xxx exists, find it in
    this tree" and avoids awkward Finder filename filtering.

    Matching rules:
      - fd matches basename by default, i.e. filename search. If query contains `/`, switch
        to --full-path so directory/name fragments such as `docs/decision` can match.
      - --fixed-strings treats query literally, so `.` in `server.py` is not a regex wildcard.
      - smart case: all-lowercase query is case-insensitive; uppercase makes it sensitive.

    Ignored semantics match list_recent_files:
      - include_ignored=False (default): honor .gitignore; --hidden includes tracked dotfiles,
        and fd skips .git automatically.
      - include_ignored=True: use --no-ignore and explicit _FALLBACK_EXCLUDE_DIRS excludes for
        noisy directories such as node_modules/.next/__pycache__, matching recent-files.

    Return {root, query, files:[{rel, path, mtime, size, status}], matched, truncated, error?}.
    status reuses the git status map for visual consistency with recent-files; empty outside git.
    """
    root_path = Path(root).resolve()
    q = (query or "").strip()
    if not root_path.is_dir():
        return {"root": str(root_path), "query": q, "files": [],
                "matched": 0, "truncated": False, "error": "root not a directory"}
    if not q:
        return {"root": str(root_path), "query": "", "files": [],
                "matched": 0, "truncated": False}

    cmd = ["fd", "--type", "f", "--hidden", "--color", "never",
           "--absolute-path", "--fixed-strings"]
    if "/" in q:
        cmd.append("--full-path")
    if include_ignored:
        cmd.append("--no-ignore")
        for d in _FALLBACK_EXCLUDE_DIRS:
            cmd += ["--exclude", d]
    else:
        cmd += ["--exclude", ".git"]  # redundant guard; fd also skips .git by default
    cmd += ["--", q, str(root_path)]

    try:
        result = subprocess.run(cmd, capture_output=True, timeout=10)
    except FileNotFoundError:
        return {"root": str(root_path), "query": q, "files": [],
                "matched": 0, "truncated": False,
                "error": "fd not installed (brew install fd)"}
    except (subprocess.TimeoutExpired, OSError) as e:
        return {"root": str(root_path), "query": q, "files": [],
                "matched": 0, "truncated": False, "error": f"fd failed: {e}"}

    # fd exit code: 0 is normal, including zero hits; nonzero with no output is an error
    if result.returncode not in (0,) and not result.stdout:
        err = result.stderr.decode("utf-8", errors="replace").strip()
        return {"root": str(root_path), "query": q, "files": [],
                "matched": 0, "truncated": False,
                "error": err or f"fd exit {result.returncode}"}

    # Reuse recent-files per-file git status for visual consistency
    _branch, status_map = _get_file_status_map(root_path)

    files = []
    for line in result.stdout.split(b"\n"):
        if not line:
            continue
        full_s = line.decode("utf-8", errors="replace")
        full = Path(full_s)
        st = _stat_safe(full)
        if not st or not full.is_file():
            continue
        try:
            rel = str(full.relative_to(root_path))
        except ValueError:
            rel = full.name
        files.append({
            "rel": rel,
            "path": full_s,
            "mtime": st.st_mtime,
            "size": st.st_size,
            "status": status_map.get(rel, ""),
        })

    matched = len(files)
    files.sort(key=lambda x: x["mtime"], reverse=True)
    return {
        "root": str(root_path),
        "query": q,
        "files": files[:limit],
        "matched": matched,
        "truncated": matched > limit,
    }


def open_file_in_system(file_path: str, root: str, reveal: bool = False) -> tuple[bool, str]:
    """Open a file with macOS `open`, requiring file_path to stay inside root.

    With reveal=True, use `open -R` to highlight the file in Finder rather than opening it
    with the default app. Return (ok, error_msg).
    """
    try:
        root_real = Path(root).resolve()
        file_real = Path(file_path).resolve()
    except OSError as e:
        return False, f"resolve failed: {e}"

    if not file_real.exists():
        return False, "file not found"
    try:
        file_real.relative_to(root_real)
    except ValueError:
        return False, "path escapes root"

    cmd = ["open", "-R", str(file_real)] if reveal else ["open", str(file_real)]
    try:
        subprocess.Popen(cmd)
        return True, ""
    except (FileNotFoundError, OSError) as e:
        return False, f"open failed: {e}"


# ---------- PWA static assets (inline constants, keeping the single-file style) ----------
PWA_MANIFEST = json.dumps({
    "name": "Session Logbook",
    "short_name": "Logbook",
    "description": "Find and re-read local Claude Code, Codex, Antigravity, Kimi Code, Devin Local, and Pi agent sessions.",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "background_color": "#f7f7f5",
    "theme_color": "#1a1a1a",
    "icons": [
        {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
        {"src": "/icon-maskable.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "maskable"},
    ],
}, ensure_ascii=False)

# Regular icon: reuse the favicon visual language of stacked cards plus an orange notification dot on a 512x512 canvas
PWA_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <rect width="512" height="512" rx="96" fill="#f7f7f5"/>
  <g transform="translate(72,72)">
    <rect x="0" y="120" width="288" height="240" rx="36" fill="#1a1a1a" opacity="0.25"/>
    <rect x="32" y="72" width="288" height="240" rx="36" fill="#1a1a1a" opacity="0.55"/>
    <rect x="64" y="24" width="288" height="240" rx="36" fill="#1a1a1a"/>
    <rect x="112" y="88" width="160" height="22" rx="11" fill="#ffffff" opacity="0.92"/>
    <rect x="112" y="136" width="200" height="22" rx="11" fill="#ffffff" opacity="0.55"/>
    <rect x="112" y="184" width="110" height="22" rx="11" fill="#ffffff" opacity="0.35"/>
  </g>
  <circle cx="408" cy="104" r="44" fill="#d97706"/>
</svg>"""

# Maskable icon: keep content inside the central ~62% safe area for Android adaptive masks.
# Remove the orange notification dot so it is not clipped by masks, and use a dark background
# to distinguish it from the regular icon.
PWA_ICON_MASKABLE_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <rect width="512" height="512" fill="#1a1a1a"/>
  <g transform="translate(128,128)">
    <rect x="0" y="80" width="240" height="192" rx="32" fill="#ffffff" opacity="0.20"/>
    <rect x="16" y="48" width="240" height="192" rx="32" fill="#ffffff" opacity="0.38"/>
    <rect x="32" y="16" width="240" height="192" rx="32" fill="#ffffff"/>
    <rect x="64" y="64" width="140" height="20" rx="10" fill="#1a1a1a" opacity="0.85"/>
    <rect x="64" y="104" width="176" height="20" rx="10" fill="#1a1a1a" opacity="0.55"/>
    <rect x="64" y="144" width="96" height="20" rx="10" fill="#1a1a1a" opacity="0.35"/>
  </g>
</svg>"""

# Minimal service worker: only satisfies Chrome install heuristics; no caching because session lists must stay live
PWA_SW_JS = """// Do not cache anything; fetch does not call respondWith, so the browser uses normal network behavior
self.addEventListener('install', () => { self.skipWaiting(); });
self.addEventListener('activate', (e) => { e.waitUntil(self.clients.claim()); });
self.addEventListener('fetch', () => {});
"""


def _vendor_content_type(path: Path) -> str:
    if path.suffix == ".map":
        return "application/json; charset=utf-8"
    if path.suffix == ".js":
        return "application/javascript; charset=utf-8"
    if path.suffix == ".woff2":
        return "font/woff2"
    return "text/plain; charset=utf-8"


def _port_arg(value: str) -> int:
    try:
        port = int(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError("port must be an integer") from e
    if not (1 <= port <= 65535):
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Run the local Session Logbook dashboard."
    )
    parser.add_argument(
        "--port",
        type=_port_arg,
        default=PORT,
        help=f"local port to listen on (default: {PORT})",
    )
    return parser.parse_args(argv)


# ---------- HTTP Handler ----------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # quiet logs; enable only when debugging

    def _safe_write(self, body):
        # When the client aborts an old request (debounce / AbortController / closed tab),
        # wfile.write raises BrokenPipe / ConnectionReset. This is harmless; swallow it to
        # avoid noisy logs.
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            return
        self._safe_write(body)

    def _send_bytes(self, code, body, ctype, extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            return
        self._safe_write(body)

    def _read_json(self):
        content_type = self.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        if content_type != "application/json":
            raise ValueError("Content-Type must be application/json")
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        if length > MAX_JSON_BODY:
            raise ValueError("request body too large")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _request_is_trusted(self):
        return _is_trusted_http_request(
            self.headers.get("Host", ""),
            self.headers.get("Origin", ""),
            self.headers.get("Sec-Fetch-Site", ""),
        )

    def _answer(self, handler):
        """Run a request handler; an unexpected error answers 500 instead of a dropped connection.

        Left alone, an exception escapes to socketserver, which prints it and closes the
        socket without a byte: the browser sees ERR_EMPTY_RESPONSE, and the page cannot tell
        a failure from an empty answer. The traceback still goes to stderr.
        """
        try:
            return handler()
        except (BrokenPipeError, ConnectionResetError):
            return None
        except Exception as exc:
            import traceback
            traceback.print_exc()
            return self._send_json(500, {"error": f"{type(exc).__name__}: {exc}"})

    def do_GET(self):
        return self._answer(self._do_get)

    def do_POST(self):
        return self._answer(self._do_post)

    def _do_get(self):
        if not self._request_is_trusted():
            return self._send_json(403, {"error": "cross-site request rejected"})
        # Ensure _state has been loaded from disk. Idempotent: only the first call reads.
        # Protects startup paths such as `import server; ThreadingHTTPServer(..., server.Handler)`
        # that bypass main().
        load_state()
        url = urllib.parse.urlparse(self.path)
        path = url.path
        qs = urllib.parse.parse_qs(url.query)

        if path == "/":
            if not INDEX_HTML.exists():
                return self._send_bytes(404, "index.html not found", "text/plain; charset=utf-8")
            return self._send_bytes(200, INDEX_HTML.read_bytes(), "text/html; charset=utf-8")

        # PWA resources: manifest / icon / service worker
        if path == "/manifest.webmanifest":
            return self._send_bytes(200, PWA_MANIFEST, "application/manifest+json; charset=utf-8")
        if path == "/icon.svg":
            return self._send_bytes(200, PWA_ICON_SVG, "image/svg+xml")
        if path == "/icon-maskable.svg":
            return self._send_bytes(200, PWA_ICON_MASKABLE_SVG, "image/svg+xml")
        if path == "/sw.js":
            # The service worker must control /; root registration needs no Service-Worker-Allowed header
            return self._send_bytes(
                200, PWA_SW_JS, "application/javascript; charset=utf-8",
                extra_headers={"Cache-Control": "no-cache"},
            )

        if path.startswith("/vendor/"):
            rel = urllib.parse.unquote(path[len("/vendor/"):])
            vendor_path = (VENDOR_DIR / rel).resolve()
            try:
                vendor_path.relative_to(VENDOR_DIR.resolve())
            except ValueError:
                return self._send_bytes(404, "Not found", "text/plain; charset=utf-8")
            if not vendor_path.is_file():
                return self._send_bytes(404, "Not found", "text/plain; charset=utf-8")
            return self._send_bytes(
                200,
                vendor_path.read_bytes(),
                _vendor_content_type(vendor_path),
                extra_headers={"Cache-Control": "no-cache"},
            )

        branch_route = re.fullmatch(r"/api/sessions/([^/]+)/branches", path)
        if branch_route:
            family = branch_family(urllib.parse.unquote(branch_route[1]))
            if family is None:
                return self._send_json(404, {"error": "Session not found"})
            return self._send_json(200, family)

        if path == "/api/session-choices":
            from sources.session_identity import session_choices
            source = (qs.get("source") or [None])[0]
            return self._send_json(200, session_choices(enriched_sessions(), source=source))

        if path == "/api/session-feed":
            try:
                result = _session_feed.page(qs)
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})
            return self._send_json(200, result)

        if path == "/api/sessions":
            return self._send_json(200, enriched_sessions())

        if path == "/api/search":
            q = (qs.get("q") or [""])[0].strip()
            if not q:
                return self._send_json(200, [])
            limit = (qs.get("limit") or [""])[0].strip()
            if not limit:
                return self._send_json(200, search_sessions(q))
            try:
                limit = max(1, int(limit))
                page = search_sessions_page(q, limit, (qs.get("cursor") or [None])[0])
                if qs.get("include_cards") == ["1"]:
                    page["cards"] = _search_result_cards(page["hits"])
                return self._send_json(200, page)
            except ValueError:
                return self._send_json(400, {"error": "invalid limit or cursor"})

        if path == "/api/stats":
            # Count conversations, not records. Before this the bar counted every file a
            # rewind chain left behind while the list showed one card, so the two disagreed.
            counts = {"starred": 0, "recent": 0, "dusty": 0, "archived": 0}
            total = 0
            for item in enriched_sessions():
                if (item.get("conversation_current_id") or item["id"]) != item["id"]:
                    continue
                total += 1
                counts[item["scope"]] = counts.get(item["scope"], 0) + 1
            counts["total"] = total
            return self._send_json(200, counts)

        # The parts of a Claude conversation saved as several records, oldest first, with how
        # each follows the one before it. The reader stitches its window from this. See
        # sources/claude_window.py.
        wm = re.match(r"^/api/sessions/([^/]+)/window$", path)
        if wm:
            sid = urllib.parse.unquote(wm.group(1))
            try:
                window, facts, index = conversation_window(sid)
                if window is None:
                    return self._send_json(404, {"error": "not a conversation saved as several records"})
                manifest = window.manifest((facts or {}).get("conversation_id"))
                manifest["addressed_part"] = index + 1
                return self._send_json(200, manifest)
            except Exception as e:
                return self._send_json(500, {"error": str(e)})

        cm = re.match(r"^/api/sessions/([^/]+)/conversation$", path)
        if cm:
            sid = urllib.parse.unquote(cm.group(1))
            jsonl = _find_jsonl(sid)
            if not jsonl:
                return self._send_json(404, {"error": "Session not found"})
            try:
                if devin_source.is_devin_path(jsonl):
                    # Hash the selected chain, not the shared database's mtime: a different
                    # session must not redraw this reader, and in-place edits must be detected.
                    conv = devin_source.extract_conversation(jsonl)
                    fingerprint = conv['fingerprint']
                else:
                    fingerprint = file_fingerprint(jsonl)
                include_rewound = (qs.get('include_rewound') or [''])[0] == '1'
                desktop_meta = {}
                if Path(PROJECTS_DIR).resolve() in Path(jsonl).resolve().parents:
                    desktop_meta = claude_desktop.metadata_for_session(sid, _reader_items())
                    fingerprint += ':' + hashlib.sha256(json.dumps(
                        desktop_meta, sort_keys=True).encode()).hexdigest()
                    fingerprint += ':all' if include_rewound else ':current'
                # The reader shows the conversation's own note and title, so a change to
                # either has to move the fingerprint or the standalone live reader stops
                # redrawing. The record id in the response never changes.
                resolved_from = conversation_index().get(sid)
                record_id = resolved_from or sid
                conversation = dict(conversation_for_record(record_id) or {})
                if conversation.get('branch_parent_id') and pi_source.is_pi_path(jsonl):
                    # A Pi fork compares entry identities with its parent. Replacing
                    # that parent must invalidate both the live reader and the preview.
                    parent_info = _cache.get(str(jsonl)) or {}
                    parent = parent_info.get('pi_parent_path')
                    if isinstance(parent, str):
                        path = Path(jsonl).parent / parent
                        if pi_source.is_pi_path(path):
                            try:
                                st = path.stat()
                                fingerprint += f':parent:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}'
                            except OSError:
                                fingerprint += ':missing-parent'
                if resolved_from:
                    conversation['resolved_from_conversation_id'] = sid
                conversation_state = {}
                current_id = conversation.get('conversation_current_id') or record_id
                members = ([r['id'] for r in conversation.get('conversation_records') or []]
                           or [record_id])
                if current_id == record_id:
                    conversation_state = session_identity.merge_conversation_state(
                        members, record_id, _state)
                # A note is a note about the conversation, and a write lands on the current
                # record whichever member is addressed. So an earlier record on screen shows
                # the same note the card shows and the same note an edit here would change -
                # otherwise a deep link to a superseded record looks like the note was lost.
                note_state = conversation_state or session_identity.merge_conversation_state(
                    members, current_id, _state)
                fingerprint += ':' + hashlib.sha256(json.dumps(
                    [conversation, note_state.get('older_notes'), note_state.get('note'),
                     conversation_state.get('title_override')],
                    sort_keys=True, default=str).encode()).hexdigest()
                is_summary = (qs.get('branch_summary') or [''])[0] == '1'
                summary_key = (str(jsonl), fingerprint)
                if is_summary:
                    with _BRANCH_SUMMARY_LOCK:
                        cached = _BRANCH_SUMMARIES.get(summary_key)
                        if cached is not None:
                            _BRANCH_SUMMARIES.move_to_end(summary_key)
                    if cached is not None:
                        return self._send_json(200, cached)
                seen = (qs.get('fingerprint') or [''])[0]
                if seen and seen == fingerprint:
                    return self._send_json(200, {'id': sid, 'unchanged': True, 'fingerprint': fingerprint})
                if devin_source.is_devin_path(jsonl):
                    pass  # Already parsed from one coherent SQLite snapshot above.
                elif codex_source.is_codex_path(jsonl):
                    conv = _read_while_written(
                        lambda: codex_source.extract_conversation(jsonl))
                elif ag_source.is_antigravity_path(jsonl):
                    conv = ag_source.extract_conversation(jsonl)
                elif kimi_source.is_kimi_path(jsonl):
                    conv = kimi_source.extract_conversation(jsonl)
                elif pi_source.is_pi_path(jsonl):
                    conv = pi_source.extract_conversation(jsonl, parent_id=conversation.get('branch_parent_id'))
                else:
                    window, _, _ = conversation_window(record_id)
                    # Tag the file actually served: an id can name a record and a conversation.
                    part_index = next((k for k, part in enumerate(window.parts)
                                       if part['path'] == str(Path(jsonl).resolve())), None) if window else None
                    if part_index is None:
                        window = None
                    conv = _cached_conversation(jsonl, include_rewound, window is not None)
                    conv.update(desktop_meta)
                    if window is not None:
                        # Rows an earlier file already holds, and rows this file did not carry on:
                        # the reader hides or folds them by these tags and never re-derives them.
                        for turn in conv['turns']:
                            line = turn.pop('line', None)
                            role = window.role(part_index, line)
                            if role != 'own':
                                turn['window_role'] = role
                            if role == 'inherited':
                                turn['window_origin'] = window.origin(part_index, line)
                        conv['window'] = {'part': part_index + 1, 'parts': len(window.parts)}
                st = _state.get(sid, {})
                conv['title_override'] = st.get('title_override', '')
                conv['display_title'] = conv['title_override'] or conv.get('custom_title', '')
                conv['human_confirmed'] = bool(st.get('human_confirmed'))
                conv.update(conversation)
                if conversation_state:
                    conv['title_override'] = conversation_state['title_override']
                    conv['title_override_source_id'] = conversation_state['title_override_source_id']
                    conv['display_title'] = conv['title_override'] or conv.get('custom_title', '')
                    conv['human_confirmed'] = conversation_state['human_confirmed']
                conv['note'] = note_state['note']
                conv['older_notes'] = note_state['older_notes']
                conv['fingerprint'] = fingerprint
                if conv.get('source') == 'claude' and not is_summary:
                    aside = side_chat.describe(jsonl, 'claude')
                    if aside:
                        conv['branch'] = side_chat.public(aside)
                if is_summary:
                    summary = branch_summary(conv)
                    with _BRANCH_SUMMARY_LOCK:
                        _BRANCH_SUMMARIES[summary_key] = summary
                        if len(_BRANCH_SUMMARIES) > 256:
                            _BRANCH_SUMMARIES.popitem(last=False)
                    return self._send_json(200, summary)
                if qs.get('message'):
                    conv['requested_user_index'] = _resolve_message_anchor(conv['turns'], qs['message'][0])
                return self._send_json(200, conv)
            except Exception as e:
                return self._send_json(500, {"error": str(e)})

        tm = re.match(r"^/api/sessions/([^/]+)/transcript$", path)
        if tm:
            sid = urllib.parse.unquote(tm.group(1))
            jsonl = _find_jsonl(sid)
            if not jsonl:
                return self._send_bytes(404, "Session not found", "text/plain; charset=utf-8")
            try:
                with_parent = wants_parent(jsonl, qs)
                window, conversation_id = export_window(sid, qs, with_parent)
                text = (window_markdown(window, conversation_id, with_parent=with_parent)
                        if window is not None else markdown_transcript(jsonl, with_parent))
                brief_param = (qs.get('brief') or ['0'])[0].lower()
                headers = {}
                if brief_param in ('1', 'true', 'yes'):
                    brief, status, when = get_or_generate_brief(sid, jsonl, text)
                    text = (
                        "=== HANDOFF BRIEFING (generated by claude -p) ===\n"
                        f"{brief}\n"
                        "=== /BRIEFING ===\n\n"
                        "=== RAW TRANSCRIPT (compact) ===\n"
                        f"{text}"
                    )
                    headers['X-Brief-Status'] = status
                    headers['X-Brief-Generated-At'] = when
                text, masked = redact.mask(text)
                headers['X-Redacted'] = str(masked)
                return self._send_bytes(
                    200, text, "text/plain; charset=utf-8",
                    extra_headers=headers,
                )
            except ExportRefused as e:
                return self._send_bytes(400, str(e), "text/plain; charset=utf-8")
            except Exception as e:
                return self._send_bytes(500, f"Error: {e}", "text/plain; charset=utf-8")

        # Downloadable compact version: a navigable transcript with original line anchors,
        # meant for agents to read and expand back into the source as needed. It serves a
        # different consumer from /transcript, which is human-readable export markdown; see
        # docs/philosophy.md on context reduction for whom. Both sources share
        # sources/anchored_transcript with the offline pipeline.
        am = re.match(r"^/api/sessions/([^/]+)/anchored$", path)
        if am:
            sid = urllib.parse.unquote(am.group(1))
            jsonl = _find_jsonl(sid)
            if not jsonl:
                return self._send_bytes(404, "Session not found", "text/plain; charset=utf-8")
            try:
                with_parent = wants_parent(jsonl, qs)
                window, conversation_id = export_window(sid, qs, with_parent)
                text = (window_anchored_download(window, conversation_id, with_parent=with_parent)
                        if window is not None else anchored_download(jsonl, with_parent)[1])
                text, masked = redact.mask(text)
                fname = f"{sid}.anchored.txt"
                return self._send_bytes(
                    200, text, "text/plain; charset=utf-8",
                    extra_headers={
                        "Content-Disposition": f'attachment; filename="{fname}"',
                        "Cache-Control": "no-cache",
                        "X-Redacted": str(masked),
                    },
                )
            except ExportRefused as e:
                return self._send_bytes(400, str(e), "text/plain; charset=utf-8")
            except Exception as e:
                return self._send_bytes(500, f"Error: {e}", "text/plain; charset=utf-8")

        # Handoff: the session sized for a reader that cannot use the Agent CLI. `for=web`
        # is pasted into a chat (Markdown when it fits, else compacted with anchors removed);
        # `for=local` is a file for a tool on this machine (anchored, compacted only when it
        # would not fit). See sources/handoff.py.
        hm = re.match(r"^/api/sessions/([^/]+)/handoff$", path)
        if hm:
            sid = urllib.parse.unquote(hm.group(1))
            reader = (qs.get('for') or ['web'])[0]
            if reader not in ('web', 'local'):
                return self._send_bytes(400, "for must be web or local", "text/plain; charset=utf-8")
            jsonl = _find_jsonl(sid)
            if not jsonl:
                return self._send_bytes(404, "Session not found", "text/plain; charset=utf-8")
            try:
                text, info, masked, window = session_handoff(sid, jsonl, qs, reader)
                headers = {"Cache-Control": "no-cache", **handoff_headers(text, info, masked, window)}
                if reader == 'local':
                    headers["Content-Disposition"] = f'attachment; filename="{sid}.handoff.txt"'
                return self._send_bytes(200, text, "text/plain; charset=utf-8", extra_headers=headers)
            except ExportRefused as e:
                return self._send_bytes(400, str(e), "text/plain; charset=utf-8")
            except Exception as e:
                return self._send_bytes(500, f"Error: {e}", "text/plain; charset=utf-8")

        if path == "/api/recent-files":
            root = (qs.get("root") or [""])[0]
            if not root:
                return self._send_json(400, {"error": "missing root"})
            root_path = _resolve_known_project_root(root)
            if root_path is None:
                return self._send_json(403, {"error": "unknown project root"})
            try:
                limit = int((qs.get("limit") or ["50"])[0])
            except ValueError:
                limit = 50
            limit = max(1, min(limit, 500))
            inc_raw = (qs.get("include_ignored") or ["0"])[0].lower()
            include_ignored = inc_raw in ("1", "true", "yes")
            try:
                return self._send_json(
                    200, list_recent_files(str(root_path), limit, include_ignored=include_ignored)
                )
            except Exception as e:
                return self._send_json(500, {"error": str(e)})

        if path == "/api/find-files":
            root = (qs.get("root") or [""])[0]
            if not root:
                return self._send_json(400, {"error": "missing root"})
            root_path = _resolve_known_project_root(root)
            if root_path is None:
                return self._send_json(403, {"error": "unknown project root"})
            query = (qs.get("q") or [""])[0]
            try:
                limit = int((qs.get("limit") or ["300"])[0])
            except ValueError:
                limit = 300
            limit = max(1, min(limit, 1000))
            inc_raw = (qs.get("include_ignored") or ["0"])[0].lower()
            include_ignored = inc_raw in ("1", "true", "yes")
            try:
                return self._send_json(
                    200, find_files_by_name(
                        str(root_path), query, limit, include_ignored=include_ignored
                    )
                )
            except Exception as e:
                return self._send_json(500, {"error": str(e)})

        return self._send_bytes(404, "Not found", "text/plain; charset=utf-8")

    def _do_post(self):
        if not self._request_is_trusted():
            return self._send_json(403, {"error": "cross-site request rejected"})
        # Ensure _state has been loaded from disk; same rationale as do_GET.
        load_state()
        # POST is a write path. If load failed, return 503 immediately; never let the handler
        # write dirty _state and then save it to disk. GET may degrade to an empty list, but
        # allowing POST would risk overwriting disk state.
        if not _state_loaded:
            return self._send_json(503, {
                "error": "state not loaded",
                "detail": "Server failed to load state file. Restart required or check stderr.",
            })
        url = urllib.parse.urlparse(self.path)
        path = url.path

        m = re.match(r"^/api/sessions/([^/]+)/(archive|note|star|title|human)$", path)
        if m:
            addressed, action = urllib.parse.unquote(m.group(1)), m.group(2)
            try:
                body = self._read_json()
            except Exception:
                return self._send_json(400, {"error": "Invalid JSON"})

            # A conversation id or any of its member record ids writes to the current
            # record, so the next rewind does not strand what was just set. state.json stays
            # keyed by record: nothing here re-keys or rewrites an existing entry.
            try:
                sid, members = conversation_state_targets(addressed)
            except Exception as e:
                print(f"[warn] conversation targets unavailable for {action}: {e}",
                      file=sys.stderr)
                sid, members = addressed, [addressed]
            entry = dict(_state.get(sid, {}))
            if action == "archive":
                archived = bool(body.get("archived", True))
                entry["archived"] = archived
                if archived:
                    entry["archived_at"] = datetime.now(timezone.utc).isoformat()
                else:
                    entry.pop("archived_at", None)
                if "note" in body:
                    entry["note"] = body.get("note", "")
            elif action == "note":
                entry["note"] = body.get("note", "")
            elif action == "star":
                starred = bool(body.get("starred", True))
                entry["starred"] = starred
                if starred:
                    entry["starred_at"] = datetime.now(timezone.utc).isoformat()
                else:
                    entry.pop("starred_at", None)
                    # The conversation reads as starred when any member is, so un-starring
                    # has to clear every member; otherwise the star comes straight back.
                    for member in members:
                        if member == sid:
                            continue
                        other = _state.get(member)
                        if other and other.get("starred"):
                            other = dict(other)
                            other["starred"] = False
                            other.pop("starred_at", None)
                            _state[member] = other
            elif action == "title":
                title = str(body.get("title_override") or "").strip()
                if title:
                    entry["title_override"] = title
                else:
                    entry.pop("title_override", None)
            elif action == "human":
                confirmed = bool(body.get("human_confirmed", True))
                if confirmed:
                    entry["human_confirmed"] = True
                else:
                    entry.pop("human_confirmed", None)

            _state[sid] = entry
            save_state()
            return self._send_json(200, {"id": sid, **entry,
                                         "addressed_id": addressed,
                                         "conversation_members": members})

        # The handoff for a tool on this Mac, saved here instead of through the browser's own
        # download. The body picks the variant; the folder and the name are the server's.
        m = re.match(r"^/api/sessions/([^/]+)/export$", path)
        if m:
            sid = urllib.parse.unquote(m.group(1))
            try:
                body = self._read_json()
                if not isinstance(body, dict):
                    raise ValueError("expected an object")
            except Exception:
                return self._send_json(400, {"error": "Invalid JSON"})
            jsonl = _find_jsonl(sid)
            if not jsonl:
                return self._send_json(404, {"error": "Session not found"})
            qs = {"scope": [str(body.get("scope") or "")],
                  "with_parent": ["1" if body.get("with_parent") is True else "0"]}
            try:
                text, info, masked, window = session_handoff(sid, jsonl, qs, "local")
                title, _ = redact.mask(str(body.get("title") or ""))
                saved = save_export(text, export_file_name(
                    title, sid,
                    *(["whole-conversation"] if window is not None else []),
                    *(["with-parent"] if qs["with_parent"] == ["1"] else [])))
            except ExportRefused as e:
                return self._send_json(400, {"error": str(e)})
            except OSError as e:
                return self._send_json(500, {"error": f"Could not save the file: {e}"})
            return self._send_json(200, {"path": str(saved),
                                         "headers": handoff_headers(text, info, masked, window)})

        if path == "/api/open-file":
            try:
                body = self._read_json()
            except Exception:
                return self._send_json(400, {"error": "Invalid JSON"})
            file_path = (body.get("path") or "").strip()
            root = (body.get("root") or "").strip()
            reveal = bool(body.get("reveal"))
            if not file_path or not root:
                return self._send_json(400, {"error": "missing path or root"})
            root_path = _resolve_known_project_root(root)
            if root_path is None:
                return self._send_json(403, {"error": "unknown project root"})
            ok, err = open_file_in_system(file_path, str(root_path), reveal=reveal)
            if not ok:
                return self._send_json(400, {"error": err})
            return self._send_json(200, {"ok": True})

        return self._send_bytes(404, "Not found", "text/plain; charset=utf-8")


# ---------- Main ----------
def _warm_dashboard():
    started = time.time()
    try:
        _session_feed.page({"limit": ["1"]})
        print(f"[info] dashboard warmed in {time.time() - started:.1f}s", flush=True)
    except Exception as e:  # a warm-up must never take the server down
        print(f"[warn] dashboard warm-up failed: {type(e).__name__}: {e}", file=sys.stderr)


def main(argv=None):
    global PORT
    args = parse_args(argv)
    PORT = args.port
    print(f"[info] state file: {STATE_FILE}")
    rg_executable = _find_ripgrep()
    if rg_executable:
        print(f"[info] full-text search: ripgrep at {rg_executable}")
    else:
        _warn_search_fallback("ripgrep executable not found")
    load_state()
    print(f"[info] scanning {PROJECTS_DIR} ...")
    t0 = datetime.now()
    cache_loaded = load_scan_cache()
    items = scan_sessions(force=not cache_loaded)
    save_scan_cache()
    elapsed = (datetime.now() - t0).total_seconds()
    mode = "hot cache + incremental scan" if cache_loaded else "full scan"
    print(f"[info] {len(items)} sessions loaded in {elapsed:.1f}s ({mode})")
    store = _search_text_dir()
    if store is not None:
        # Build missing search-text sidecars in the background, newest first; until one
        # exists, search reads that session's raw file as before.
        search_text.BACKGROUND = True
        search_text.kick(_search_text_items(
            [Path(m["jsonl_path"]) for _, m in _search_order()]), store)
        print(f"[info] search text: {store}")
    # The first list request after a start would otherwise parse every Desktop descriptor and
    # compute conversation identity for the whole library while the page waits (seconds on a
    # large library). Do it now, in the background, so the first page load finds it done.
    threading.Thread(target=_warm_dashboard, daemon=True).start()
    print(f"[info] listening on http://{HOST}:{PORT}")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[info] bye.")


if __name__ == "__main__":
    main()
