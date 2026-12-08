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
  and marks nothing. When the next file had already started before the older file's tail was
  written, the two ran side by side: the tail stays own and the seam says `parallel`.
* **What an id means.** A conversation id that names no record *reads* the whole window: the
  reader stream, the exports (`/transcript`, `/anchored`, `/handoff`, overridable with
  `scope=record`) and CLI `context` with no cursor (`--current-record` opts out). Any member id
  reads it on request (`scope=window`, `context --whole-conversation`). A record id reads exactly
  that record, as before, and says which part of the window it is (`# WINDOW_PART:`). A
  conversation linked by compaction alone takes its first record's id as its conversation id;
  that id keeps naming the record, so the whole window is reached explicitly or from the
  current record. Writes (star, archive,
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

The maintainer approved recording the principle behind this in the project's charter: it is
recorded as "Two units: the record holds the evidence, the conversation is what is read" in
[`../philosophy.md`](../philosophy.md).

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

The shipped classifier, run over all 29 windows (85 files, 56 seams, 5,217 user turns). Real
identifiers stay in the maintainer's `_private/`.

* All 56 seams are proven: the next file always shares rows with the one before. A raw scan
  found the copied rows in one block before the new file's first own row in all 56. In 14 the
  copy reaches back past the previous file, so a copy is matched against every earlier member,
  not only the predecessor.
* Rows not carried over never reappear in a later file (0 of 56 seams).
* 55 seams leave something behind: 52 drop exactly one user message, 3 drop two. In 31 of
  them the dropped message was sent again almost unchanged (similarity ≥ 0.8) at the start of
  the next file.
* The last row the next file carried over equals the descriptor's `forkPoint` in 36 of 38
  rewinds; the other two differ only by metadata or attachment rows. The file rule is used
  because it covers every relation, not only rewinds.
* One seam, after a compaction, is two branches that ran side by side: the older file went on
  for 162 user turns after the newer one had started. They stay visible and count; the seam
  says the files ran side by side. Reading it as a dropped tail would have folded 162 real turns
  away.
* 96 copied rows differ in content from their first copy, all `attachment` rows, which are not
  shown as messages. No user, assistant or system row differs (0 `content_conflict` issues).
* One file repeats 839 rows of the file before it in the middle of its own history; they are
  duplicates within that file, which the existing reader already shows once, so none reaches
  the window (0 late repeats).
* The 8-file window: 287 MB of raw files; 963 user turns once copies and not-carried rows are
  excluded. Tagging takes 0.8 s the first time (loading the files' rows from the history
  index) and 0.11 s to rebuild after the live file grows; it keeps only per-row roles and a few
  rows per file, and the cache holds one window per conversation. Markdown for people is 5.8 M
  characters (1.9 s), the anchored body 5.1 M. The web handoff (budget 100,000, no local paths)
  keeps U1, compacts U850-U953, keeps U954-U963 verbatim and names U2-U849 as left out. Over
  HTTP the whole-window exports take about 3.5-8.5 s, and the reader says it is preparing.
  Whole-window CLI `context` answers in about 11 s, most of it loading the scan cache.
* The reader with six of the eight files loaded: a live update of the current file redraws in
  about 40 ms (redrawing everything took about 1.1 s), keeping what the reader opened and where
  it was.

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
