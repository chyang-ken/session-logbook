# Read Codex rollouts that Codex compressed to `.jsonl.zst`

- **Date:** 2026-12-20
- **Status:** accepted

## Problem

Codex compresses a rollout it has finished writing, in place:
`rollout-<date>-<id>.jsonl` becomes `rollout-<date>-<id>.jsonl.zst` in the same directory,
with the same mtime. Compressed rollouts include threads the Codex app still shows as open.
Logbook only looked for `*.jsonl`, so compressed sessions dropped off the dashboard,
out of search and out of every lookup by id. The Agent CLI found the file by name, then
refused it because it could not verify who owned it. On the maintainer's machine that was
about 8,000 of about 8,250 Codex rollouts (about 5 GB compressed, 14 GB of content).

## Decision

A compressed rollout is the same record as the plain file it was, read through
`sources/transcript_io.py`:

- **Coordinates are those of the content.** `[L#]` anchors, byte offsets, cursors and
  history-index coordinates count lines and bytes of the decompressed file, which is the
  content the plain file held. A cursor taken on `x.jsonl` before compression still
  resumes on `x.jsonl.zst` (`transcript_io.current_path`).
- **Identity comes from content.** The id is the decompressed session_meta's, exactly as
  for a plain file; the file name stays a candidate filter only.
- **Source files are never written.** Content is decompressed in memory (whole files, in a
  256 MB LRU keyed by size and mtime) or streamed for head reads. Nothing is written next
  to a source.
- **Decompression needs no dependency.** libzstd through ctypes, then
  `compression.zstd` (Python 3.14+), then the `zstandard` package, then the `zstd`
  command. With none, a compressed file is an unreadable file (an `OSError`).
- **Search.** Sidecars are built for compressed rollouts like any other. ripgrep reads
  a compressed file with `-z`, which runs the `zstd` command; the dashboard and CLI put
  it on PATH, since a background launcher may not. The raw prefilter lists compressed
  files with `-c`, never `-l`: `-l` stops at the first match, the zstd process then fails
  on a closed pipe, and ripgrep exits 2 and drops files from its listing (it listed 740
  of 1,159 matching files in one measurement). The Agent CLI now reads a *fresh*
  sidecar of a compressed rollout, read only, instead of decompressing it, and falls
  back to ripgrep only where none is fresh.
- **Heads are remembered.** Every listing reads every rollout's head (session_meta and the
  auto-review marker). For a compressed file that is a decompression of about a
  millisecond, seconds per Agent CLI run across the library. `sources/codex_heads.py`
  keeps those facts in `~/.session-logbook/codex-heads.sqlite3` per path, valid while
  size and mtime match; the stored session_meta leaves out `base_instructions` and
  `dynamic_tools`, which no reader uses.
- **The tree is walked once per change.** `transcript_io.rglob` serves both names in one
  walk and re-lists a directory only when its mtime changes, and one search resolves every
  continued session against one shared index of rollout identities
  (`codex_history.shared_metadata_index`). Both were per-history costs that grew with the
  number of rollouts.

## Consequences

- The first dashboard scan after this change reads every compressed rollout once (about
  half a minute on the maintainer's machine), and the search-text builder then indexes
  them in the background; until a rollout's sidecar exists, search reads it with ripgrep.
- Agent CLI search time is unchanged on the maintainer's library while it now covers
  about 3,700 more main sessions.
- A reader that opens the source file itself (an Agent following `[L#]`) must
  decompress it first; the digest header says so when a source is `.zst`.
