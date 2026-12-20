"""One search engine for every surface: the messages a session holds, and which match.

Search used to be written several times over: the dashboard read each source one way,
the Agent CLI another, and Pi and Devin carried their own matchers. Each copy decided on
its own what counts as a message, how a term matches and when the search can stop, so
a fix landed in one copy and not the others. This module is now the only place that does
those things:

- `messages(path, source, ...)` yields every message of one session that search can
  match, in order, as `Message(path, line, role, text)`. Roles: "user", "assistant",
  "peer" (a Project teammate's relayed note) and claude_events.QUEUED_INPUT_ROLE (text
  typed into Claude's queue that no record shows being handed over). It covers Claude,
  Kimi and Antigravity files record by record, Codex through its whole history,
  Pi's selected branch and Devin's selected chain.
- `scan(terms, messages, ...)` matches them (sources/markdown_plain: as written or
  without Markdown syntax) and collects snippets through a formatter the surface passes.

A surface keeps only what is truly its own: which files it asks about (the dashboard's
cache and index, the CLI's own listing and filters) and how a hit is presented.
`message_of` (sources/search_text.py) is the per-record half, shared with the search-text
sidecars so the prefilter and the matcher read the same field.
"""
import json
from collections import namedtuple
from pathlib import Path

from sources import antigravity as ag_source
from sources import claude_events
from sources import codex as codex_source
from sources import devin as devin_source
from sources import kimi as kimi_source
from sources import markdown_plain
from sources import pi as pi_source
from sources import transcript_io
from sources.claude_text import normalize_record, project_message_ids, project_wake_words
from sources.search_text import message_of

Message = namedtuple("Message", "path line role text")
QUEUED = claude_events.QUEUED_INPUT_ROLE
SOURCES = ("claude", "codex", "pi", "devin", "antigravity", "kimi")


def source_of(path, is_pi=None):
    """Which source's format a session file is, by where it lives.

    `is_pi` lets a caller pass a memoized pi_source.is_pi_path (it resolves symlinks).
    """
    if codex_source.is_codex_path(path):
        return "codex"
    if (is_pi or pi_source.is_pi_path)(path):
        return "pi"
    if devin_source.is_devin_path(path):
        return "devin"
    if ag_source.is_antigravity_path(path):
        return "antigravity"
    if kimi_source.is_kimi_path(path):
        return "kimi"
    return "claude"


def messages(path, source, *, lines=None, admits=None, codex_messages=None, project_ids=None):
    """Yield every message of one session that search can match, in order.

    lines: (physical line number, raw line) pairs to read instead of the whole file, for a
        caller that already knows the other lines hold no term (Claude, Kimi, Antigravity).
    admits: a markdown_plain.line_test; a raw line it rejects is not parsed.
    codex_messages: for Codex, (file, line, role, text) already taken from the history's
        files, instead of reading the history.
    project_ids: a set to fill with the Project thread and message ids of Claude records.
    """
    if source == "codex":
        rows = codex_messages if codex_messages is not None else _codex_history_messages(path)
        for file, line, role, text in rows:
            if text:
                yield Message(file, line, role, text)
        return
    if source == "pi":
        here = str(Path(path).resolve())
        for line, role, text in pi_source.iter_messages(path):
            if text:
                yield Message(here, line, role, text)
        return
    if source == "devin":
        _, chain = devin_source.read_session(path)
        for node in chain:
            role, text = devin_source.message_text(node)
            if role and text:
                yield Message(str(path), node["row_id"], role, text)
        return
    yield from _record_messages(path, source, lines, admits, project_ids)


def _codex_history_messages(path):
    from sources import codex_history
    return codex_history.iter_messages(path)


def _record_messages(path, source, lines, admits, project_ids):
    """Claude, Kimi and Antigravity: one record per line, plus Claude's queue."""
    here = str(Path(path).resolve())
    ag_full = ag_source.full_transcript_path(path) if source == "antigravity" else None
    if ag_full is not None:
        # The full transcript beside the log decides the live history; read through it.
        rows = ag_source.live_history(path)[0]
    else:
        # An Antigravity rewind abandons earlier rows inside the same file: live rows only.
        skip = (ag_source.abandoned_line_numbers(path) if source == "antigravity" else frozenset())
        rows = _parsed(lines, path, skip, admits)
    # Text typed into Claude's queue is findable even when nothing proves the agent ever
    # received it - losing your own words because the agent missed them is the worse
    # failure. Whether a delivered copy exists is a fact about the whole file, so these
    # entries come out after the ordinary stream.
    queued, delivered = {}, {}
    for number, d in rows:
        handed_over = claude_events.delivered_text(d)
        if handed_over is not None:
            delivered[handed_over] = delivered.get(handed_over, 0) + 1
        entry = claude_events.enqueued_text(d)
        if entry is not None:
            if claude_events.is_queued_human_text(entry):
                queued.setdefault(entry, []).append(number)
            continue
        if project_ids is not None and d.get("type") == "user":
            project_ids |= project_message_ids(d)
        role, text = message_of(d)
        if text:
            yield Message(here, number, role or "", text)
    confirmed = set(claude_events.confirmed_queue_entries(queued, delivered))
    for entry, numbers in queued.items():
        for number in numbers:
            if number not in confirmed:
                yield Message(here, number, QUEUED, project_wake_words(entry).strip())


def _parsed(lines, path, skip, admits):
    """(line number, normalized record) for the lines worth parsing."""
    if lines is None:
        with transcript_io.open_text(path) as handle:
            yield from _parsed(enumerate(handle, 1), path, skip, admits)
        return
    for number, line in lines:
        if number in skip or (admits is not None and not admits(line)):
            continue
        try:
            record = normalize_record(json.loads(line))
        except Exception:
            continue
        if isinstance(record, dict):
            yield number, record


def scan(terms, stream, snippet, *, roles=None, snippets=None, limit=3, dedupe=False,
         stop_when_full=False, found=()):
    """(terms found, snippets) for one session's messages; AND is the caller's to decide.

    snippet(message, text, hits) returns the snippets one message contributes, where
    `text` is its markdown_plain.Text and `hits` the terms it holds, in query order.
    roles: only messages in these roles count (the CLI's --role), so AND holds within it.
    snippets: those the caller already holds (a title, a Project id); they count to `limit`.
    dedupe: a snippet equal to one already held is not added again.
    stop_when_full: stop reading once every term is found and `limit` snippets are held.
    found: terms the caller already matched elsewhere (a title), for stop_when_full only;
        the returned set holds the terms the messages matched.
    """
    known, found, snippets = set(found), set(), list(snippets or [])
    for message in stream:
        if roles is not None and message.role not in roles:
            continue
        text = markdown_plain.Text(message.text)
        hits = [term for term in terms if text.has(term)]
        if not hits:
            continue
        found.update(hits)
        if len(snippets) < limit:
            for item in snippet(message, text, hits):
                if len(snippets) >= limit:
                    break
                if not (dedupe and item in snippets):
                    snippets.append(item)
        if stop_when_full and len(found | known) == len(terms) and len(snippets) >= limit:
            break
    return found, snippets


def holds_any(text, terms):
    """Whether a message's text holds any term (as written or without Markdown syntax).

    For a caller narrowing which messages to hand to scan(); scan decides the rest.
    """
    hay = markdown_plain.Text(text)
    return any(hay.has(term) for term in terms)


def first_written(text, hits):
    """(text to show, index): the earliest hit as written, else the earliest without syntax."""
    written = [text.lower.find(term) for term in hits if term in text.lower]
    if written:
        return text.text, min(written)
    return text.plain, min(text.find(term)[1] for term in hits)
