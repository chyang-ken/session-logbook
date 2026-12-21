# Devin Local is a dashboard-only source

**Date:** 2026-12-21

## Decision

Devin Local sessions stay visible to people in the dashboard and leave the Agent-facing
surface entirely. The dashboard keeps listing, searching, reading and exporting them exactly
as before. The Agent CLI (`session_logbook_cli.py`) and every Skill built on it treat the
source as if it did not exist:

- `SUPPORTED_SOURCES` no longer contains it, so `--source` does not offer it and an attempt
  to pass it fails as an ordinary invalid choice.
- Discovery never yields its sessions: `iter_session_paths` does not enumerate them, so
  `search`, `recent` and UUID lookup cannot return one, and `detect_source` does not
  recognise its source references.
- Ids are looked up through `_find_record`, a wrapper of the dashboard's shared index
  (`server._find_jsonl`, which also resolves conversation ids and title overrides). It never
  passes a `devin:<id>` on, so the CLI never opens the database and none of its failures can
  surface, and it discards any other hit that resolves into the source. A `devin:<id>` target
  gets, word for word, the answer an unknown search term gets (`no session matches ...`),
  without a search, so it is never resolved to a session that merely quotes the string.
- `detect_source` refuses anything under the source's data root, wherever that root is
  configured, so a database placed inside another source's root is not taken for a
  transcript of that source.
- No help text, error message, Skill description or packaged Skill text names the source.
  `locate`, `context`, `follow`, `status`, `observe` and `evidence` all resolve through the
  same gate, so none of them can render or describe such a session.

## Rationale

The maintainer wants Agents that use Session Logbook to work only with the other sources,
while people keep reading Devin Local sessions on the dashboard. "Hidden from Agents" is
judged from a consumer's point of view: what an Agent sees while using the Skill and the CLI.
Reading the repository's code is out of scope, so the adapter (`sources/devin.py`) and the
dashboard path stay as they were.

## Alternatives and why rejected

- **A configuration switch.** One more setting for a single local decision, and a default
  that would have to be chosen for everyone anyway. Rejected; the CLI simply does not carry
  the source.
- **Removing the adapter.** Would also take the sessions off the dashboard, which is the
  part that must stay.
- **Filtering only the output.** A filter on results leaves help text, `--source` choices and
  error messages naming the source, and a single missed command would leak it. Gating at the
  CLI's two entry points (enumeration and target resolution) covers every command at once.

## Review follow-up (same day)

An independent review (another model family, given the goal and the diff only) reproduced
three ways the first version still showed the source: a `devin:` id answered `no session owns`
where any other unknown prefix answered `no session matches`; the shared lookup opened the
database for such an id, so a broken database surfaced its own error and a stored title for
one of its sessions broke an ordinary search; and with the data root configured inside the
Claude projects directory, the database file was read as a Claude transcript by `evidence`.
All three are fixed as above, each with a test that fails on the first version. A fourth
observation, that `--cursor-source-path` reports differently for an existing and a missing
file, holds for any file on disk and names no source, so it is left as is.

## Evidence

- `tests/test_devin_source.py`: `test_agent_cli_never_reaches_this_source`,
  `test_agent_cli_help_and_errors_never_name_this_source` (every subcommand's help, the
  `--source devin` refusal, `locate` by id and by source reference),
  `test_its_ids_get_word_for_word_the_unknown_target_answer`,
  `test_a_broken_database_is_never_opened_by_the_cli`,
  `test_data_root_inside_another_sources_root_is_still_unreachable` and
  `test_dashboard_still_lists_and_reads_this_source`, plus the existing HTTP reader tests.
- `tests/test_search_contract.py`: the CLI answers every query in the contract table with
  the dashboard's sessions minus Devin Local's, and the dashboard still finds the Devin row.
- `tests/test_turn_slice.py`: turn slicing for Devin Local is exercised through its adapter,
  the renderer the dashboard's anchored export uses.
