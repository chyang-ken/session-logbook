# Decision Log

Design decisions that rest on an experiment, a comparison, or a measurement are
recorded here as `YYYY-MM-DD-<topic>.md`, so the *why* survives long after the diff.

Each entry should capture:

- **Decision** — what was settled.
- **Rationale** — the philosophical fork and the key data behind the call.
- **Alternatives & why rejected** — often harder to reconstruct later than the decision itself.
- **Evidence** — links to the script / raw output / report that backs it (keep these reproducible).
- **Commit** — the implementing commit hash, filled in once done.

When a decision is backed by an experiment, reference it from the commit message:
`Decision: docs/decisions/<file>`.

> This log starts fresh with the open-source release. The pre-release design
> rationale lives in [`../philosophy.md`](../philosophy.md) and
> [`../design-system.md`](../design-system.md).

## Index

Newest first. Filenames are the stable reference; this list exists so a reader who has
never seen the work can tell which record answers their question.

### Session identity — what counts as one conversation, and what counts as one turn

- [`2026-12-28-side-chat-exports.md`](2026-12-28-side-chat-exports.md) — Claude and Codex side
  chats export their own part, a pointer to the parent and the parent's last exchange; how a
  Claude side chat's branch point is proven; why a local export is saved here and its path copied.
- [`2026-12-10-codex-side-chat-export.md`](2026-12-10-codex-side-chat-export.md) — a Codex
  user fork and side chat are one kind of branch session; what precedes the branch point is
  the parent's. The reader shows it; exports, search, cards and completeness use the branch's
  own records and point at the parent. A side chat's opening harness message is not a turn.
- [`2026-12-08-whole-window-reading.md`](2026-12-08-whole-window-reading.md) — a conversation
  saved as several files reads as one window in the reader, the exports, the handoff and CLI
  `context`; one classifier tags each row as copied, not carried over, or own. Records why the
  2026-09-19 and 2026-09-20 rules were made and what this keeps of them.
- [`2026-10-05-claude-project-threads.md`](2026-10-05-claude-project-threads.md) — a Claude
  Project worker shows the person's words without the wake envelope everywhere they are
  shown; a coordinator's relayed note is a teammate event, not a human turn, and a worker it
  checked in on is not a one-shot run. Builds on the human-turn rule below.

The nine below were written over two days by parallel branches and are best read together.

- [`2026-09-21-compaction-summary-and-record-level-previews.md`](2026-09-21-compaction-summary-and-record-level-previews.md)
  — the client's compaction summary is not something the person said; previews and search
  ask the record, not the text.
- [`2026-09-20-claude-human-turn-rule.md`](2026-09-20-claude-human-turn-rule.md) — one rule
  answers "did a person say this?" for the reader, the card count and `[U#]`.
- [`2026-09-20-claude-event-records.md`](2026-09-20-claude-event-records.md) — the three
  Claude records that are events, not speech, and how each is shown without being counted.
- [`2026-09-20-conversation-identity.md`](2026-09-20-conversation-identity.md) — a record is
  one transcript and keeps its id forever; a conversation is the ordered set of records a
  rewind, resume or cross-file compaction produced. Identity is additive.
- [`2026-09-20-codex-subagent-completeness.md`](2026-09-20-codex-subagent-completeness.md) —
  a thread Codex spawned owns its whole record; its parent is lineage, not a missing prefix.
- [`2026-09-20-antigravity-rewind-history.md`](2026-09-20-antigravity-rewind-history.md) — an
  Antigravity rewind never leaves the file; which rows are live, and how the abandoned ones
  stay reachable.
- [`2026-09-20-antigravity-anchored-and-cli.md`](2026-09-20-antigravity-anchored-and-cli.md)
  — the same live history in the anchored export and the Agent CLI.
- [`2026-09-20-claude-follow-delta.md`](2026-09-20-claude-follow-delta.md) — why an opt-in
  delta follow, and why plain `follow` still returns the whole branch.
- [`2026-09-19-claude-copied-history.md`](2026-09-19-claude-copied-history.md) — shared
  history is evidence, never grounds to resolve a Session to a different id.

### Retrieval, sources and scope

- [`2027-01-01-native-agent-handoff.md`](2027-01-01-native-agent-handoff.md) — use client
  compaction evidence for local Agent handoffs, with nested recovery and turn fallback.
- [`2026-12-21-devin-dashboard-only.md`](2026-12-21-devin-dashboard-only.md) — Devin Local
  stays readable on the dashboard for people, and the Agent CLI and Skill stop reaching it:
  no source choice, no discovery, ordinary not-found for its ids.
- [`2026-12-20-remove-project-view.md`](2026-12-20-remove-project-view.md) — the project
  view is removed (most folder groups held one or two sessions); Status keeps its sections,
  and cards name their project for people (`my-app · web/src`, worktrees folded in).
- [`2026-12-10-long-conversation-reader.md`](2026-12-10-long-conversation-reader.md) — the
  reader draws folded text when it opens, skips laying out off-screen blocks of a very long
  conversation, and redraws a live one only from the first block that changed.
- [`2026-12-09-library-memos.md`](2026-12-09-library-memos.md) — the list and the reader
  memoize whole-library facts (Desktop descriptors, conversation identity, sibling
  comparison, parsed conversations) on exactly what they read, not on the scan generation.

- [Incremental Claude list scans](2026-12-07-incremental-claude-list-scan.md) retain
  complete-line facts and bound transcript reads on ordinary appends to large sessions.

- [`2026-11-30-handoff-version.md`](2026-11-30-handoff-version.md) — a session handed to a
  reader without the Agent CLI is fitted to that reader's budget without a model (recent turns
  verbatim, earlier turns condensed, every cut named); the export menu is organised by reader.
- [`2026-12-11-one-search-engine.md`](2026-12-11-one-search-engine.md) — search has one
  engine: one rule for what a message is, one matcher; the dashboard and the Agent CLI only
  choose files and lines, the same way. Lists the session-level rules that still differ.
- [`2026-12-11-search-benchmark.md`](2026-12-11-search-benchmark.md) — search speed is measured
  by `scripts/search_bench.py` with fixed queries in every scenario (first page, whole library,
  Agent CLI, in the page), gated before merge and recorded after every deploy.
- [`2026-12-10-search-ignores-markdown.md`](2026-12-10-search-ignores-markdown.md) — search
  matches message text as written or without its Markdown syntax; prefilters admit a
  Markdown-split term through a gap pattern, so the sidecars did not need a rebuild.
- [`2026-11-29-cli-search-scan-cache-gate.md`](2026-11-29-cli-search-scan-cache-gate.md)
  — the Agent CLI's `search` applies `--project` / `--since` from the dashboard's scan cache before reading;
  a Claude project path is now always the dashboard's, no longer dependent on read order.
- [`2026-10-11-shared-claude-message-reader.md`](2026-10-11-shared-claude-message-reader.md)
  — browser, Markdown and CLI/Skill share message interpretation and receipt pairing; only presentation remains separate.

- [`2026-10-11-search-text-sidecars.md`](2026-10-11-search-text-sidecars.md)
  — search prefilters per-session text sidecars instead of reading the whole library.
- [`2026-10-11-rare-phrase-search-latency.md`](2026-10-11-rare-phrase-search-latency.md)
  — search does not wait behind a list refresh, and skips long non-message Codex lines.
- [`2026-09-19-search-matching-lines.md`](2026-09-19-search-matching-lines.md)
- [`2026-09-17-continuation-integration.md`](2026-09-17-continuation-integration.md)
- [`2026-09-15-runtime-observation.md`](2026-09-15-runtime-observation.md)
- [`2026-09-13-retrieval-over-lifecycle-management.md`](2026-09-13-retrieval-over-lifecycle-management.md)
- [`2026-09-08-devin-local.md`](2026-09-08-devin-local.md)
- [`2026-09-05-project-path-anchor-fix.md`](2026-09-05-project-path-anchor-fix.md)
- [`2026-08-26-agent-action-index-reduction.md`](2026-08-26-agent-action-index-reduction.md)
