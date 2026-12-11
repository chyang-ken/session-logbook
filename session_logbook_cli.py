#!/usr/bin/env python3
"""Read-only command-line access to local Claude Code, Codex, Kimi Code, Antigravity, Devin Local, and Pi sessions.

This is the stable Agent-facing surface for Session Logbook. It reuses the
dashboard's source adapters and anchored renderer, but does not require the web
server to be running.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import re
import sys
import subprocess
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

import server
from sources.activity import activity_time
from sources import anchored_transcript, session_identity, codex_history, claude_history
from sources import handoff, markdown_plain
from sources import antigravity as ag_source
from sources import claude_events
from sources.claude_text import (assistant_search_words, human_turn_words, matches_project_id,
                                 project_message_ids, project_wake_words)
from sources import codex as codex_source
from sources import devin as devin_source
from sources import kimi as kimi_source
from sources import pi as pi_source


SUPPORTED_SOURCES = ("claude", "codex", "kimi", "antigravity", "devin", "pi")
# A rendered line's own anchor is always at its start, on its own or behind the user-turn
# banner. Matching `[L#]` anywhere instead would let message text decide where a cursor
# lands: User and Assistant messages are preserved in full, so one that quotes an anchor
# (pasting an anchored transcript into a conversation does exactly that, and real local
# history contains it) would silently drop the rest of that message from a follow.
ANCHOR_RE = re.compile(r"^(?:━+ )?(?:\[U\d+\] )?\[L(\d+)\]")


class SessionLookupError(Exception):
    """Base error for a target that cannot be resolved safely."""


class SessionNotFound(SessionLookupError):
    pass


class SessionAmbiguous(SessionLookupError):
    def __init__(self, target: str, candidates: list[dict]):
        super().__init__(f"multiple sessions match {target!r}")
        self.target = target
        self.candidates = candidates


def _under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def detect_source(path: Path) -> Optional[str]:
    """Identify a supported transcript by root first, then by its first records."""
    if devin_source.is_devin_path(path):
        return "devin"
    if codex_source.is_codex_path(path):
        return "codex"
    if kimi_source.is_kimi_path(path):
        return "kimi"
    if pi_source.is_pi_path(path):
        return "pi"
    if ag_source.is_antigravity_path(path):
        return "antigravity"
    if _under(path, server.PROJECTS_DIR):
        return "claude"

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for _ in range(12):
                raw = handle.readline()
                if not raw:
                    break
                try:
                    row = json.loads(raw)
                except Exception:
                    continue
                kind = row.get("type")
                if kind == "session" and row.get("id") and "cwd" in row:
                    return "pi"
                if kind == "session_meta":
                    return "codex"
                if kind == "metadata" and row.get("protocol_version"):
                    return "kimi"
                # Antigravity rows are the only ones carrying a step slot beside an
                # upper-case row type; this recognizes a transcript copied out of the
                # brain root, where the path predicate alone cannot.
                step = row.get("step_index")
                if (isinstance(step, int) and not isinstance(step, bool)
                        and row.get("source") in {"USER_EXPLICIT", "MODEL", "SYSTEM"}
                        and isinstance(kind, str) and kind.isupper()):
                    return "antigravity"
                if kind in {"user", "assistant", "system", "custom-title"}:
                    return "claude"
    except OSError:
        return None
    return None


def _claude_slug(path: Path) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for index, raw in enumerate(handle):
                if index >= 200:
                    break
                if '"slug"' not in raw:
                    continue
                try:
                    slug = json.loads(raw).get("slug")
                except Exception:
                    continue
                if isinstance(slug, str) and slug.strip():
                    return slug.strip()
    except OSError:
        return None
    return None


_relationship = session_identity.relationship

def session_metadata(path: Path, cached: Optional[dict] = None) -> dict:
    """Card metadata plus the CLI's identity fields for one transcript.

    ``cached`` is a current scan-cache entry for this path (see ``_current_scan_entry``):
    the dashboard's own extraction of the file as it is now. It stands in for
    re-extracting a Claude or Pi file; every other field below is still computed here.
    """
    source = detect_source(path)
    if source not in SUPPORTED_SOURCES:
        raise SessionLookupError(f"unsupported or unrecognized session transcript: {path}")

    if cached is not None and source in _CACHED_METADATA_SOURCES:
        meta = cached
    elif source == "devin":
        try:
            meta = devin_source.extract_metadata(path)
        except (ValueError, OSError, sqlite3.Error) as exc:
            raise SessionLookupError(str(exc)) from exc
    elif source == "codex":
        meta = codex_source.extract_metadata(path)
    elif source == "kimi":
        meta = kimi_source.extract_metadata(path)
    elif source == "pi":
        meta = pi_source.extract_metadata(path)
    elif source == "antigravity":
        meta = ag_source.extract_metadata(path)
    else:
        meta = server.extract_metadata(path)
    if not meta:
        raise SessionLookupError(f"could not parse session transcript: {path}")

    item = dict(meta)
    item["source"] = source
    item["jsonl_path"] = str(path.resolve())
    is_subagent, parent_id = _relationship(path, source)
    item["is_subagent"] = is_subagent
    item["parent_session_id"] = parent_id
    item.update(session_identity.selection_metadata(item))
    if source == "claude":
        item["id"] = claude_history.session_id(path) or item["id"]
        item["slug"] = _claude_slug(path)
    return item


def iter_session_paths(
    source: Optional[str] = None,
    include_subagents: bool = False,
) -> Iterable[Path]:
    """Yield supported transcript paths without writing dashboard state or caches."""
    if source in (None, "claude") and server.PROJECTS_DIR.exists():
        for project_dir in server.PROJECTS_DIR.iterdir():
            if not project_dir.is_dir():
                continue
            yield from project_dir.glob("*.jsonl")
            if include_subagents:
                yield from project_dir.glob("*/subagents/*.jsonl")

    if source in (None, "pi"):
        yield from pi_source.scan_sessions()

    if source in (None, "antigravity"):
        yield from ag_source.scan_sessions()

    if source in (None, "devin"):
        try:
            yield from devin_source.scan_sessions()
        except (OSError, ValueError, sqlite3.Error) as exc:
            if source == "devin":
                raise SessionLookupError("Devin database unavailable") from exc
            print("[warn] Devin database unavailable; searching other sources", file=sys.stderr)

    if source in (None, "codex"):
        for root in (codex_source.CODEX_ROOT, codex_source.CODEX_ARCHIVED_ROOT):
            if not root.exists():
                continue
            for path in root.rglob("rollout-*.jsonl"):
                meta = codex_source._read_session_meta(path)
                if not meta:
                    continue
                if not include_subagents and codex_source._is_subagent(meta, path):
                    continue
                yield path

    if source in (None, "kimi") and kimi_source.KIMI_SESSIONS_ROOT.exists():
        for wire in kimi_source.scan_sessions():
            yield wire
            if include_subagents:
                agents_dir = wire.parent.parent
                for sub in sorted(agents_dir.glob("*/wire.jsonl")):
                    if kimi_source.is_subagent_path(sub):
                        yield sub


def _message_from_row(row: dict, source: str) -> tuple[Optional[str], str]:
    if source == "kimi":
        return kimi_source.message_role_from_line(row)

    if source == "claude":
        row = server.normalize_record(row)
        relay = claude_events.project_relay_words(row)
        if relay:
            return "peer", relay
        if row.get("isMeta"):
            return None, ""
        kind = row.get("type")
        if kind == "user":
            # The record-level rule, not a reading of the content alone: a compaction
            # summary or a harness note is not something the person said.
            return "user", human_turn_words(row)
        if kind == "assistant":
            return "assistant", assistant_search_words((row.get("message") or {}).get("content"))
        return None, ""

    if row.get("type") != "response_item":
        return None, ""
    payload = row.get("payload") or {}
    if payload.get("type") != "message":
        return None, ""
    role = payload.get("role")
    if role not in {"user", "assistant"}:
        return None, ""
    return role, codex_source._extract_text_from_message_content(payload.get("content"))


def iter_messages(path, source, admits=None):
    """Yield (line, role, text) for every message a search can match in one file.

    ``admits``, when given, is a ``line_prefilter``. A Claude or Kimi line it rejects is
    not parsed: its message text, and any queue text it carries, cannot contain a term
    either, so it could neither add a term nor a snippet. Line numbers are unchanged.
    """
    if source == "pi":
        yield from pi_source.iter_messages(path)
        return
    if source == "antigravity":
        # Live history only: a rewound branch must not answer a search.
        yield from ag_source.iter_messages(path)
        return
    if source == "devin":
        _, chain = devin_source.read_session(path)
        for node in chain:
            yield node["row_id"], *devin_source.message_text(node)
        return
    # Text a person typed into Claude's queue is searchable, under its own role, but only
    # when nothing in the file shows it being handed over - otherwise the delivered record
    # is the one hit and the queue entry would double it. Whether a delivery exists is a
    # fact about the whole file, so these few entries come out after the ordinary stream.
    queued, delivered = {}, {}
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        for line_number, raw in enumerate(handle, 1):
            if admits is not None and not admits(raw):
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(row, dict):
                # A line that parses to a bare number or list is not a record; skip it
                # instead of letting one damaged line end the whole search.
                continue
            if source == "claude":
                normalized = server.normalize_record(row)
                handed_over = claude_events.delivered_text(normalized)
                if handed_over is not None:
                    delivered[handed_over] = delivered.get(handed_over, 0) + 1
                entry = claude_events.enqueued_text(normalized)
                if entry is not None:
                    if claude_events.is_queued_human_text(entry):
                        queued.setdefault(entry, []).append(line_number)
                    continue
            yield line_number, *_message_from_row(row, source)
    unconfirmed = set(claude_events.confirmed_queue_entries(queued, delivered))
    for text, line_numbers in queued.items():
        for line_number in line_numbers:
            if line_number not in unconfirmed:
                yield line_number, claude_events.QUEUED_INPUT_ROLE, project_wake_words(text).strip()


# CJK text is case-stable, so a Chinese or Japanese query skips lowercasing every line.
_case_stable = markdown_plain._case_stable


def line_prefilter(terms):
    """A test for whether a raw JSONL line can hold any term, or None to read every line.

    It is the dashboard matcher's rule (server._search_session): a term's text appears in
    its raw line in one of server._raw_forms, possibly split by Markdown syntax
    (markdown_plain.line_test), compared lowercased. A query holding a character JSON
    escapes reads every line.
    """
    if any(c in term for term in terms for c in '"\\\n\r\t'):
        return None
    return markdown_plain.line_test(terms)


def _read_twice(read, path):
    """Run ``read()``; a file an agent is writing can change under it, so try once more.

    A second failure skips the file for this search and says so on stderr, instead of the
    whole search failing (before) or the file quietly vanishing from the results.
    """
    for attempt in (1, 2):
        try:
            return read()
        except (OSError, ValueError, sqlite3.Error) as exc:
            if attempt == 2:
                print(f"[warn] search skipped {path}: {exc}", file=sys.stderr)
    return None


def _parse_since(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    raw = value.strip()
    try:
        if raw[-1:] in ("d", "h") and raw[:-1].isdigit():
            seconds = 86400 if raw.endswith("d") else 3600
            return datetime.now(tz=timezone.utc).timestamp() - int(raw[:-1]) * seconds
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError as exc:
        raise SessionLookupError("--since must be an ISO date/time or a value such as 7d or 6h") from exc


def _candidate_paths(source: Optional[str], include_subagents: bool) -> list[Path]:
    """Collect paths cheaply; parse and deduplicate only files that survive prefiltering."""
    return codex_history.canonical_paths(list(iter_session_paths(source=source, include_subagents=include_subagents)))


def _project_id_terms(path: Path, terms: list[str]) -> set:
    """The Project thread or message ids in this file's envelopes that a search term names.

    Every Project id starts with cmsg_, so a file is read only for terms of that shape.
    """
    wanted = [term for term in terms if term.startswith("cmsg_")]
    if not wanted:
        return set()
    ids = set()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if any(term in line.lower() for term in wanted):
                    try:
                        ids |= project_message_ids(json.loads(line))
                    except ValueError:
                        continue
    except OSError:
        return set()
    return {value for value in ids if any(matches_project_id(term, [value]) for term in wanted)}


# Sources whose scan-cache entry is stamped by the file's own mtime and size, so a current
# entry is what a fresh read would produce. A Claude project path also draws on the cwd
# history kept in that same cache, which search loads before reading anything, so both
# answers use the same history. Antigravity and Devin entries are stamped by fingerprints
# instead, and a Kimi session's folder is read from a separate state.json, so those three
# are always read fresh.
_SCAN_STAMPED_SOURCES = ("claude", "codex", "pi")
# Of those, the ones whose whole metadata comes from the file alone, so a current entry can
# replace extraction. A Codex title can come from the separate session roster, so Codex is
# still extracted; the cache only filters it.
_CACHED_METADATA_SOURCES = ("claude", "pi")


def _current_scan_entry(path: Path) -> Optional[dict]:
    """The dashboard scan cache's metadata for path, if it describes the file as it is now.

    Searching used to extract metadata for every file that survived the text prefilter
    (thousands on a large library) before --project and --since could reject any of them.
    The scan cache holds the very same extract_metadata output, written by the dashboard,
    and an entry is current while its recorded file stamp is unchanged - the rule the
    dashboard's own incremental scan applies. Anything else returns None and the caller
    reads the file as before. The CLI only reads the cache; it never writes it.
    """
    cached = server._cache.get(str(path))
    # The entry names its source (a Claude entry carries none). session_metadata still
    # checks the real source before reusing an entry, so this only has to be cheap.
    if not cached or (cached.get("source") or "claude") not in _SCAN_STAMPED_SOURCES:
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    if cached.get("mtime") != stat.st_mtime or cached.get("size") != stat.st_size:
        return None
    signature = server._CLAUDE_STAMPS.get(str(path))
    if signature is not None and signature != server._claude_stamp(stat):
        return None
    return cached


def _fails_filters(meta: dict, project: Optional[str], since_ts: Optional[float]) -> bool:
    """--project / --since, decided once for both fresh and cached metadata."""
    if project and project.lower() not in (meta.get("project_path") or "").lower():
        return True
    return since_ts is not None and activity_time(meta) < since_ts


def search_sessions(
    query: str,
    *,
    role: str = "any",
    source: Optional[str] = None,
    project: Optional[str] = None,
    since: Optional[str] = None,
    include_subagents: bool = False,
    limit: int = 10,
) -> list[dict]:
    """Search user/assistant text and labelled Project peers with AND semantics."""
    terms = [term.lower() for term in query.split() if term]
    if not terms:
        raise SessionLookupError("search query must not be empty")
    since_ts = _parse_since(since)
    admits = line_prefilter(terms)
    paths = _candidate_paths(source, include_subagents)
    # Read-only: the CLI loads the dashboard's cache but never writes it. It used to be
    # loaded at the first hit's conversation lookup, so a Claude file read before the first
    # match had its project path picked without the cwd history and one read after it with
    # that history; on one large library the two answers differed for 22% of files. Loading
    # it first gives every file the dashboard's answer.
    if not server._cache:
        server.load_scan_cache()
    scan_entries = {}
    kept = []
    for path in paths:
        entry = _current_scan_entry(path)
        if entry is not None:
            if _fails_filters(entry, project, since_ts):
                continue  # the same verdict session_metadata would reach, without the read
            scan_entries[str(path)] = entry
        kept.append(path)
    paths = kept

    prefiltered = server._rg_prefilter(terms, paths)
    # Markdown can split a term only in a few files. A Claude or Kimi file ripgrep finds no
    # split term in is read with the as-written line test, which costs what a search cost
    # before Markdown syntax was ignored; every other file keeps the full test.
    scanned = set()
    if admits is not None and prefiltered is not None:
        scanned = {str(path) for path in paths if str(path) in prefiltered
                   and not codex_source.is_codex_path(path)
                   and not devin_source.is_devin_path(path) and not server._is_pi_path(path)
                   and not ag_source.is_antigravity_path(path)}
    # Both checks below are ripgrep passes over many files (seconds on common words). They
    # run on other cores while this loop reads metadata and messages: until the split check
    # answers, a file gets the full line test, which is always correct, only slower.
    background = ThreadPoolExecutor(max_workers=1)
    split_job = server._rg_split_job(terms, sorted(scanned)) if scanned else None
    written_only = None

    # A Codex continuation is read through every page of its history, so the file
    # prefilter cannot rule it out by its own file. Ask the files its history reads
    # instead: a term none of them holds can only come from metadata (checked below), so
    # a continuation whose files and metadata cannot hold every term is never read.
    continuations = [path for path in paths if codex_source.is_codex_path(path)
                     and (codex_source._read_session_meta(path) or {}).get('history_base')]

    def continuation_check():
        """({continuation: files}, {term: files holding it}) or ({}, None) when unknown."""
        _, files_by_path = server._continuation_files(continuations)
        chain_files = sorted({f for files in files_by_path.values() for f in files})
        if not chain_files:
            return files_by_path, None
        hits_by_term = {}
        for term in terms:
            hits = server._rg_prefilter([term], [Path(f) for f in chain_files])
            if hits is None:
                return files_by_path, None
            hits_by_term[term] = hits
        return files_by_path, hits_by_term

    continuation_job = (background.submit(continuation_check)
                        if continuations and prefiltered is not None else None)
    # Codex titles usually live outside transcript files, so ripgrep cannot see them.
    # Resolve only title-matching Codex IDs here; all other paths retain the cheap transcript
    # prefilter and avoid full metadata parsing.
    codex_title_ids = set()
    if role == "any" and source in (None, "codex"):
        codex_title_ids = {
            session_id
            for session_id, title in codex_source.session_index_titles().items()
            if any(term in title.lower() for term in terms)
        }
    title_prefiltered = set()
    if codex_title_ids:
        for path in paths:
            if not codex_source.is_codex_path(path):
                continue
            session_id = (codex_source._read_session_meta(path) or {}).get("id")
            if session_id in codex_title_ids:
                title_prefiltered.add(str(path))

    # User-defined titles live in the Logbook state file rather than transcripts.
    # Resolve only matching title IDs so the common search path keeps its cheap prefilter.
    server.load_state()
    local_title_ids = {
        session_id
        for session_id, entry in server._state.items()
        if any(term in str(entry.get("title_override") or "").lower() for term in terms)
    }
    local_title_paths = set()
    for session_id in local_title_ids:
        path = server._find_jsonl(session_id)
        if path is not None:
            local_title_paths.add(str(path))

    snapshot = []

    def conversations():
        # One view of conversation identity for the whole search. The server's own memo
        # expires after a few seconds and recomputing it costs about a second on a large
        # library, which a long search paid again and again.
        if not snapshot:
            snapshot.append(server._conversation_views()[0])
        return snapshot[0]

    results = []
    for path in paths:
        inherited = codex_source.is_codex_path(path) and bool((codex_source._read_session_meta(path) or {}).get('history_base'))
        if (not inherited and not devin_source.is_devin_path(path)
                and prefiltered is not None
                and str(path) not in prefiltered
                and str(path) not in title_prefiltered
                and str(path) not in local_title_paths):
            continue
        try:
            item = _read_twice(lambda: session_metadata(path, scan_entries.get(str(path))), path)
        except SessionLookupError:
            continue
        if item is None or _fails_filters(item, project, since_ts):
            continue

        # Metadata can identify a target during ordinary discovery, but a role-filtered
        # historical search must be satisfied by that role's real messages only.
        metadata_terms = set()
        title_override = str(server._state.get(item.get("id"), {}).get("title_override") or "")
        if role == "any":
            metadata_blob = " ".join(
                str(item.get(key) or "")
                for key in ("id", "slug", "custom_title", "project_path", "jsonl_path")
            ) + " " + title_override
            metadata_blob = metadata_blob.lower()
            metadata_terms = {term for term in terms if term in metadata_blob}

        found = set(metadata_terms)
        snippets = []
        if role == "any" and item['source'] == 'claude':
            project_ids = _project_id_terms(path, terms)
            if project_ids:
                found |= {term for term in terms if matches_project_id(term, project_ids)}
                snippets.append({"role": "metadata", "line": None,
                                 "text": "Project id: " + ", ".join(sorted(project_ids))})
        custom_title = str(item.get("custom_title") or "")
        display_title = title_override or custom_title
        if role == "any" and any(term in f"{custom_title} {title_override}".lower() for term in terms):
            snippets.append({"role": "title", "line": None, "text": display_title})
        if continuation_job is not None and path in continuations:
            continuation_files, continuation_hits = continuation_job.result()
            if continuation_hits is not None and path in continuation_files:
                files = continuation_files[path]
                possible = {term for term in terms if any(f in continuation_hits[term] for f in files)}
                if not set(terms) <= found | possible:
                    continue

        file_admits = admits
        if split_job is not None and str(path) in scanned:
            split_files = split_job.result()
            if split_files not in (None, split_job.PENDING) and str(path) not in split_files:
                if written_only is None:
                    written_only = markdown_plain.line_test(terms, split=False)
                file_admits = written_only

        def scan(item=item, path=path, file_admits=file_admits):
            """(terms found, snippets) in this file's messages, read from the start."""
            hit_terms, hit_snippets = set(), []
            resolved = str(path.resolve())
            messages = (codex_history.iter_messages(path) if item['source'] == 'codex' else
                        ((resolved, line, role, text)
                         for line, role, text in iter_messages(path, item['source'], file_admits)))
            for evidence_path, line_number, message_role, text in messages:
                if not text or message_role is None:
                    continue
                if role != "any" and role != message_role:
                    continue
                hay = markdown_plain.Text(text)
                line_terms = [term for term in terms if hay.has(term)]
                hit_terms.update(line_terms)
                if line_terms and len(hit_snippets) < 3:
                    # The text as written, unless no term is in it as written: then the
                    # text without Markdown syntax, where the split term is whole.
                    written = [hay.lower.find(term) for term in line_terms if term in hay.lower]
                    if written:
                        shown, first = text, min(written)
                    else:
                        shown = hay.plain
                        first = min(hay.find(term)[1] for term in line_terms)
                    start = max(0, first - 90)
                    end = min(len(shown), first + 260)
                    excerpt = re.sub(r"\s+", " ", shown[start:end]).strip()
                    hit_snippets.append({
                        "role": message_role, "line": line_number, "source_path": evidence_path,
                        "anchor_kind": "N" if item["source"] == "devin" else "L",
                        "text": ("…" if start else "") + excerpt + ("…" if end < len(shown) else ""),
                    })
            return hit_terms, hit_snippets

        scanned_messages = _read_twice(scan, path)
        if scanned_messages is None:
            continue
        found |= scanned_messages[0]
        snippets.extend(scanned_messages[1][:max(0, 3 - len(snippets))])

        if len(found) < len(terms):
            continue
        results.append({
            "id": item.get("id"),
            # Each hit keeps its own record id and line anchors; the conversation id only
            # says which conversation that evidence belongs to.
            "conversation_id": (conversations().get(item.get("id")) or {}
                                ).get("conversation_id", item.get("id")),
            # More than 1: read the whole conversation with `context <conversation_id>`.
            "conversation_parts": len((conversations().get(item.get("id")) or {}
                                       ).get("conversation_records") or []) or 1,
            "slug": item.get("slug"),
            "source": item["source"],
            "project_path": item.get("project_path"),
            "jsonl_path": item["jsonl_path"],
            "mtime_iso": item.get("mtime_iso"),
            "activity_at": activity_time(item),
            "activity_at_iso": item.get("activity_at_iso") or item.get("mtime_iso"),
            "size": item.get("size"),
            "is_subagent": item["is_subagent"],
            "parent_session_id": item["parent_session_id"],
            "snippets": snippets,
        })

    if split_job is not None:
        split_job.stop()  # a search that finished first has no use for the rest of the scan
    background.shutdown(wait=False)

    # The same Claude session can have a tiny worktree placeholder and a real project copy.
    # Keep the largest matching copy, aligned with the dashboard's card behavior.
    winners = {}
    for entry in results:
        sid = entry.get("id") or entry["jsonl_path"]
        previous = winners.get(sid)
        if (previous is None or
                (entry["source"] == "codex" and
                 codex_source.rollout_rank(Path(entry["jsonl_path"])) >
                 codex_source.rollout_rank(Path(previous["jsonl_path"]))) or
                (entry["source"] != "codex" and
                 (entry.get("size") or 0) > (previous.get("size") or 0))):
            winners[sid] = entry
    deduped = list(winners.values())
    deduped.sort(key=activity_time, reverse=True)
    return deduped[:limit]


def conversation_facts(item: dict, target: Optional[str] = None) -> dict:
    """Report the conversation a resolved record belongs to, and how we got here.

    Identity is additive. The record id in every other field stays exactly what it was, so
    an Agent that stored a Session ID keeps reading the same transcript. When the caller
    passed a conversation id instead, ``resolved_from_conversation_id`` says so explicitly:
    nothing here retargets a supervision cursor behind the caller's back.
    """
    record_id = item.get("id")
    facts = server.conversation_for_record(record_id)
    if facts:
        facts = dict(facts)
        facts["conversation_evidence"] = "scan_cache"
    else:
        # The CLI reads the dashboard's warm scan cache rather than scanning the library
        # itself. When that cache is missing or was written by an older build, the library
        # is unknown, and the only honest answer is that this record is its own
        # conversation as far as we can see -- never a guess at a wider one.
        facts = {"conversation_id": record_id, "conversation_current_id": record_id,
                 "conversation_records": [{"id": record_id, "relation": None,
                                           "is_current": True}],
                 "conversation_evidence": "record_only",
                 "conversation_evidence_reason":
                     "scan cache absent or written by an older schema; start the dashboard "
                     "once to refresh it, then this record's conversation is reported in full"}
    if target and target != record_id and server.conversation_index().get(target) == record_id:
        facts["resolved_from_conversation_id"] = target
        facts["resolution_note"] = (f"conversation {target} -> current record {record_id}")
    return facts


def _timestamp(value) -> float:
    """Parse one message timestamp; unusable values count as never."""
    try:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            value = parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp()
        return float(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0


def recent_sessions(
    *,
    since: Optional[str] = "1d",
    by: str = "activity",
    source: Optional[str] = None,
    project: Optional[str] = None,
    include_suspected: bool = False,
    include_subagents: bool = False,
    limit: int = 50,
) -> list[dict]:
    """List recently active Sessions using the dashboard's selection hints.

    Discovery for a consumer that does not yet know which Session to read. The
    single-turn rule is the same reversible presentation hint the dashboard uses:
    it is not proof of automation, and a local human confirmation overrides it.
    """
    since_ts = _parse_since(since)
    server.load_state()
    rows = []
    for path in _candidate_paths(source, include_subagents):
        try:
            # Message times never exceed the file's modification time, so an older file
            # cannot hold newer activity. Database-backed sources have no file to stat.
            if since_ts is not None and path.stat().st_mtime < since_ts:
                continue
        except OSError:
            pass
        try:
            item = session_metadata(path)
        except SessionLookupError:
            continue
        if project and project.lower() not in str(item.get("project_path") or "").lower():
            continue
        if item["is_subagent"] and not include_subagents:
            continue

        # A record that a later rewind, resume or compaction superseded is not where new
        # work lands, so discovery offers the conversation's current record only -- the same
        # rule /api/session-choices follows. Identity stays additive: the row keeps its own
        # record id, and an unknown conversation (cold scan cache) is never assumed away.
        facts = server.conversation_for_record(item.get("id")) or {}
        if (facts.get("conversation_current_id") or item.get("id")) != item.get("id"):
            continue
        # Personal state is stored per record and read per conversation, so a title or a
        # participation confirmation written before a rewind still speaks for it. Without
        # this, the filter above would hide the record that carries the confirmation and
        # the conversation would silently fall back to "suspected".
        merged = session_identity.merge_conversation_state(
            [record["id"] for record in facts.get("conversation_records") or []]
            or [item.get("id")], item.get("id"), server._state)
        group, reason = item["selection_group"], item["selection_reason"]
        if group == "other" and merged["human_confirmed"]:
            group, reason = "primary", "human_confirmed"
        if group == "other" and not include_suspected:
            continue

        users = [m for m in item.get("recent_msgs", []) if m.get("role") == "user" and m.get("text")]
        last_user = max((_timestamp(m.get("ts")) for m in users), default=0.0)
        activity = float(activity_time(item) or 0)
        # Some adapters (Codex) keep preview text without per-message times. Rather than
        # drop those Sessions from a user-ranked list, rank them by conversation activity
        # and report the unknown user time as null.
        moment = (last_user or activity) if by == "user" else activity
        if since_ts is not None and moment < since_ts:
            continue

        opener = next((m for m in users if m.get("is_first")), users[0] if users else {})
        title = (merged["title_override"] or item.get("custom_title") or opener.get("text")
                 or Path(item.get("project_path") or "").name or "Untitled session")
        rows.append({
            "id": item.get("id"),
            # The record id above is what every other command takes. The conversation id
            # only says which conversation this record is the current member of.
            "conversation_id": facts.get("conversation_id", item.get("id")),
            # More than 1: the conversation continued across files; `context <conversation_id>`
            # reads all of them as one window, `context <id>` this file only.
            "conversation_parts": len(facts.get("conversation_records") or []) or 1,
            "source": item["source"],
            "title": " ".join(str(title).split())[:100],
            "project_path": item.get("project_path"),
            "jsonl_path": item["jsonl_path"],
            "activity_at_iso": item.get("activity_at_iso"),
            "last_user_at_iso": (datetime.fromtimestamp(last_user, timezone.utc).isoformat()
                                 if last_user else None),
            "selection_group": group,
            "selection_reason": reason,
            "is_subagent": item["is_subagent"],
            "parent_session_id": item["parent_session_id"],
            "_moment": moment,
        })
    rows.sort(key=lambda row: row["_moment"], reverse=True)
    for row in rows:
        del row["_moment"]
    return rows[:limit]


# A complete first UUID group is an address. Shorter hex strings (e.g. "cafe")
# can also be ordinary search terms when no ID begins with them.
UUID_PATTERN = "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"


def _uuid_target(value):
    if not isinstance(value, str) or not 4 <= len(value) <= len(UUID_PATTERN):
        return False
    return all(ch == "-" if slot == "-" else ch in "0123456789abcdef"
               for ch, slot in zip(value.lower(), UUID_PATTERN))


def _uuid_paths(prefix, source, include_subagents):
    """Only transcripts with an owning ID can participate in identity lookup."""
    full = len(prefix) == len(UUID_PATTERN)
    if source in (None, "codex"):
        if full:
            path, child = codex_source.find_rollout_by_session_id(prefix)
            if path is not None and child is None:
                yield path
        else:
            paths = (path for path in iter_session_paths("codex", include_subagents)
                     if ((codex_source._read_session_meta(path) or {}).get("id") or "")
                     .lower().startswith(prefix))
            yield from codex_history.canonical_paths(paths)

    for other in ("claude", "antigravity", "pi", "kimi"):
        if source not in (None, other):
            continue
        if other == "claude" and full and not include_subagents:
            yield from server.PROJECTS_DIR.glob(f"*/{prefix}.jsonl")
            continue
        for path in iter_session_paths(other, include_subagents):
            if other == "claude":
                # An explicitly included subagent may use a non-UUID filename.
                if path.stem.lower().startswith(prefix) or path.parent.name == "subagents":
                    yield path
            elif other == "antigravity":
                if ag_source._conv_id(path).lower().startswith(prefix):
                    yield path
            elif other == "kimi":
                if kimi_source.session_id_for_path(path).lower().startswith(prefix):
                    yield path
            else:
                # Pi owns the ID in its header, including after a file rename.
                try:
                    with path.open(encoding="utf-8") as handle:
                        header = json.loads(handle.readline())
                    if header.get("type") == "session" and str(header.get("id")).lower().startswith(prefix):
                        yield path
                except (OSError, ValueError, AttributeError):
                    continue


def _resolve_uuid(target, source, project, include_subagents):
    prefix = target.lower()
    matches = {}
    for path in _uuid_paths(prefix, source, include_subagents):
        item = session_metadata(path)
        sid = item["id"]
        if not _uuid_target(sid) or len(sid) != len(UUID_PATTERN) or not sid.lower().startswith(prefix):
            continue
        if project and project.lower() not in (item.get("project_path") or "").lower():
            continue
        key = (item["source"], sid)
        # As in the dashboard, prefer the largest copy of one Claude record.
        if key not in matches or item["size"] > matches[key]["size"]:
            matches[key] = item
    if not matches:
        if len(prefix) == len(UUID_PATTERN) and source in (None, "codex"):
            for root in (codex_source.CODEX_ROOT, codex_source.CODEX_ARCHIVED_ROOT):
                if next(root.rglob(f"rollout-*{prefix}*.jsonl.zst"), None) is not None:
                    raise SessionNotFound(f"no readable session owns {target!r}; a compressed "
                                          "Codex filename matches, but ownership is unverified")
        if len(prefix) < 8:
            return None
        raise SessionNotFound(f"no readable session owns ID or ID prefix {target!r}")
    if len(matches) > 1:
        raise SessionAmbiguous(target, [
            {field: item[field] for field in ("id", "source", "jsonl_path")}
            for _, item in sorted(matches.items())
        ])
    return Path(next(iter(matches.values()))["jsonl_path"])


def resolve_target(
    target: str,
    *,
    source: Optional[str] = None,
    project: Optional[str] = None,
    include_subagents: bool = False,
) -> Path:
    candidate = Path(target).expanduser()
    if devin_source.is_devin_path(candidate):
        session_metadata(candidate)
        return candidate.resolve()
    if candidate.is_file():
        session_metadata(candidate)
        return candidate.resolve()
    if ("/" in target or target.endswith(".jsonl")) and not candidate.exists():
        raise SessionNotFound(f"session path does not exist: {candidate}")

    if _uuid_target(target):
        owner = _resolve_uuid(target, source, project, include_subagents)
        if owner is not None:
            return owner

    namespace, _, suffix = target.partition("_")
    named_id = target.startswith("devin:") or (
        namespace in {"session", "local"} and len(suffix) == len(UUID_PATTERN) and _uuid_target(suffix))
    direct = server._find_jsonl(target)
    if direct is not None:
        item = session_metadata(direct)
        if named_id and item["id"] != target and server.conversation_index().get(target) != item["id"]:
            raise SessionNotFound(f"no session owns {target!r}")
        if source and item["source"] != source:
            raise SessionNotFound(f"session {target!r} is not from source {source!r}")
        if project and project.lower() not in (item.get("project_path") or "").lower():
            raise SessionNotFound(f"session {target!r} is not in project {project!r}")
        return direct.resolve()

    if named_id:
        raise SessionNotFound(f"no session owns {target!r}")

    matches = search_sessions(
        target,
        source=source,
        project=project,
        include_subagents=include_subagents,
        limit=10,
    )
    if not matches:
        raise SessionNotFound(f"no session matches {target!r}")
    if len(matches) > 1:
        raise SessionAmbiguous(target, matches)
    return Path(matches[0]["jsonl_path"])


def _line_count(path: Path) -> int:
    count = 0
    last = b""
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            count += chunk.count(b"\n")
            last = chunk[-1:]
    return count + (1 if last and last != b"\n" else 0)


def _filter_from_cursor_line(body: str, cursor_line: int) -> str:
    """Keep the cursor line once more so a partially written final record is not missed."""
    if cursor_line <= 0:
        return body
    kept = []
    current_anchor = 0
    for line in body.splitlines():
        match = ANCHOR_RE.search(line)
        if match:
            current_anchor = int(match.group(1))
        if current_anchor >= cursor_line:
            kept.append(line)
    return "\n".join(kept).lstrip("\n")


_KIMI_TERMINAL = {
    # Kimi writes `turn.ended.reason` per turn; only "completed" has been observed. Map the
    # obvious spellings onto the Codex vocabulary; anything else stays "unknown".
    "completed": "complete",
    "complete": "complete",
    "cancelled": "aborted",
    "canceled": "aborted",
    "aborted": "aborted",
    "interrupted": "aborted",
    "error": "error",
    "failed": "error",
}


def _observed_terminal(item: dict) -> str:
    reason = item.get("last_stop_reason")
    if item["source"] == "kimi":
        return _KIMI_TERMINAL.get(reason, "unknown") if isinstance(reason, str) else "unknown"
    if item["source"] != "codex":
        return "unknown"
    return reason if reason in {"complete", "aborted", "error"} else "unknown"


def _codex_context(path, after_line=0, cursor_source_path=None, historical_terminal=False,
                   records=None, issues=None, relations=None, first_turn=None, last_turns=None,
                   scope=None):
    """`scope` is codex_history.export_scope()'s answer for callers that pass `records`."""
    from sources import codex_history
    if records is None and (cursor_source_path or str(after_line).startswith('cx1:')):
        source, line = cursor_source_path, after_line
        if str(line).startswith('cx1:'):
            import base64
            _, encoded, number = str(line).split(':')
            source = base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)).decode()
            line = int(number)
        line = int(line)
        if line > 0:
            from sources import history_index
            # A branch's cursor is in its own records; the parent's part is not exported.
            plan = codex_history.export_scope(path, history_index.plan(path, codex_history.resolve))
            source = str(Path(source).resolve())
            matches = [i for i, s in enumerate(plan['segments']) if s['path'] == source]
            if not matches:
                raise ValueError('cursor source is not in the effective history')
            segment = plan['segments'][matches[0]]
            if line > segment['coordinates'][-1][0]:
                raise ValueError('cursor is in a replaced or truncated history tail; reconcile context before continuing')
            selected = history_index.window(segment, line)
            for later in plan['segments'][matches[0] + 1:]:
                selected.extend(history_index.window(later))
            return _codex_context(path, line, source, historical_terminal, records=selected,
                                  issues=plan['issues'],
                                  relations={s['path']: s.get('relation') for s in plan['segments']},
                                  first_turn=first_turn, last_turns=last_turns, scope=plan)
    history = (codex_history.export_scope(path, codex_history.load(path))
               if records is None else None)
    scope = history if history is not None else scope
    rows = history['records'] if history is not None else records
    issues = history['issues'] if history is not None else (issues or [])
    changed = bool(cursor_source_path and Path(cursor_source_path).resolve() != Path(path).resolve())
    if str(after_line).startswith('cx1:'):
        import base64
        _, encoded, number = str(after_line).split(':')
        cursor_source_path = base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)).decode()
        after_line = int(number)
        changed = Path(cursor_source_path).resolve() != Path(path).resolve()
    after_line = int(after_line)
    if records is None and after_line:
        source = cursor_source_path or path
        if cursor_source_path:
            index = codex_history.cursor_position(history, source, after_line)
            rows = rows[index:]
        else:
            # A bare line number cannot identify a previous segment. Report replay.
            _, migrated = codex_source.resume_cursor(path, after_line)
            if not migrated:
                rows = [row for row in rows if row['path'] == str(Path(path).resolve()) and row['line'] >= after_line]
            changed = migrated
    body = anchored_transcript.render_codex(path, records=rows)
    body, turn_notes = anchored_transcript.slice_from_turn(body, first_turn, last_turns)
    cursor_rows = history['records'] if history is not None else records
    last = max((r['line'] for r in cursor_rows if r['path'] == str(Path(path).resolve())), default=0)
    meta = session_metadata(path)
    source_segments = {}
    for row in cursor_rows:
        source_segments.setdefault(row['path'], []).append(row)
    # Carry the relation resolve() assigned; rebuilding it from the manifest alone cannot tell
    # a page linked by history_base from an unlinked same-id page.
    if relations is None:
        relations = {s['path']: s.get('relation') for s in (history or {}).get('segments', [])}
    manifest = {'segments': [
        {'path': source, 'session_id': (codex_source._read_session_meta(Path(source)) or {}).get('id'),
         'relation': relations.get(source), 'records': entries}
        for source, entries in source_segments.items()]}
    branch = (scope or {}).get('branch')
    header = [anchored_transcript.digest_header(Path(path).resolve(), 'codex',
              source_files=codex_history.references(path, manifest), scope=scope),
              '# SESSION_ID: ' + str(meta.get('id')), '# PROJECT: ' + str(meta.get('project_path') or ''),
              '# FORKED_FROM: ' + json.dumps(codex_history.fork_lineage(codex_source._read_session_meta(path))),
              *(['# BRANCH_OF: ' + json.dumps(branch)] if branch else []),
              '# CONTEXT_COMPLETE: ' + str(not issues).lower(),
              '# CONTEXT_ISSUES: ' + json.dumps(issues),
              '# RETURNED_CONTENT: ' + ('yes' if body.strip() else 'no'),
              '# INPUT_CURSOR: L' + str(after_line), '# SOURCE_CHANGED: ' + str(changed).lower(),
              '# NEXT_CURSOR: L' + str(last), '# NEXT_LINE: L' + str(last),
              '# CURSOR_SOURCE_PATH: ' + str(Path(path).resolve()),
              '# SOURCE_CURSOR: ' + str(codex_source.next_cursor(path, last)),
              *turn_notes,
              '# REPEATED_CURSOR_LINE: ' + ('L' + str(after_line) if after_line else 'none'),
              '# HISTORICAL_TERMINAL_NOT_CURRENT_STATE: ' + _observed_terminal(meta) if historical_terminal else '# EXPLICIT_TERMINAL: ' + _observed_terminal(meta),
              '# Physical line anchors belong to the accompanying source file.',
              '# A quiet file is not proof of liveness or task completion.']
    return '\n'.join(header) + '\n\n' + (body or '[NO NEW RENDERED CONTENT]')


def _observe_codex(path, args):
    from sources import codex_history, runtime_events
    from sources import history_index
    # A branch observes its own records; the parent's part is not part of it.
    plan = codex_history.export_scope(path, history_index.plan(path, codex_history.resolve))
    codex_history.require_complete(plan)
    sid = session_metadata(path)['id']
    segments = [s for s in plan['segments'] if s['session_id'] == sid]
    source = str(Path(args.cursor_source_path).resolve()) if args.cursor_source_path else None
    def decode(value):
        if not str(value).startswith('cx1:'):
            return None, int(value)
        import base64
        _, encoded, line = str(value).split(':')
        return str(Path(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)).decode()).resolve()), int(line)
    ns, native = decode(args.native_line_cursor)
    cs, conversation = decode(args.cursor_line)
    identities = {value for value in (source, ns, cs) if value is not None}
    if len(identities) > 1:
        raise ValueError('native and conversation cursors name different sources')
    source = next(iter(identities), None)
    if min(native, conversation) < 0 or not 1 <= args.limit <= 200:
        raise ValueError('invalid native cursor or limit')
    unqualified = source is None and bool(native or conversation)
    if source:
        matches = [i for i, s in enumerate(segments) if s['path'] == source]
        if not matches:
            raise ValueError('cursor source is not in the effective same-thread history')
        index = matches[0]
        end = segments[index]['coordinates'][-1][0]
        if native > end or conversation > end:
            raise ValueError('cursor is in a replaced or truncated history tail; reconcile context before continuing')
        if native == end and conversation == end and index + 1 < len(segments):
            index += 1
            native = conversation = 0
    else:
        index = 0
        native = conversation = 0
    segment = segments[index]
    changed = source is not None and source != segment['path']
    page_rows = history_index.window(segment, min(native + 1, max(1, conversation)))
    selected = [row for row in page_rows if row['line'] > native]
    events, last, more = [], native, False
    for row in selected:
        record = row['record']
        event = record.get('payload', {}) if record.get('type') == 'event_msg' else {}
        if event.get('type') in {'task_started', 'task_complete', 'turn_aborted', 'error'}:
            if len(events) >= args.limit:
                more = True
                break
            events.append({'line': row['line'], 'source_path': row['path'],
                'facts': {k: event[k] for k in ('type', 'turn_id', 'agentId', 'reason') if k in event},
                'timestamp': record.get('timestamp')})
        last = row['line']
    body_rows = [row for row in page_rows if row['line'] >= max(1, conversation)]
    # A page advances to this segment's end for conversation, independently of native paging.
    context_rows = body_rows
    if source is None and index == 0:
        inherited = []
        for prior in plan['segments']:
            if prior['path'] == segment['path']:
                break
            inherited.extend(history_index.window(prior))
        context_rows = inherited + context_rows
    text = _codex_context(Path(segment['path']), records=context_rows, historical_terminal=True,
                          scope=plan)
    result = {'source': 'codex', 'session_id': sid, 'transcript_path': segment['path'],
        'context_complete': True, 'history_issues': [],
        'history_cache': plan.get('cache', 'disabled'),
        'hooks': runtime_events.read('codex', sid, args.event_cursor, args.limit),
        'native': {'events': events, 'next_line_cursor': last,
            'source_cursor': codex_source.next_cursor(segment['path'], last),
            'has_more': more or index + 1 < len(segments)}, 'conversation': text,
        'interpretation': 'Only verified effective history is returned. Events do not prove task completion.'}
    if changed:
        result['cursor_reset_reason'] = 'transcript_changed'
    elif unqualified:
        result['cursor_reset_reason'] = 'cursor_source_missing'
    return result


def render_context(path: Path, after_line: int = 0, historical_terminal: bool = False,
                   cursor_source_path=None, target=None, delta: bool = False,
                   first_turn=None, last_turns=None) -> str:
    item = session_metadata(path)
    if item["source"] == "codex":
        return _codex_context(path, after_line, cursor_source_path, historical_terminal,
                              first_turn=first_turn, last_turns=last_turns)
    if item["source"] == "devin":
        return devin_source.render_context(path, int(after_line),
                                           first_turn=first_turn, last_turns=last_turns)
    input_cursor = after_line
    changed = False
    after_line = int(after_line)
    if item["source"] == "claude" and cursor_source_path:
        changed = Path(cursor_source_path).resolve() != path.resolve()
        after_line = claude_history.remap_cursor(path, cursor_source_path, after_line)
    elif cursor_source_path and Path(cursor_source_path).resolve() != path.resolve():
        raise ValueError("cursor source changed without supported continuation evidence")
    claude_selection = claude_history.rewind_status(path) if item['source'] == 'claude' else {}
    full_claude_branch = (item['source'] == 'claude' and
                          claude_selection.get('reason') != 'missing_leaf_pointer')
    facts = conversation_facts(item, target)
    # Opt-in for readers that keep their own cursor: return only the cursor onward and
    # name the earlier anchors a rewind removed, instead of the whole branch to diff.
    delta_requested = bool(delta) and full_claude_branch and after_line > 0
    # A conversation id names the conversation's current record, which is not necessarily
    # the record the caller read last, and a bare line number carries no file identity.
    # Applying it to a different transcript would silently skip lines this reader never saw,
    # so return the full selected branch instead and say why. Naming the cursor's own record
    # with --cursor-source-path maps it explicitly, and delta applies again.
    cursor_unattributed = bool(delta_requested and not cursor_source_path
                               and facts.get("resolved_from_conversation_id")
                               and len(facts.get("conversation_records") or []) > 1)
    delta_mode = delta_requested and not cursor_unattributed
    removed = claude_history.hidden_lines(path, after_line) if delta_mode else None
    if full_claude_branch and not delta_mode:
        after_line = 0
    total_lines = (claude_history.summary(path)['physical_lines'] if item["source"] == "claude"
                   else _line_count(path))
    if after_line > total_lines:
        raise SessionLookupError(
            f"cursor L{after_line} is beyond current end L{total_lines}; restart from line 0"
        )
    # An Antigravity rewind is appended to the same file and retroactively abandons rows a
    # follower may already hold. The cursor still works, because rendered anchors stay the
    # file's own ascending physical lines; what the reader additionally needs is the list of
    # lines at or before its cursor that left the conversation, reported in the same
    # REMOVED_BEFORE_CURSOR vocabulary Claude's delta follow uses. Antigravity's live-history
    # rule is always decidable, so this is never `unknown`.
    ag_removed = (sorted(number for number in ag_source.abandoned_line_numbers(path)
                         if number <= after_line)
                  if item["source"] == "antigravity" and after_line > 0 else None)
    if item["source"] == "kimi":
        body = anchored_transcript.render_kimi(path)
    elif item["source"] == "pi":
        body = anchored_transcript.render_pi(path)
    elif item["source"] == "antigravity":
        body = anchored_transcript.render_antigravity(path)
    else:
        body = anchored_transcript.render_claude(path, first=after_line)
    # Pi can switch branches inside one file. Return the complete selected branch
    # on follow rather than pretending an append-only cursor preserves its context.
    if item["source"] not in {"pi", "claude"}:
        body = _filter_from_cursor_line(body, after_line)
    # Turn slicing reads the [U#] this body actually printed, so it composes with whatever
    # the cursor already removed instead of second-guessing it, and RETURNED_CONTENT below
    # keeps describing what the caller receives.
    body, turn_notes = anchored_transcript.slice_from_turn(body, first_turn, last_turns)
    header = anchored_transcript.digest_header(path.resolve(), item["source"])
    records = " ".join(
        f"{record['id']}{'*' if record.get('is_current') else ''}"
        f"{'(' + record['relation'] + ')' if record.get('relation') else ''}"
        for record in facts.get("conversation_records") or [])
    observation = "\n".join([
        f"# SESSION_ID: {item.get('id')}",
        f"# CONVERSATION_ID: {facts.get('conversation_id')}",
        f"# CONVERSATION_RECORDS: {records}  (* = current; this transcript is SESSION_ID only)",
        *([f"# RESOLVED_FROM_CONVERSATION: {facts['resolution_note']}"]
          if facts.get("resolution_note") else []),
        *_window_part_note(item, facts),
        f"# PROJECT: {item.get('project_path') or ''}",
        f"# INPUT_CURSOR: {input_cursor if str(input_cursor).startswith('cx1:') else 'L' + str(input_cursor)}",
        f"# SOURCE_CHANGED: {str(changed).lower()}",
        *(['# HISTORY_SWITCH: caller selected this target; shared UUID maps the cursor, not supervision authority.',
           '# Reconcile any prior branch-only context; related files remain available separately.']
          if changed and item['source'] == 'claude' else []),
        *(['# FOLLOW_MODE: full selected branch; reconcile removed entries after rewind'
           if claude_selection.get('evidence') else
           '# FOLLOW_MODE: full saved history; selected branch unverified, reconcile previous context']
          if full_claude_branch and not delta_mode else []),
        *(['# FOLLOW_MODE: delta from cursor; selected branch verified',
           f'# REMOVED_BEFORE_CURSOR: {anchored_transcript.line_ranges(removed)}']
          if delta_mode and removed is not None else []),
        *([f"# FOLLOW_MODE: delta from cursor; selected branch unverified ({claude_selection.get('reason')}), "
           'every saved record is kept, so removed entries cannot be determined',
           '# REMOVED_BEFORE_CURSOR: unknown']
          if delta_mode and removed is None else []),
        *(['# DELTA_NOT_APPLIED: the target was given as a conversation id, the conversation '
           f"has several records and the current one is {facts.get('conversation_current_id')}, "
           'so a bare cursor cannot be attributed to this transcript; the full selected branch '
           'is returned instead. Re-run with --cursor-source-path naming the record the cursor '
           'came from to get the delta.']
          if cursor_unattributed else []),
        *(['# FOLLOW_MODE: full selected branch (Pi can change branches)'] if item["source"] == "pi" else []),
        *(['# FOLLOW_MODE: live history after in-file rewinds; abandoned rows are not rendered']
          if item["source"] == "antigravity" else []),
        *([f"# REMOVED_BEFORE_CURSOR: {anchored_transcript.line_ranges(ag_removed)}"]
          if ag_removed is not None else []),
        *turn_notes,
        f"# REPEATED_CURSOR_LINE: {'L' + str(after_line) if after_line and item['source'] != 'pi' else 'none'}",
        f"# NEXT_CURSOR: L{total_lines}",
        f"# CURSOR_SOURCE_PATH: {path.resolve()}",
        f"# NEXT_LINE: L{total_lines}",
        f"# RETURNED_CONTENT: {'yes' if body.strip() else 'no'}",
        (f"# HISTORICAL_TERMINAL_NOT_CURRENT_STATE: {_observed_terminal(item)}"
         if historical_terminal else f"# EXPLICIT_TERMINAL: {_observed_terminal(item)}"),
        ("# Compare the full selected branch with the previous snapshot, including removed entries."
         if item["source"] == "pi" or full_claude_branch else
         "# The cursor line is returned again on follow; ignore it when its [L#] was already seen."),
        *(['# Retire anything derived from REMOVED_BEFORE_CURSOR anchors: a rewind appended after '
           'your last read can abandon lines you already received.']
          if ag_removed else []),
        "# A quiet file is not proof that its Agent is still running or has finished.",
    ])
    return header + "\n" + observation + "\n\n" + (body or "[NO NEW RENDERED CONTENT]")


def _window_part_note(item: dict, facts: dict) -> list:
    """One header line naming this file's place in a conversation saved as several files."""
    records = facts.get("conversation_records") or []
    if len(records) < 2 or item.get("source") != "claude":
        return []
    index = next((i for i, record in enumerate(records) if record["id"] == item.get("id")), None)
    if index is None:
        return []
    return [f"# WINDOW_PART: this transcript is F{index + 1} of {len(records)} files of conversation "
            f"{facts.get('conversation_id')}; read the whole conversation with: "
            f"context {item.get('id')} --whole-conversation"]


def wants_whole_window(args, target) -> bool:
    """Whether `context` reads the whole window of a conversation saved as several files.

    `--whole-conversation` asks for it with any id of the conversation. Without it, only an id
    that names a conversation and no record does: a record id always reads exactly that record.
    A cursor or `--current-record` keeps the read on one record.
    """
    if getattr(args, "command", None) != "context" or getattr(args, "current_record", False):
        return False
    if str(getattr(args, "after_line", 0) or 0) not in ("0", "L0") or getattr(args, "cursor_source_path", None):
        return False
    if not target:
        return False
    if not getattr(args, "whole_conversation", False) and (
            server.conversation_index().get(target) in (None, target)
            or server.conversation_for_record(target)):
        return False
    return server.conversation_window(target)[0] is not None


def render_window_context(target: str, first_turn=None, last_turns=None) -> str:
    """The whole conversation a window id names: every file once, in order, one [U#] numbering.

    The cursor lines still describe the current record, because new activity only lands
    there: a caller that goes on to `follow` keeps the contract it has always had.
    """
    window, facts, _ = server.conversation_window(target)
    conversation_id = (facts or {}).get("conversation_id") or target
    current = window.parts[-1]
    current_path = Path(current["path"])
    item = session_metadata(current_path)
    body = window.render_anchored()
    body, turn_notes = anchored_transcript.slice_from_turn(body, first_turn, last_turns)
    total_lines = claude_history.summary(current_path)["physical_lines"]
    n = len(window.parts)
    observation = "\n".join([
        f"# SESSION_ID: {current['id']}",
        f"# CONVERSATION_ID: {conversation_id}",
        f"# READ_SCOPE: whole conversation, {n} files (F1-F{n}); F{n} is the current record. "
        "Add --current-record to read only that file.",
        f"# PROJECT: {item.get('project_path') or ''}",
        "# INPUT_CURSOR: L0",
        "# SOURCE_CHANGED: false",
        *turn_notes,
        "# REPEATED_CURSOR_LINE: none",
        f"# NEXT_CURSOR: L{total_lines}",
        f"# CURSOR_SOURCE_PATH: {current_path.resolve()}",
        f"# NEXT_LINE: L{total_lines}",
        f"# RETURNED_CONTENT: {'yes' if body.strip() else 'no'}",
        f"# EXPLICIT_TERMINAL: {_observed_terminal(item)}",
        f"# NEXT_CURSOR is a line of F{n} ({current['id']}); follow that record id with it.",
        "# A quiet file is not proof that its Agent is still running or has finished.",
    ])
    return window.header(conversation_id) + "\n" + observation + "\n\n" + (body or "[NO NEW RENDERED CONTENT]")


def read_evidence(path: Path, line: int, context: int = 1, max_chars: int = 12_000) -> str:
    if devin_source.is_devin_path(path):
        try:
            return devin_source.read_evidence(path, line, context, max_chars)
        except (ValueError, OSError, sqlite3.Error) as exc:
            raise SessionLookupError(str(exc)) from exc
    if line < 1:
        raise SessionLookupError("line must be at least 1")
    start = max(1, line - max(0, context))
    end = line + max(0, context)
    selected = []
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        for line_number, raw in enumerate(handle, start=1):
            if line_number < start:
                continue
            if line_number > end:
                break
            text = raw.rstrip("\n")
            if max_chars and len(text) > max_chars:
                text = text[:max_chars] + f" …[{len(text) - max_chars} chars omitted]"
            selected.append(f"[L{line_number}] {text}")
    if not selected:
        raise SessionLookupError(f"line L{line} does not exist in {path}")
    return "\n".join(selected)


def _antigravity_rewind_facts(path: Path) -> dict:
    """What an in-file rewind removed from this transcript, named by physical line.

    `total_lines` beside it stays the raw file length, so the two together say how much of
    the file the reading covers, and the abandoned lines remain readable with `evidence`.
    """
    _live, report, _total = ag_source.live_history(path)
    return {
        'history_semantics': 'live_history_after_in_file_rewind',
        'rewind_abandoned_rows': report['abandoned_rows'],
        'rewind_abandoned_lines': anchored_transcript.line_ranges(report['abandoned_lines']),
        'rewinds': report['rewinds'],
    }


def status_for(path: Path) -> dict:
    from sources import runtime_events
    item = session_metadata(path)
    facts = conversation_facts(item)
    if item["source"] == "devin":
        _, chain = devin_source.read_session(path)
        return {**item, **facts, "total_nodes": len(chain), "anchor_kind": "N",
                "next_cursor": f"N{chain[-1]['row_id'] if chain else 0}",
                "follow_mode": "full-snapshot", "liveness": "unknown",
                "explicit_terminal": "unknown"}
    total_lines = _line_count(path)
    return {
        "id": item.get("id"),
        "slug": item.get("slug"),
        "source": item["source"],
        "project_path": item.get("project_path"),
        "jsonl_path": item["jsonl_path"],
        **({'source_files': codex_history.references(path),
            'forked_from': codex_history.fork_lineage(codex_source._read_session_meta(path)),
            'spawned_from': codex_history.spawn_lineage(codex_source._read_session_meta(path))}
           if item['source'] == 'codex' else
           claude_history.describe(path) if item['source'] == 'claude' else
           _antigravity_rewind_facts(path) if item['source'] == 'antigravity' else {}),
        "mtime_iso": item.get("mtime_iso"),
        "size": item.get("size"),
        "total_lines": total_lines,
        "next_cursor": f"L{total_lines}",
        "last_recorded_stop_reason": item.get("last_stop_reason"),
        "explicit_terminal": _observed_terminal(item),
        "is_subagent": item["is_subagent"],
        "parent_session_id": item["parent_session_id"],
        "liveness": "unknown",
        **facts,
        "conversation_parts": len(facts.get("conversation_records") or []) or 1,
        "runtime_observations": runtime_events.read(item["source"], item.get("id")),
        # Runtime events are written by the clients themselves, under ids Logbook does not
        # mint. They are unioned at read time and never re-keyed, so each superseded record
        # still reports its own observations under its own id.
        **({"conversation_runtime_observations":
            {record["id"]: runtime_events.read(item["source"], record["id"])
             for record in facts["conversation_records"] if record["id"] != item.get("id")}}
           if len(facts.get("conversation_records") or []) > 1 else {}),
    }


def _add_target_filters(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("target", help="session ID, source reference, or search query")
    parser.add_argument("--source", choices=SUPPORTED_SOURCES,
                        help="restrict to one agent client; a target that resolves to a "
                             "different source is an error, never a silent match")
    parser.add_argument("--project", help="project-path substring")
    parser.add_argument("--include-subagents", action="store_true",
                        help="also consider sub-agent records, which are machine-to-machine "
                             "work and are left out by default")


def open_clipboard_search(port):
    """Open the dashboard's ordinary search without interpreting the clipboard as a command."""
    if sys.platform == "darwin":
        result = subprocess.run(["pbpaste", "-Prefer", "txt"], capture_output=True)
        if result.returncode:
            raise ValueError("Could not read the system clipboard")
        query = result.stdout.decode("utf-8")
    else:
        try:
            import tkinter as tk
        except ImportError as exc:
            raise ValueError("Reading the system clipboard requires tkinter on this platform") from exc
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            raise ValueError("Could not connect to the system clipboard") from exc
        root.withdraw()
        try:
            query = root.clipboard_get()
        except tk.TclError:
            query = ""
        finally:
            root.destroy()
    url = f"http://{server.HOST}:{port}/?" + urlencode({"q": query})
    if not webbrowser.open(url, new=2):
        raise ValueError("Could not open the dashboard in the default browser")


def build_parser():
    """The command surface, built separately so tests can inspect it without parsing."""
    parser = argparse.ArgumentParser(
        description="Read, hand off, follow, audit, and search local Agent sessions."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    opener = sub.add_parser("open-search", help="open dashboard search with the system clipboard")
    opener.add_argument("--port", type=server._port_arg, default=server.PORT,
                        help=f"local dashboard port (default: {server.PORT})")

    locate = sub.add_parser("locate", help="resolve a target to one transcript")
    _add_target_filters(locate)

    context = sub.add_parser("context", help="render an anchored context snapshot")
    _add_target_filters(context)
    context.add_argument("--after-line", default=0, metavar="N",
                         help="resume at this physical line (or a Codex SOURCE_CURSOR token) "
                              "where the source can. Claude and Pi answer with the whole "
                              "selected branch instead, because a rewind can replace earlier "
                              "lines; the reply's FOLLOW_MODE always says which you received")
    context.add_argument("--cursor-source-path", metavar="PATH",
                         help="the record a bare cursor line came from; a line number carries "
                              "no file identity, so a conversation spanning several records "
                              "needs this to attribute it")
    turns = context.add_mutually_exclusive_group()
    turns.add_argument("--from-turn", metavar="U13",
                       help="start at this human turn, spelled as the transcript prints it (U13 or 13)")
    turns.add_argument("--last-turns", type=int, metavar="N",
                       help="keep only the last N human turns and everything after them")
    scope = context.add_mutually_exclusive_group()
    scope.add_argument("--current-record", action="store_true",
                       help="for a conversation id whose conversation spans several files, read "
                            "only its current file (the default reads the whole conversation)")
    scope.add_argument("--whole-conversation", action="store_true",
                       help="read every file of the conversation this id belongs to as one "
                            "window; works with a record id or a conversation id")
    context.add_argument("--handoff", action="store_true",
                         help="fit the snapshot into --budget characters for a handoff: recent "
                              "turns verbatim, earlier turns reduced to the user's words and each "
                              "turn's last assistant message, every cut named in the header")
    context.add_argument("--budget", type=int, metavar="CHARS",
                         help=f"character budget for --handoff (default {handoff.DEFAULT_BUDGET})")

    follow = sub.add_parser("follow", help="render from a previous cursor, repeating its line once")
    _add_target_filters(follow)
    follow.add_argument(
        "--cursor-line", "--after-line", dest="after_line", required=True,
        help="numeric NEXT_CURSOR line or Codex SOURCE_CURSOR token; Devin returns a full snapshot",
    )

    follow.add_argument("--cursor-source-path", metavar="PATH",
                        help="the record the cursor came from; required for --delta when the "
                             "target is a conversation id with several records")
    follow.add_argument(
        "--delta", action="store_true",
        help="Claude only: return the cursor onward plus the earlier anchors a rewind removed, "
             "instead of the full selected branch",
    )

    status = sub.add_parser("status", help="report observed transcript state")
    _add_target_filters(status)

    observe = sub.add_parser("observe", help="read runtime facts and incremental conversation")
    _add_target_filters(observe)
    observe.add_argument("--event-cursor", type=int, default=0, metavar="N",
                         help="resume Logbook's own runtime events after this many already read")
    observe.add_argument("--native-line-cursor", default=0, metavar="N",
                         help="resume the source's own lifecycle events at this line "
                              "(or a Codex SOURCE_CURSOR token)")
    observe.add_argument("--cursor-line", default=0, metavar="N",
                         help="resume the conversation body at this line (or a Codex "
                              "SOURCE_CURSOR token); independent of the event cursors above")
    observe.add_argument("--limit", type=int, default=50, metavar="N",
                         help="most runtime events to return in one page (1-200)")
    observe.add_argument("--cursor-source-path", metavar="PATH",
                         help="the record these cursors came from; all of them must name the "
                              "same one")

    observe.add_argument("--delta", action="store_true",
                         help="return verified Claude conversation changes and removed line anchors; "
                              "otherwise retain the full-branch fallback")

    evidence = sub.add_parser("evidence", help="read source lines or Devin database nodes around an anchor")
    _add_target_filters(evidence)
    evidence.add_argument("--line", type=int, required=True, metavar="N",
                          help="the [L#] source line, or Devin [N#] node, to read around")
    evidence.add_argument("--context", type=int, default=1, metavar="N",
                          help="raw lines to include on each side of the anchor")
    evidence.add_argument("--max-chars", type=int, default=12_000, metavar="N",
                          help="truncate the raw extract at this many characters")

    recent = sub.add_parser("recent", help="list recently active sessions")
    recent.add_argument("--since", default="1d", help="ISO date/time, or relative such as 6h or 7d")
    recent.add_argument("--by", choices=("activity", "user"), default="activity",
                        help="rank and filter by the latest message, or by the latest user message")
    recent.add_argument("--source", choices=SUPPORTED_SOURCES, help="restrict to one agent client")
    recent.add_argument("--project", help="project-path substring")
    recent.add_argument("--include-suspected", action="store_true",
                        help="also list single-turn sessions the dashboard hides by default")
    recent.add_argument("--include-subagents", action="store_true",
                        help="also list sub-agent records, which are left out by default")
    recent.add_argument("--limit", type=int, default=50, metavar="N",
                        help="most sessions to list")

    search = sub.add_parser("search", help="search session message text")
    search.add_argument("query", help="one or more words; several are matched with AND "
                                      "across a session, and a session title or ID matches too")
    search.add_argument("--role", choices=("any", "user", "assistant", "peer"), default="any",
                        help="match human input, assistant replies, Project peer messages, "
                             "or all searchable roles")
    search.add_argument("--source", choices=SUPPORTED_SOURCES, help="restrict to one agent client")
    search.add_argument("--project", help="project-path substring")
    search.add_argument("--since", help="ISO date/time or relative days such as 7d")
    search.add_argument("--include-subagents", action="store_true",
                        help="also search sub-agent records, which are left out by default")
    search.add_argument("--limit", type=int, default=10, metavar="N",
                        help="most sessions to return")
    return parser


def parse_args(argv=None):
    return build_parser().parse_args(argv)


def _resolve_from_args(args) -> Path:
    return resolve_target(
        args.target,
        source=args.source,
        project=args.project,
        include_subagents=args.include_subagents,
    )


def _print_json(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        if args.command == "open-search":
            open_clipboard_search(args.port)
            return 0

        if args.command == "search":
            _print_json(search_sessions(
                args.query,
                role=args.role,
                source=args.source,
                project=args.project,
                since=args.since,
                include_subagents=args.include_subagents,
                limit=max(1, args.limit),
            ))
            return 0

        if args.command == "recent":
            _print_json(recent_sessions(
                since=args.since,
                by=args.by,
                source=args.source,
                project=args.project,
                include_suspected=args.include_suspected,
                include_subagents=args.include_subagents,
                limit=max(1, args.limit),
            ))
            return 0

        path = _resolve_from_args(args)
        target = getattr(args, "target", None)
        if args.command == "locate":
            metadata = session_metadata(path)
            metadata.update(conversation_facts(metadata, target))
            if metadata['source'] == 'codex':
                history = codex_history.load(path)
                # Completeness is the session's own; a missing parent is reported apart.
                scope = codex_history.export_scope(path, history)
                metadata.update(source_files=codex_history.references(path, history),
                                forked_from=history.get('forked_from'),
                                spawned_from=history.get('spawned_from'),
                                context_complete=scope['complete'], history_issues=scope['issues'],
                                **({'branch': scope['branch'],
                                    'parent_history': scope['parent_history']}
                                   if scope.get('branch') else {}))
            if metadata['source'] == 'claude':
                metadata.update(claude_history.describe(path))
                window, window_facts, index = server.conversation_window(metadata.get("id"))
                if window is not None:
                    metadata["window"] = window.manifest((window_facts or {}).get("conversation_id"))
                    metadata["window"]["addressed_part"] = index + 1
            _print_json(metadata)
        elif args.command in {"context", "follow"}:
            # `follow` shares this branch but takes no turn options: its cursor is a
            # continuation point, and a turn number is not one (a rewind renumbers).
            from_turn = getattr(args, "from_turn", None)
            if getattr(args, "budget", None) is not None and not getattr(args, "handoff", False):
                raise ValueError("--budget only applies with --handoff")
            first_turn = anchored_transcript.parse_turn_ref(from_turn) if from_turn else None
            if wants_whole_window(args, target):
                snapshot = render_window_context(target, first_turn=first_turn,
                                                 last_turns=getattr(args, "last_turns", None))
            else:
                snapshot = render_context(path,
                                          first_turn=first_turn,
                                          last_turns=getattr(args, "last_turns", None),
                                          after_line=args.after_line,
                                          cursor_source_path=args.cursor_source_path,
                                          target=target,
                                          delta=getattr(args, "delta", False))
            if getattr(args, "handoff", False):
                snapshot, _ = handoff.fit(snapshot, args.budget or handoff.DEFAULT_BUDGET)
            print(snapshot)
        elif args.command == "status":
            _print_json(status_for(path))
        elif args.command == "observe":
            from sources import runtime_events
            item = session_metadata(path)
            if item["source"] not in runtime_events.SOURCES:
                raise ValueError("runtime observation is not supported for this source")
            if item["source"] == "codex":
                _print_json(_observe_codex(path, args))
                return 0
            native_cursor, conversation_cursor = int(args.native_line_cursor), int(args.cursor_line)
            source_changed = bool(args.cursor_source_path and
                                  Path(args.cursor_source_path).resolve() != path.resolve())
            session_changed = False
            if source_changed:
                if item['source'] != 'claude':
                    raise ValueError("cursor source changed without supported continuation evidence")
                conversation_cursor = claude_history.remap_cursor(path, args.cursor_source_path, conversation_cursor)
                session_changed = (claude_history.session_id(path) !=
                                   claude_history.session_id(args.cursor_source_path))
                # Native and Hook consumers have independent cursor namespaces.
                # Claude has no native event stream; do not transplant its old line.
                native_cursor = 0

            delta_requested = bool(args.delta and item['source'] == 'claude')
            before_stat = path.stat() if item['source'] == 'claude' else None
            removed = None
            if delta_requested and not source_changed and conversation_cursor > 0:
                facts = conversation_facts(item, target)
                attributed = bool(args.cursor_source_path or not (
                    facts.get('resolved_from_conversation_id') and
                    len(facts.get('conversation_records') or []) > 1))
                if attributed:
                    removed = claude_history.hidden_lines(path, conversation_cursor)
            delta_mode = removed is not None
            conversation = render_context(
                path, after_line=conversation_cursor, historical_terminal=True,
                target=target, cursor_source_path=path if args.cursor_source_path else None,
                delta=delta_mode)

            native = runtime_events.native_events(path, item["source"], native_cursor, args.limit)
            result = {
                "source": item["source"], "session_id": item.get("id"),
                "transcript_path": str(path.resolve()),
                "hooks": runtime_events.read(item["source"], item.get("id"),
                                             0 if session_changed else args.event_cursor, args.limit),
                "native": native,
                "conversation": conversation,
                "interpretation": "Events are observations, not proof of task success. "
                                  "Use turn identities and conversation evidence. Missing events "
                                  "do not establish liveness or completion.",
            }
            if item['source'] == 'claude':
                result.update(claude_history.describe(path))
                if result.get('rewind', {}).get('reason') != 'missing_leaf_pointer':
                    result['conversation_follow_mode'] = (
                        'full_selected_branch' if result['rewind'].get('evidence')
                        else 'full_saved_history_unverified')
                    result['conversation_reconciliation_required'] = True
                if delta_mode:
                    result['conversation_follow_mode'] = 'delta_selected_branch'
                    result['conversation_reconciliation_required'] = False
                    result['conversation_delta_from'] = conversation_cursor
                    result['conversation_removed_lines'] = removed
                result['source_changed'] = source_changed
                result['session_changed'] = session_changed
                result['conversation_cursor_mapped'] = conversation_cursor
                if session_changed:
                    result['cursor_reset_reason'] = 'explicit_session_change'
                    result['cursor_reset_scope'] = ['hooks', 'native', 'turn_identity']
                    result['previous_session_id'] = claude_history.session_id(args.cursor_source_path)
            if before_stat is not None:
                after_stat = path.stat()
                if ((before_stat.st_ino, before_stat.st_size, before_stat.st_mtime_ns) !=
                        (after_stat.st_ino, after_stat.st_size, after_stat.st_mtime_ns)):
                    raise ValueError("history_changed_during_read; retry without advancing cursors")
            _print_json(result)
        elif args.command == "evidence":
            facts = conversation_facts(session_metadata(path), target)
            if facts.get("resolution_note"):
                print(f"# RESOLVED_FROM_CONVERSATION: {facts['resolution_note']}")
            print(read_evidence(
                path,
                line=args.line,
                context=max(0, args.context),
                max_chars=max(0, args.max_chars),
            ))
        return 0
    except SessionAmbiguous as exc:
        print(json.dumps({
            "error": "ambiguous",
            "target": exc.target,
            "candidates": exc.candidates,
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    except (SessionLookupError, ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
