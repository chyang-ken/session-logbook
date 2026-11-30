# 2026-11-30 — A budget-fitted handoff version, and an export menu organised by reader

## Decision

1. **One deterministic "handoff" selection, shared by every surface.** `sources/handoff.py`
   `fit(text, budget)` takes a rendered anchored transcript and, only when it exceeds the
   reader's character budget, keeps the most recent turns verbatim, reduces each earlier turn
   to what the user said (long pastes cut) plus that turn's last assistant message, and drops
   the oldest turns last -- never the first, which usually states the task. Every cut is
   named in `# HANDOFF_*` header lines. No model is called.
2. **Surfaces.** The Agent CLI exposes it as `context --handoff [--budget CHARS]`. The
   dashboard exposes it as `/api/sessions/:id/handoff?for=web|local`.
3. **The export menu is organised by who receives the session**, not by file format:
   - *For a web or phone AI*: the Markdown export when it fits the web budget, otherwise the
     handoff with `[L#]` anchors removed.
   - *For a tool on this Mac*: the anchored download, fitted to a larger budget only when
     needed.
   - *Copy full text*: the whole Markdown export, for people.
4. **Every dashboard export masks secret-shaped strings** (`sources/redact.py`). The Agent CLI
   does not.
5. **"Copy with AI summary" leaves the menu.** A model-written brief returns later as a
   separately designed, optional addition on top of the handoff.

## Rationale

### Who the exports are for

The exports exist for readers that cannot use the Agent CLI and its Skill. A local agent that
has the Skill reads the session itself and needs no export. That leaves three readers:

| Reader | What it can do | Constraint it puts on the export |
|---|---|---|
| A web or phone chat | reads only what is pasted into it | must fit a chat window; `[L#]` anchors point at files it cannot open |
| A tool on this machine without the Skill | can open the source file, does not know the format | anchors are useful; size still bounded |
| A person | reads | the whole text |

The old menu offered three formats (Markdown, Markdown with an AI brief, anchored download).
Each item's description named a format ("Line-anchored file"), so the person choosing had to
know which format suits which reader.

### Long sessions do not fit

Measured on 2026-11-30, through the web handoff, over the 80 most recently modified Claude
session files and 30 Codex rollouts on the maintainer's machine:

| Source | Sessions | Markdown export over 100,000 chars | Median Markdown export | Largest Markdown export |
|---|---:|---:|---:|---:|
| Claude | 80 | 28 | 28,365 chars | 29.8 M chars |
| Codex | 30 | 11 | 48,047 chars | 0.41 M chars |

About a third of recent sessions are therefore too long to paste into a chat as they are,
and a chat that receives too much usually drops the end, which is where the current state
lives. The two largest Claude sessions consisted mostly of pasted material: the user's own
text was about 90% of their Markdown export, against 6–30% in typical sessions. So "keep
everything the user said" alone does not bound the size, and long pastes have to be cut too.

### Why deterministic, and why this selection

- Who reads the handoff is itself a model. Summarising belongs to that reader
  (`docs/philosophy.md`, "A model-written summary is downstream of reduction"). The handoff
  only decides which text reaches it, so it works offline, costs nothing, and gives the same
  output every time.
- The session that raised long-session handoff (August–September 2026) asked for three
  things: early decisions kept with their source, recent conversation in its original words,
  and the user's decisions kept apart from the assistant's suggestions. The selection maps
  onto them directly:
  - USER text is kept and labelled as the user's.
  - ASSISTANT text is kept only as each turn's conclusion, and the header says such lines may
    not have been accepted.
  - Recent turns are kept whole.
  - Every kept item keeps its `[L#]`.
- The anchored transcript is the base, not the Markdown export, because it already names
  every user turn (`[U#]`) and every item's source line on all six sources, so one splitter
  covers them all (the turn-header shapes are shared with `slice_from_turn`).

### Results on the measured set

- Every web handoff came out under 100,000 characters (largest 97,054).
- No session fell back to truncation: all of them render `[U#]` turns.
- The slowest web handoff took 25 s, on a 30 MB Claude session. Building its Markdown export
  is most of that time.
- On the 23 MB Codex session that raised the question, the web handoff is 87,693 characters.
  It keeps U36–U48 verbatim and condenses U1–U35.

### Why masking lives in the export routes only

Whatever the dashboard exports is about to leave the machine. A local agent reading through
the CLI could open the source file anyway, and may need the exact text, so the CLI does not
mask. Masking matches on shape, so it can miss a secret that has no recognisable shape. That
limit is stated in the module docstring.

### Why the AI brief left the menu

On the resident service, which Hammerspoon launches with
`PATH=/usr/bin:/bin:/usr/sbin:/sbin`, the brief never ran. `claude` lives in `~/.local/bin`,
and the brief cache shows the last successful generation in June 2026. The failure surfaced
only as a short English toast. Making it work needs more than a path fix: the service's
minimal environment also does not see the user's Claude sign-in, and credentials are
deliberately kept out of background services' environments. That design is a separate step. The
`?brief=1` parameter of `/transcript` stays for now.

## Alternatives considered

- **Merge everything into one "copy full text" item.** Rejected after the readers were named:
  a tool on this machine benefits from anchors, and a chat cannot hold long sessions.
- **Have the dashboard call a model to summarise long sessions.** Deferred. It costs quota,
  needs a credential design for the background service, and duplicates what the receiving
  model does anyway.
- **Rolling or segmented summaries** (proposed in the August discussion). Deferred. They need
  a model in the loop. The deterministic handoff is the program half that discussion assigned
  to code ("program thin, harness thick").

## Evidence

- Measurement script output and per-session numbers: `_private/handoff-2026-11-30/` in the
  maintainer's checkout (contains real session data; not committed).
- Tests: `tests/test_handoff.py`. A deliberate removal of masking from the `/handoff` route
  fails `test_routes_mask_secrets_and_report_what_they_did`.

## First acceptance read

The August discussion proposed this acceptance test: can an agent that receives only the
handoff say what the user decided, what is done, and what is next, without mistaking a
suggestion for a decision?

One run so far. A fresh agent read only the 87,693-character web handoff of the 23 MB
session that raised the question, with no other access. It:

- listed the user's explicit decisions with their turns, and kept them apart from proposals
  that were never accepted, including the August handoff design itself, which the
  transcript marks as "not yet decided";
- named the next step the last turn proposes;
- listed which details the cuts had hidden from it.

That is one session and one reader, so it is evidence the shape works, not a measurement of
how often it does.

## Commit

Filled in on merge.
