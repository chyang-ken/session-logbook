# One search engine for every surface

- **Date:** 2026-12-11
- **Status:** accepted

## Decision

Search has one engine, `sources/search_engine.py`. It owns the two things that decide
whether a session matches:

- **What a message is.** `messages(path, source)` yields every message search can match,
  for every source, as `Message(path, line, role, text)`. Claude records keep the queue
  rule and Project ids, Antigravity keeps its live history, Codex reads its history pages,
  Pi its branch, Devin its chain. Per record, `search_text.message_of` decides, and the
  search-text sidecars use the same function.
- **Whether it holds a term.** `scan(terms, messages, formatter)` matches through
  `markdown_plain` and collects snippets through a formatter the surface passes.

A surface only chooses which files and lines to read and how to show a hit. The dashboard
and the Agent CLI choose them the same way, through the same file prefilter (the CLI uses
the raw-file one and writes nothing) and the same ripgrep line stream
(`server._line_entries`, `server._search_by_matching_lines`).

`tests/test_search_engine_entry_point.py` fails if anything outside the engine matches
message text, decides what a record's message is, or defines a source-level `search()`.
`tests/test_search_contract.py` runs every query of its table through the CLI as well and
requires the same sessions as the dashboard.

## Rationale

The maintainer asked why search could be fast in one place and slow in another: pasting
a session id into the Agent CLI fell back to a slow per-line check that the dashboard
never used. The answer was that search had been written five times. The dashboard had a
generic matcher and a Codex matcher, Pi and Devin each had their own `search()`, and the
CLI had its own extraction and matching loop. The inventory:

| Concern | Separate implementations before |
|---|---|
| Query parsing | 3 |
| File selection | 2 |
| Line selection | 2 |
| Per-record message extraction | 5 |
| Snippet cutting | 6 |

Each copy decided on its own what a message is, how a term matches and when to stop. A fix
landed in the copy that was being looked at. The Markdown change (2026-12-10) had to be
applied five times, and the CLI's line test then needed its own speed work because it
was the only copy reading every line in Python.

**Unify behaviour first, move code last.** The engine was introduced with every
surface's output kept byte-identical (the benchmark diffs every snippet of every fixed
query). Only then did the CLI move onto the dashboard's line selection. A difference
between surfaces is now a named option of the engine or of a formatter, not an accident
of which copy you hit.

## Differences that remain, on purpose for now

These are session-level rules where the two surfaces still answer differently. Each is a
visible choice, left for the maintainer to decide rather than converged silently:

1. **Session id.** On the dashboard, a term found in the session id returns the session
   even when other terms are missing. In the CLI the id is one more metadata field that
   counts towards AND. Both now keep a file whose id, file name or title holds a term
   before the content prefilter can skip it (`server._named_by_terms`). The CLI used to
   skip such a file, so a pasted id could miss a session whose text never repeats it.
2. **Metadata fields.** The CLI also counts the slug, project path and file path towards
   AND; the dashboard counts only the title and the id.
3. **Snippet shape.** The dashboard keeps per-source labels and windows (`_dashboard_snippet`):
   60 characters each side for Claude, Kimi, Antigravity and Codex, a raw slice per term for
   Pi, 320 characters for Devin. The CLI uses one window (90 before, 260 after) for all.

One difference was removed: text typed into Claude's queue. The CLI, and the reader,
use it only while no delivered copy of it exists; once it is delivered, the delivered
record is what counts. The dashboard instead counted the first term it found in queued text
towards AND straight away, whatever the delivered copy turned out to be. Both surfaces now
follow the CLI and the reader. This changes results both ways:

- **Gained:** a session whose queued text holds two terms is found. Before, the dashboard
  counted only the first one.
- **Lost:** a session whose only copy of a term was in queued text whose delivered copy
  is not speech. On this library that was 2,541 deliveries marked `origin.kind: peer`,
  sub-agent hand-backs and teammate messages, which the reader does not show as anyone's
  turn. The merge gate's one lost session (`deploy staging`) is of this kind: the second
  word appeared only in a sub-agent's report.

The same library scan found 44 deliveries from older clients (2.1.10 to 2.1.29) with
`commandMode: prompt` and no `origin` at all, almost certainly a person's words typed
while the agent was busy. `normalize_record` does not treat them as human, so the reader
hides them too, and the CLI never found them. They belong in the human-turn rule, where
the reader, the counts and search get them together; that is a separate change.

## Alternatives rejected

- **Move the code first, then fix behaviour.** A large move hides behaviour changes in the
  diff. Keeping results byte-identical while unifying made every step checkable.
- **Make the CLI call the dashboard's whole `search_sessions_page`.** The CLI has filters
  (role, source, project, since, sub-agents) and a metadata AND the dashboard does not.
  Sharing the engine and the line selection gives one behaviour without forcing one API.
- **Keep the CLI's per-file Markdown split check (`split_pattern`).** It existed only
  because the CLI read every line in Python. With the shared ripgrep stream it has no job.

## Evidence

- `scripts/search_bench.py compare --baseline origin/staging` (22c3c46), both changes, run
  on a copy of the maintainer's library (about 25 minutes, machine load around 20):
  - Dashboard first page: typical ratio 0.99x. Whole library: 1.01x.
  - Agent CLI: typical ratio 0.83x. Two words 136 s to 71 s, a rare word 48 s to 22 s, a
    Chinese phrase 58 s to 40 s. These times are inflated by the load; the ratios hold.
  - Results: every fixed query returned the same sessions and snippets on the dashboard and
    in the CLI, except `deploy staging` on the dashboard: 81 to 85 sessions, 5 gained and 1
    lost, all explained by the queue rule above. The gate exits 1 on any loss by design;
    this one is the declared change.
  - Raw run: the main checkout's `_private/search-bench/runs/20261211T093715-compare.json`.
- A separate old-versus-new CLI comparison covered `--role`, `--source` for every client,
  `--project`, `--since`, `--include-subagents`, pasted session ids (Claude, Codex, full
  and short) and a two-word query from a Codex continuation: 23 cases, every session and
  every snippet identical.
- After the pasted-id fix, a CLI-only gate on the final commit: typical ratio 0.78x (two
  words 130 s to 62 s, a rare word 45 s to 21 s), results identical for every query.
- `tests/test_search_contract.py`: fast, whole-file and raw-prefilter paths agree.
- `tests/test_logbook_search_speed.py`: the CLI reads through the line stream, and its
  answer equals the whole-file answer.
