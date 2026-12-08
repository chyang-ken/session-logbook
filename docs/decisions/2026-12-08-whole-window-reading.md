# 2026-12-08 — A conversation saved as several files reads as one window

## Decision

A Claude conversation that the Desktop app saved as several records (rewinds, resumes, some
compactions) is read as **one window** everywhere it is read, and every downstream surface
changes with the reader:

* **One classifier.** `sources/claude_window.py` tags every row of every member record once:
  `inherited` (an earlier member already holds it — the copy a new file opens with),
  `not_carried` (an own row after the last row the next member carried over), or own. The
  browser reader, the Markdown export, the anchored export, the handoff and CLI `context` all
  display these tags; none re-derives them. A seam where two files share no row is unproven
  and marks nothing.
* **What an id means.** A conversation id *reads* the whole window: the reader stream, the
  exports (`/transcript`, `/anchored`, `/handoff`, overridable with `scope=record`) and CLI
  `context` with no cursor (`--current-record` opts out). A record id reads exactly that record,
  as before, and says which part of the window it is (`# WINDOW_PART:`). Writes (star, archive,
  note, title) and cursors (`follow`, `observe`, `--delta`) still land on the current record;
  whole-window `context` still prints `NEXT_CURSOR` / `CURSOR_SOURCE_PATH` for it.
* **One count.** "Messages from you" is the `[U#]` count — `claude_history`'s `user_turn`
  flags over own rows, the not-carried tail excluded — and it numbers the window from U1 across
  files. The header, the timeline, the directory and the numbering all use it.
* **The reader.** The current file is the bottom of one stream and opens at its latest
  message; scrolling up (or the file timeline beside it) loads the file before, one request
  each. Between files a seam card says what happened, in the app's terms and no more ("the app
  recorded a rewind"), what the next file did not carry over (folded, viewable), and that the
  copy it opened with is shown once. A repeated turn is left out only when the file that holds
  it is on screen above; otherwise it is folded with a count. An earlier record opened by its
  own id still shows exactly that record, with a way into the whole stream.
* **Downstream.** "Copy file list" gives another AI every file in order with how to read
  them; each file's own path stays copyable. The export menu chooses whole conversation or
  this file. `locate` gains a `window` manifest; `recent`, `search` and `status` gain
  `conversation_parts`. The Skill and the packaged single-skill copy say how to read a window.
* **Wording.** "Rewound from the previous record" becomes "New file · the app recorded a
  rewind". A rewind usually dropped one message, not the file before it, and the record does
  not say who acted.

## The two earlier rules this changes, and why they were made

Both rules were sound for the problem and the evidence of their day. This change keeps what
they protected and changes only the default reading.

**2026-09-19, [copied history](2026-09-19-claude-copied-history.md): "the selected file owns
its transcript; related files are evidence only, not concatenated history."** The question
then was what two overlapping Claude files *are*. The only evidence was shared UUIDs, which
prove overlap but cannot tell a continuation from a fork. Concatenating on that evidence could
turn a fork into a false continuation, import abandoned work, and let a supervisor attach an
old branch's completion to a new task. The sample was one conversation of three records. The
same day the maintainer approved "current conversation first, earlier records behind an
explicit entry".

**2026-09-20, [conversation identity](2026-09-20-conversation-identity.md): "a conversation id
resolves to its current record."** The problem then was state, not reading: a star or note
set before a rewind detached, the counter disagreed with the list, and superseded files were
offered as places to attach work. The conversation id was introduced for *writes and
follows*, both of which land on the current record, under a Skill promise that no target is
retargeted silently. Reading a whole window was not yet a need: the local library held 14
multi-record conversations of 28 records, each of two files.

**What changed.**

* Membership no longer rests on copied rows. Since 2026-09-20 it comes from the Desktop's own
  descriptors (prior ids, rewind edges), with forks kept apart and contradictions dissolving
  the group. This change only joins records that identity already grouped; shared UUIDs between
  unrelated files still join nothing.
* Windows grew. On 2026-12-08 the library held 29 multi-record conversations of 85 records; two
  spanned 8 files, one of them 36 days. Opening one showed 12 of about 960 user messages, half of them
  copies, behind a list of eight IDs all labelled "Rewound". The exports and the CLI handed the
  same small slice to other agents without saying more existed.
* The maintainer asked for the whole window to be readable and for every downstream surface
  to change with it.

**What still holds.** A record id never changes meaning. Forks stay separate. Nothing is
inferred from titles, timestamps or copied text. Not-carried rows are never mixed into the
body: they stay folded in the reader, labelled in the Markdown for people, and are named but
left out of the anchored export, the handoff and CLI `context`. Writes and cursors stay on the
current record. State is not re-keyed and the scan-cache schema does not move.

## Measurements (2026-12-08, read-only, real library)

The 29 windows, 56 seams. Real identifiers stay in the maintainer's `_private/`.

* In all 56 seams the copied rows form one block before the new file's first own row. 14 seams
  reach back past the previous file, so a copy is matched against every earlier member, not
  only the predecessor. One window re-copies 839 earlier rows in the middle of a file; row-level
  tagging hides them and the reader says so where it happens.
* Rows not carried over never reappear in a later file (0 of 56 seams).
* The last row the next file carried over equals the descriptor's `forkPoint` in 36 of 38
  rewinds; the other two differ only by metadata or attachment rows. The file rule is used
  because it covers every relation, not only rewinds.
* 52 of the 55 rewind and continuation seams drop exactly one user message, and 3 drop two.
  Of the 58 dropped messages, 35 were followed by a near copy (similarity ≥ 0.8) at the
  start of the next file: sent again, not lost.
* The one compaction seam is two parallel branches. The older file went on for 205 user turns
  after the point the newer one picked up from. It is reported as "not carried into the next
  file", never as a rewind.
* 96 copied rows differ in content from their first copy; all are `attachment` rows. A user,
  assistant or system row that differs stays visible and is reported as `content_conflict`.
* The 8-file window: 287 MB of raw files; 963 user turns once copies and not-carried rows are
  excluded; tagging in 0.75 s from the warm history index; Markdown for people 5.8 M
  characters in 1.9 s; anchored body 5.1 M characters. The web handoff (budget 100,000) keeps
  U1, compacts U850–U953, keeps U954–U963 verbatim and names U2–U849 as left out, in 3.6 s.
  Whole-window CLI `context` answers in about 11 s, most of it loading the scan cache.

## Alternatives and why rejected

* **Concatenate the raw files.** Duplicates every copied opening and imports not-carried rows
  as if they were history.
* **One page per file with better navigation, or an overview first.** Both were prototyped
  next to this design; the maintainer chose the single stream.
* **Re-key on the conversation.** Rejected on 2026-09-20 for reasons that still hold.
* **Let the browser work out the seams.** The screen and the exports would drift apart.
* **Cut at the descriptor's `forkPoint`.** Only rewinds carry one, and where it differs the
  difference is metadata.

## Evidence

* `tests/test_conversation_window.py`: classification and origins; every record exactly once;
  numbering across files; seams (dropped tail, near copy, unproven, content conflict);
  anchors that still name their file after `handoff.fit` and `--from-turn`; the exports by
  id kind and `scope`; CLI defaults, opt-outs and the cursor lines. Three deliberate breaks of
  the classifier each fail the suite.
* `tests/conversation_live_test.js`: the window stream, the seam card, the folded copy and the
  earlier file opened on its own, each as the modal and as the full page.
* Real read-back scripts and output: the maintainer's `_private/split-reading/`.

## Commit

Filled in on merge.
