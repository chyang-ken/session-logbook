# Remove the project view; cards name their project for people

- **Date:** 2026-12-20
- **Status:** accepted

## Decision

The dashboard has two views, Timeline and Status. The project view (four sections, each
split into one group per project folder) is removed, along with everything only it reached:
the group headers, "Archive all" on a group, the per-group open/closed memory and
`GET /api/session-feed?view=project` with its `project` filter. A saved `viewMode:
'projects'` opens the timeline; the old `groupOpen` / `groupClosed` UI keys are ignored.

Cards name their project with a rule written for people (`cardProjectLabel`): the folder
under home that holds the work, then the last two folders below it (`my-app · web/src`). A
worktree folds into the checkout it belongs to, including Antigravity's
`~/.gemini/antigravity/worktrees/<repo>/…`. A temporary folder is labelled `Temporary · <name>`.
The tooltip keeps the full path. `projectKey` stays only as the Files dialog's key for
gathering a folder's sibling checkouts into tabs.

## Rationale

Grouping by folder stopped describing how sessions are made. Agents now start sessions in
task folders, scratch directories and worktrees, so the groups split into many folders that
each hold one session. On the maintainer's library (conversations, suspected one-turn runs
hidden, as the view showed them):

| Range | Sessions | Project groups | Groups with ≤ 2 sessions |
|---|---|---|---|
| 7 days | 339 | 43 | 28 |
| 30 days | 833 | 67 | 46 (36 with one) |
| All history | 3,821 | 1,058 | 1,000 |

One automation workspace that gives every task its own folder contributed about 920 of the
all-history groups. The maintainer no longer used the view and found it messy. The timeline
was already the default (2026-09-13, `2026-09-13-retrieval-over-lifecycle-management.md`).

The Status view (2026-12-14) already keeps the useful part of the project view: Recent,
Starred, Dusty and Archived as sections, without the project level. Starred and archived
sessions are listed there, so removing the project view does not take them away.

On the timeline the card label was the old two-level key, which drops the repository name
for deeper folders (`packages/api`). For a worktree it appended the whole worktree path. The
new rule names the repository first. Run over the 3,209 distinct project paths in a frozen
session list, it produced 2,333 distinct labels where the old rule produced 2,845. The
difference comes from worktrees and temporary folders that now share their checkout's or
"Temporary" label.

## Alternatives and why rejected

- **Merge groups by repository root.** This gives 24 / 27 / 53 groups for 7 days / 30 days /
  all history, but one repository then held 65% of the 30-day sessions. The groups would
  still be a filing system nobody maintains.
- **Starred and Archived as options in the source dropdown.** Prototyped and rejected. The
  dropdown answers "which agent", and it began to answer "which pile" as well. The Status
  view then had to hide those options, so one control depended on another.
- **Starred and Archived as segments beside Timeline and Status.** Prototyped and rejected.
  Two segments were piles and two were layouts, and Status already contains a Starred and an
  Archived section, so the same lists had two routes. Both prototypes filled a gap that did
  not exist once Status had shipped.
- **Keep the project view as a hidden compatibility mode.** Rejected because nothing else
  calls it. No script, Skill, packaged tool or the maintainer's other tools used
  `view=project`, and keeping it would leave code to maintain behind no button.

## Evidence

- Counts and screenshots: the maintainer's private study (`_private/grouping-study-2026-12-10/`
  in the main checkout). It is not committed because it holds real session paths.
- The label table in `tests/card_project_label_test.js` (synthetic paths) is the behavioural
  contract for `cardProjectLabel`.
- `tests/test_session_feed.py` asserts each Status section's members directly. Before the
  project branch was deleted, those assertions were run against the previous `session_feed.py`
  and agreed with it.

## Commit

See the merge of this change into `staging`.
