# 2026-12-10 — A Codex branch (user fork or side chat) is read as itself

Amended 2026-12-11. The first version covered side-chat exports only. The amendment and the
reason for it are recorded under "2026-12-11: one rule for both kinds of branch".

Side chats changed again on 2026-12-28: their exports also quote the parent's last exchange and
can include the parent on request, and Claude side chats follow the same rule. See
[`2026-12-28-side-chat-exports.md`](2026-12-28-side-chat-exports.md).

## Decision

**A Codex user fork and a Codex Desktop side chat are one kind of session: a branch.**
Both are a new session that Codex started from a point inside another one. Everything before
that point belongs to the parent.

`codex_history.branch_lineage` recognizes a branch. Its answer is `fork_lineage`'s, so a
sub-agent is never a branch, plus a `kind`: `side_chat` when `session_meta.attached_thread`
is true, otherwise `fork`. The difference between the two kinds is the wording, plus the side
chat's opening harness message.

`codex_history.export_scope` is the one place that separates a branch's own records from the
parent's part:

- **The reader keeps the parent's part.** The effective history (`resolve` / `load`), fork
  lineage, the branch family view and the reader's jump to the branch point are unchanged.
  The reader labels the inherited turns and opens past them.
- **Exports hold the branch's own records and point at the parent.** This covers the
  Markdown copy, the anchored download, both handoffs, and CLI `context`, `follow` and
  `observe`. The pointer is the parent's session ID plus one sentence
  (`codex_history.branch_sentence`), shared by every surface. The anchored header also lists
  the parent file and lines it left out (`# PARENT HISTORY NOT INCLUDED`). The CLI adds
  `# BRANCH_OF:` beside the unchanged `# FORKED_FROM:`.
- **Search finds a branch by its own words.** `iter_messages`, which the CLI and the
  dashboard's whole-file path use, reads the scoped history. The dashboard's fast path keeps
  only the pages whose session ID is the branch's own. Words said only before the branch
  point therefore find the parent alone. The search-text sidecars stay a superset, so their
  format is unchanged.
- **Completeness is the branch's own.** An issue that concerns only the parent's part moves
  to `parent_history.issues`, and every surface that reports completeness reads the scoped
  answer: exports, the reader (`context_complete`) and `locate`. Two conditions must both
  hold for the move. The issue must be raised on the branch's opening page, and that page's
  first ordinal must equal the recorded branch point, which proves none of the branch's own
  records are missing. A branch whose parent is not on this machine is then complete. The
  reader says the parent is not here instead of "Conversation history is incomplete".
- **A side chat's opening message is not a person's turn.** Codex writes a user-role
  harness message ("Side conversation boundary … reference context only"). It is an anchored
  `⚠ EVENT SIDE_CHAT_START` line and a Markdown `## SYSTEM` block. It is never a `[U#]`, a
  card's first message, a preview, part of the turn count, or a search hit
  (`codex._side_boundary`, as the reader already did).

## What Codex writes

Observed on Codex Desktop clients 0.173 to 0.177:

- A user fork's `session_meta` carries `forked_from_id`, `forked_from_ordinal_exclusive` and
  a `history_base` into the parent's rollout (thread ID or physical page alias, end ordinal,
  end byte). Its own file holds only records from the branch point on.
- A side chat carries exactly the same fields, plus `attached_thread: true`. Its first own
  message is the harness boundary, with
  `internal_chat_message_metadata_passthrough.turn_id = "auto-compact-1"` and
  `content_item_kinds = ["unknown"]`; its text names the parent thread ID.

## 2026-12-11: one rule for both kinds of branch

The first version treated a side chat as special and left user forks on the 2026-09-20 rule:
an export printed the inherited prefix, labelled `INHERITED` on every record. The maintainer
pointed out that the data shows no real difference between the two, so the product model
should have one concept. Splitting them would also leave the side-chat problems in place
for forks.

The 2026-12-07 fork work (branch family, the reader's jump to the branch point, the card's
parent) had already unified the two for reading. Exports, search, card previews and the
completeness flag had not been touched since 2026-09-20. This amendment brings them onto
the same rule.

The maintainer settled the remaining question. The parent's part does not go into a
branch's export. A pointer to the parent and one sentence saying so take its place.

## Rationale

Measured on one maintainer machine, which holds 11 side chats and 1 user fork:

- For the five side chats whose parent resolved, the parent's part was 413 to 2,411 records
  ahead of 53 to 1,498 lines of the side chat. `[U1]` was the parent's first message. The
  anchored download of one ran to 487 KB with 1,909 `[SOURCE …]` lines; it is now 4 KB with
  none. The web handoff of another kept the parent's first turn (the handoff never drops the
  first turn) and condensed the side chat's own questions to fit.
- For the six whose parent's page could not be verified, the export held only the side chat
  but marked it incomplete. `observe` refused it, and the boundary message was `[U1]`.
- The card of every side chat showed the boundary text as its first message.

Codex's own boundary tells the model the inherited part is reference only and "not your
current task". A copy or handoff that leads with it misleads the next reader the same way.
For a user fork, the inherited part is the parent's work up to the moment of forking. It
belongs to the parent. Reading it twice, once in the parent and once in every fork, is what
the pointer avoids.

## Alternatives & why rejected

1. **Keep the parent's part in exports and label it (the 2026-09-20 rule).** That is what
   produced the copies above. A label does not stop a handoff from spending its budget on
   the parent.
2. **Include a condensed parent (for example its last exchange before the branch).** Partial
   parent context reads as complete and becomes a second account of what the parent said. The
   parent is one ID away; the pointer names it.
3. **Change `resolve()` so a branch's history never contains the parent's part.** That would
   break the reader's branch navigation and family tree. It would also change fingerprints,
   the history index and the cached lineage fields, all for surfaces that only need a view of
   the same history.
4. **Treat side chats specially and leave forks alone (the first version).** The data gives no
   reason to. A second concept that differs only in the wording of one line is a cost to every
   reader of the code and of the product.

## Not changed here

- Claude Code and Pi have their own fork mechanics (copied records in a new file; branches
  inside one file). They are outside this record.
- `[U#]` on branches now starts at the person's first message in the branch. `[L#]` anchors
  do not move. The card metadata schema was bumped for the side chat's first message and
  turn count (`CACHE_SCHEMA_VERSION` 21). Without the boundary, a side chat's first question
  usually starts past the card's 64 KB head, which held only Codex's opening instructions. So
  when the head holds no user message, the card reads on for the first one, up to 1 MB in
  (`CACHE_SCHEMA_VERSION` 22). On one library of 335 Codex rollouts this changed 113 cards,
  and nothing else. 38 had shown no first message and 75 had shown a later one; each now
  shows a record that comes earlier in the file. The scan took the same time (1.3 s).

## Evidence

- `tests/test_codex_branch_sessions.py` covers a synthetic parent with a side chat and a user
  fork. It runs every export surface with the history index off and on and asserts that the
  index path ran. It also covers the reader, card previews, search, an unreachable parent, an
  unproven start, a paged branch, and sessions that are not branches.
- `tests/test_search_contract.py` adds a trunk with a fork and a side chat. The fast,
  whole-file and raw-prefilter paths agree on every row.
- A deliberate break of each piece is caught (run with `python3 -B`).
- A differential check against staging was run on the maintainer's real library. It covered
  ten export surfaces on non-branch Sessions: a sub-agent, two multi-page and two single-file
  Sessions. Output was byte-identical with the history index off and with a warm index.
  Before and after tables for the branches are kept in the main checkout's `_private/`,
  because they contain real Session data.
