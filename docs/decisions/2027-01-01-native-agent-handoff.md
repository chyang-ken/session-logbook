# 2027-01-01 — Use native compaction evidence for Agent handoffs

## Decision

Use the latest recorded compaction on an unsliced CLI `context --handoff` when the
source supplies enough evidence. The session reader and dashboard exports keep their
existing behavior. No extra model, stored brief or change to client files is involved.

## Rationale

Fitting after rendering loses information twice. A Claude summary can be thrown out
as an intermediate item of an old turn. A Codex compaction can be reduced to a marker
before the fitter ever sees the messages inside it. Both failures occurred on long
local sessions. Choosing typed items first also avoids parsing a quoted transcript
inside a tool result as real turns.

- Claude uses its marked summary and a preserved segment verified by walking parent
  IDs from tail to head. Earlier human messages and their last replies supplement
  these records. A selected window uses the same file roles as the reader.
- Codex merges earlier original messages, readable replacement items and retained
  user messages and final replies by ID. Repeated speech on distinct turns stays
  distinct. A branch can include copies of parent prompts in its compaction. Only
  IDs backed by the selected branch are eligible there. Encrypted summaries stay
  unavailable. The result is a partial reconstruction.
- The first and latest requests, summary, recent work and evidence of failures get
  space before long earlier pastes. Long identical blocks can be referenced in the
  next prompt. Repeated results retain their own coordinates. Tool output may contain
  private material, so the normal export masker runs on automatically exposed bodies.
- Every item names its physical source. An optional `--item` selector addresses a
  nested JSON value before output clipping. Plain context and raw evidence remain
  available when excerpts are insufficient.

## Alternatives and limits

Rendering all raw logs repeats obsolete snapshots and spends the budget on event
bookkeeping. Generating a new brief would add inference and an interpretation layer.
Neither can recover opaque content. On missing or unsafe snapshots (including Codex
rollbacks, unverified Claude segments and parallel Claude windows), use the ordinary
turn-based fitter. This also applies to explicit slices, Claude side chats and reads
with the parent included. No selection rule can establish which decisions are current.

## Evidence

Run `python3 -m unittest tests.test_handoff tests.test_codex_handoff tests.test_codex_branch_sessions tests.test_conversation_window`.
The fixtures are synthetic. They exercise short confirmations, retained chains,
large loops, branch isolation, precise recovery and fallback behavior.

## Commit

See the implementation commit introducing this record.
