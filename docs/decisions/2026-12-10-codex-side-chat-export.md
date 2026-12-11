# 2026-12-10 — A Codex side chat exports as itself

## Decision

A Codex Desktop **side chat** is recognized by one native marker,
`session_meta.attached_thread: true`, in `codex_history.side_chat_lineage`. Its lineage is
unchanged: it is still reported through `fork_lineage` / `forked_from`, and its effective
history (`resolve` / `load`) still starts with the parent's prefix, which the reader uses to
show the shared context and jump past it.

What changes is what an **export** presents. `codex_history.export_scope` is the one place
that narrows a history for export. For a side chat it keeps only the segments that belong
to the side chat's own session ID and names the parent instead. Every export goes through it:
the Markdown copy, the anchored download, both handoffs, and the Agent CLI's `context`,
`follow` and `observe`. For every other Session it returns the history unchanged.

- **The parent's prefix is left out, and named.** Each header says whose side chat this is and
  where it branched. The anchored header lists the parent file and line range it left out
  (`# PARENT HISTORY NOT INCLUDED`). The CLI adds `# SIDE_CHAT_OF:` beside the existing
  `# FORKED_FROM:`. The Markdown copy says the same in a sentence.
- **Codex's opening message is an event.** The harness writes a user-role message
  ("Side conversation boundary. Everything before this boundary is inherited history...
  reference context only"). `codex._side_boundary` already recognized it for the reader,
  which shows it as a system row. The exports now agree: an anchored `⚠ EVENT SIDE_CHAT_START`
  line keeping its `[L#]`, a short `## SYSTEM` block in Markdown, never a `[U#]` or `## USER`.
- **Completeness is judged on what is printed.** If the parent prefix cannot be found or
  verified on this machine, that issue concerns only records the export leaves out. It moves
  to `parent_history.issues` and the header shows it (`# PARENT HISTORY NOT FOUND HERE`). The
  side chat then exports complete. Two conditions must both hold. The issue must be raised on
  the side chat's opening page. That page's first ordinal must equal the recorded branch point,
  which proves none of the side chat's own records are missing. Otherwise the issue stays,
  and the export stays incomplete.

## What Codex writes

Observed on Codex Desktop clients 0.173 to 0.177:

- `session_meta` carries `forked_from_id`, `forked_from_ordinal_exclusive`, a `history_base`
  into the parent's rollout file (thread ID or physical page alias, end ordinal, end byte), and
  `attached_thread: true`. A plain user fork carries the same fork fields without
  `attached_thread`, and has no boundary message.
- The side chat's own ordinals continue from the branch point. The parent's records are not
  copied into the side chat's file.
- The first own message is the harness boundary, with
  `internal_chat_message_metadata_passthrough.turn_id = "auto-compact-1"` and
  `content_item_kinds = ["unknown"]`. Its text names the parent thread ID.

## Rationale

Before this change a side chat was read exactly like a user fork. Every export walked the
parent's prefix first. Because that made the history two files, it also printed a
`[SOURCE …]` line before every record, including records that render nothing. Measured on all
11 side chats on one maintainer machine:

- For the five whose parent resolved, the parent's prefix was 413 to 2,411 records ahead of a
  side chat of 53 to 1,498 lines. `[U1]` was the parent's first message. The anchored download
  of one ran to 487 KB with 1,909 `[SOURCE …]` lines; it is now 4 KB with none. The web
  handoff of another kept the parent's first turn (the handoff never drops the first turn) and
  condensed the side chat's own questions to fit.
- For the six whose parent's page could not be verified, the export held only the side chat
  but marked it incomplete, made `observe` refuse it, and made the boundary message `[U1]`.

Codex's own boundary tells the model the prefix is reference only and "not your current
task". A copy or a handoff that leads with it misleads the next reader the same way. A side
chat is also opened mostly for a quick question beside a long thread, so the prefix is usually
most of the text.

## Alternatives & why rejected

1. **Keep the prefix and label it (the user-fork behaviour).** It was already labelled
   `INHERITED` record by record, and that is what produced the copies above. A label does not
   stop a handoff from spending its budget on the parent.
2. **Include a condensed parent (for example its last exchange before the branch).** Partial
   parent context reads as complete and becomes a second account of what the parent said. The
   parent is one command away (`context <parent>`), and the header names it.
3. **Change `resolve()` so a side chat's history never contains the prefix.** That would break
   the reader's fork navigation and family tree. It would also change fingerprints, the history
   index and cached card fields, forcing a cold rescan, for something only exports need.
4. **Make it a toggle.** No reader has asked for the prefix in an export. A switch would add a
   mode to every export route and CLI command.

## Not changed here

- The reader, cards and search still see the full effective history. A card's first-message
  preview can still show the boundary text, and a search for words only in the parent can
  still list the side chat. Both are tracked as follow-ups; neither is an export.
- `locate` and the reader's `context_complete` still describe the full effective history,
  prefix included. For a side chat whose parent cannot be found here they say incomplete,
  while the exports say complete about what they print. Both statements are true of what
  each one covers; aligning the wording is a follow-up.
- `[U#]` on side chats now starts at the person's first side-chat message. `[L#]` anchors do
  not move. No cached value changes, so no schema version is bumped.

## Evidence

- `tests/test_codex_side_chat.py` is a synthetic parent, side chat, user fork and paged side
  chat. It runs every export surface with the history index off and on, and asserts that the
  index path really ran. A deliberate break of each piece is caught: the scope, the anchored
  and Markdown boundary rows, the issue move, the start proof, the CLI cursor branch, the CLI
  load branch, `observe` and the digest header lines.
- Differential check against `origin/staging`, run on the maintainer's real library. It covered
  ten surfaces (Markdown, anchored, handoff web/local, CLI `context`, `--handoff`,
  `--last-turns`, `follow`, `observe`, `evidence`) on six non-side-chat Sessions: a plain user
  fork, a sub-agent thread, two multi-page Sessions and two single-file Sessions. Both builds
  were byte-identical, with the history index off and with a warm index. Before and after
  tables for the 11 side chats are kept in the main checkout's `_private/`, because they
  contain real Session data.

## Commit

Filled in on merge.
