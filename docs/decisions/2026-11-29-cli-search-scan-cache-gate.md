# Agent CLI search decides --project / --since from the dashboard's scan cache

## Decision

`session_logbook_cli.search_sessions` changes how much it reads, not what it matches:

1. **Scan-cache gate.** Before ripgrep runs, a file whose dashboard scan-cache entry is
   current (same mtime and size, the dashboard's own rule) and fails `--project` /
   `--since` is dropped. Only Claude, Codex and Pi entries are used this way. Kimi takes its
   folder from a separate `state.json`, and Antigravity and Devin entries are stamped by
   fingerprints, so those three are always read.
2. **Metadata reuse.** For a Claude or Pi file that passes, the current entry replaces
   `extract_metadata`. Codex is still extracted, because its title can come from the
   separate session roster.
3. **Cache loaded first.** The cache is loaded at the start of a search rather than at the
   first hit's conversation lookup. The CLI never writes it.
4. **Line prefilter.** A raw line holding none of the term forms the dashboard matcher uses
   (`server._raw_forms`, lowercased) is not parsed. A form with no case, such as CJK, is
   matched without lowercasing the line, except U+0307, which U+0130 lowercases into.
5. **One conversation-identity snapshot per search**, and one `path.resolve()` per file.

## Rationale

Measured on the maintainer's library (about 9,600 session files, 15 GB of Claude
transcripts). A three-word `--role user --project --since` query took 192 s; under cProfile
it took 226 s:

- 173 s: `session_metadata` on the 5,816 files the raw prefilter admitted. The project and
  date filters ran only after each file's full extraction.
- About 40 s: JSON-parsing all 670k lines of the matching files.
- About 8 s: conversation identity, recomputed whenever the server's 5 s memo expired.

The scan cache already holds the same `extract_metadata` output. Over the real library,
9,388 cache-covered files showed 0 differing fields against a fresh extraction, comparing
every key for all four mtime-stamped sources.

**Loading the cache first changes one answer, on purpose.** A Claude project path is picked
using the cwd history kept in the scan cache. In the old CLI, a file read before the first
hit had no history and got one answer; a file read after it got the dashboard's answer.
Across 8,278 Claude files, 1,807 (22%) had different answers. Typically one is a worktree
root and the other a subdirectory the session moved into. Which answer a file got depended
on read order, so `--project` could include or exclude it by chance. The new CLI always uses
the dashboard's answer.

## Alternatives & why rejected

- **Skip a file on `st_mtime < since`.** Nothing guarantees that a file's activity time is
  no later than its mtime, so this could drop a result.
- **Search-text sidecars as the file prefilter** (what the dashboard does). The CLI also
  matches path, slug, title and Project-id metadata, and the sidecars do not hold those, so
  they would drop `--role any` results unless each is admitted separately first. This is
  the next step: the broader queries below spend most of their time reading files whose raw
  bytes contain the words, mostly in tool output.
- **Reuse the cached Codex and Kimi metadata too.** Both depend on files outside the
  stamped transcript, the Codex roster and the Kimi `state.json`.

## Evidence

The old (`736107b`) and new builds ran side by side, then the new one alone. Raw outputs are
in the maintainer's `_private/perf/`, because they contain real session data.

| Query | Old | New | Output |
|---|---|---|---|
| 3 CJK words, user, project, since 11 days | 192 s | 17.8 s | byte-identical |
| 2 CJK words, user, project, since 5 weeks | 302 s | 39.8 s | same 100 hits; 2 differ in time/size only (written during the old run) |
| 2 ASCII words, any role, since 5 weeks | 207 s | 35.8 s | byte-identical |
| 2 CJK words, assistant, one source, project | 194 s | 2.0 s | byte-identical |
| ASCII + CJK, no filters | 135 s | 44.5 s | one `project_path` differs, the read-order case above |

The three slower queries still read 932-2,164 files totalling 4.6-6.5 GB.
`scripts/search_compare.py` drives the dashboard's `server.search_sessions`, not the CLI, so this
side-by-side run stands in for it.

`tests/test_logbook_search_speed.py` shows each shortcut ran and that results equal the
shortcut-free path. Eight deliberate breaks each fail a test: gate off, no stamp check, Kimi
gated, Codex metadata reused, U+0307 rule removed, line prefilter off, no snapshot, and the
cache not loaded from disk.

## Commit

Implemented on `claude/logbook-search-speed` (PR #72); this record is part of that PR.
