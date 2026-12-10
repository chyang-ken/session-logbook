# Memoize whole-library facts on what they read

**Decision.** The list refresh and the reader no longer re-derive facts about the whole
library inside each request. Each such fact is memoized on exactly the inputs it reads, so a
repeated question is answered from memory and any change to those inputs produces a fresh
answer:

| Fact | Memo key | Where |
| --- | --- | --- |
| Parsed Claude Desktop descriptors (only the keys read) | each file's stat signature; a file modified in the last 2 s is re-read and keyed by content | `claude_desktop.descriptor_snapshot` |
| Conversation identity for every record | the records' `IDENTITY_FIELDS` (order-free) + the descriptor snapshot | `server.identity_facts` |
| One card's Desktop rewind fields | computed from the chains, without copying every card | `claude_desktop.metadata_for_session` |
| Comparison of a transcript with its project siblings | stat signatures of the file and every sibling | `claude_history.describe` |
| Parsed conversation for the reader | the file's own stat signature (siblings re-compared per request), bounded by text held | `server._cached_conversation` |

Two further costs were removed rather than memoized: a growing transcript's index entry was
deep-copied through JSON and the whole file hashed twice on every append (now the lists are
copied and the digest is extended with the bytes just read), and the reader's monospace font
was first requested when a transcript was drawn, so its arrival laid the transcript out a
second time (now preloaded).

**Rationale.** Measured on the maintainer's machine (about 10,400 records, 1,003 Desktop
descriptors holding 80 MB of JSON, project directories with up to 74 transcripts and 2.5 GB),
both pages were slow for one reason: whole-library facts recomputed per request.

- The list rebuilt every card whenever any transcript grew, which on a machine where agents
  are writing is every few seconds. A rebuild parsed all descriptors twice (1.3 s) and
  recomputed identity for every record (about 0.25 s plus descriptor parsing again).
- Opening a Session cost 2-4 s regardless of its size (a 5 KB response took 2-4.5 s): the
  descriptors were parsed twice more, identity was recomputed because its memo was keyed on
  the scan generation (which moves with every transcript append), every card was copied to
  answer for one, and `describe` rebuilt the uuid maps of every sibling - twice per open.
- The reader's live refresh polls every 3 s, and its "unchanged" answer came after all of
  that work: an open Session cost 1-3 s of server CPU per poll, and in one Python process
  that slowed every other request. This was the steady-state load behind the variance in
  every other measurement.

The generation key was the root mistake: it is correct but changes far more often than the
answer. Identity depends on nine card fields and the descriptors; nothing on a card that
moves as a transcript grows (size, times, previews) changes it. Identity is also independent
of record order (every conflict is settled before any link is followed; verified on the real
library by recomputing it in reversed and shuffled order with zero differences), so the key
ignores the order, which changes whenever a Session receives a message.

**Alternatives and why rejected.**
- *Longer time-to-live on the old memos.* Serves stale identity or rewind fields for the
  duration; the inputs are cheap to check exactly.
- *Publishing list snapshots from the background scan.* Would make list requests constant
  time, but a star, archive, note or title written by the page must be visible on the next
  poll; after the memos a rebuild costs about 0.1-0.3 s, so the extra machinery is not needed.
- *Paginating or virtualizing long transcripts (`content-visibility`).* The live reader holds
  the reading position by `scrollTop` across a redraw; placeholder sizes would move it.
- *Caching rendered Markdown in the page, or skipping sanitization of folded text.* The
  memory needed for the transcripts where it would matter (tens of MB of text), and a change
  to what is sanitized, for a second-order gain.

**Evidence.** Scripts and raw results are in the maintainer's git-ignored `_private/`
(`perf-2026-12-09/`): an isolated launcher with cloned state, a latency bench, a browser
harness that loads the real page in a same-origin frame, a differential check and a mutation
runner.

Server, staging vs this change, both on cloned state and the same live library, 8
alternating rounds 3 s apart, median / worst ms:

| Scenario | Before | After |
| --- | ---: | ---: |
| List, first page | 1,992 / 2,932 (another run: 31 / 2,976) | 24-27 / 47-381 |
| Open a small Session (5 KB) | 1,983-2,480 / 3,192 | 53-85 / 600 |
| Open a 3 MB Session | 956-1,220 / 1,626 | 23 / 207 |
| Open a 9-file conversation | 3,528-3,902 / 5,185 | 30-34 / 65 |
| Open a 1,200-turn, 320 MB Session (again) | 3,941-5,656 / 6,988 | 329-332 / 420 |
| Live poll of an open Session, unchanged | 953-3,167 / 4,444 | 21-23 / 266 |

Browser (same page, same sessions, 4 rounds, median / worst ms until the content is drawn):

| Scenario | Before | After |
| --- | ---: | ---: |
| Dashboard first load | 2,832 / 3,196 | 137 / 385 |
| Refresh button (waits for a fresh scan) | 347 / 3,192 | 465 / 503 |
| Open a small Session (overlay / full page) | 2,360 / 2,233 | 94 / 105 |
| Open a 3 MB Session (overlay / full page) | 1,185 / 1,184 | 80 / 105 |
| Open a 9-file conversation (overlay / full page) | 3,883 / 2,789 | 119 / 203 |
| Open a 1,200-turn, 320 MB Session (overlay / full page) | 9,546 / 10,676 | 3,117 / 2,987 |

Behaviour is unchanged: `/api/sessions` (10,416 records) was identical field by field between
the two builds, and 53 sampled `/conversation` responses (every source, multi-file windows,
superseded records, conversation ids, forks, rewinds, the 320 MB Session) were byte-identical,
both on a first read and when served from the new caches. Eleven deliberate breaks (the racy
guard, each memo key, the copies handed out, path order) each fail
`tests/test_library_memos.py`, run with `python3 -B`.

**What remains.** A transcript with thousands of turns still costs about 2 s to parse the
first time it is opened and about 2-3 s to draw (sanitizing and laying out ~100,000 nodes);
a live update of such a transcript redraws all of it. A manual refresh still waits for a
scan of the library (0.3-1 s, longer when a new large transcript must be read).

**Commit.** (filled in after merge)
