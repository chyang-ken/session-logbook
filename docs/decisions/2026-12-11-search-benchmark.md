# Search performance benchmark: fixed queries and a kept history

Date: 2026-12-11

## Decision

Search speed is measured by one script, `scripts/search_bench.py`, with fixed queries, in
every scenario a person or an agent meets, and every run is kept:

- **Queries.** `scripts/search_bench_queries.json` holds generic queries, one for each shape the
  search paths treat differently: a common word, two words that must both appear, a rare
  word, no match at all, Chinese (a word and a phrase), a file name, part of a URL, quotes, a
  word Markdown often emphasises, and a pasted session id. It is public, so it names nothing
  private. Real phrases go in the main checkout's `_private/search-bench/queries.local.json`.
  A query is never edited, only added, so every run stays comparable with every earlier one.
- **Scenarios.**
  - Dashboard first page: what a person waits for after typing.
  - Whole-library search: all pages.
  - Agent CLI search: a fresh process, as agents run it.
  - In the page (`scripts/search_bench_browser.js`, run in the session's registered browser
    tool rather than a browser the script launches): typing to the first card, typing to the
    search finishing, and reader find on the longest conversation.
- **Comparison.** `compare` runs a baseline and a candidate build, each warm in its own
  process on its own copy of this machine's state. The queries are interleaved, so the
  machine's load (often 15-40 from other agents) falls on both alike. The first page is the
  median of five runs. A minute-long search is the best of two, and a query that looks
  slower is measured again before it counts.
- **Gate.** A candidate fails if the typical query is more than 20% slower, if one query is
  more than 50% and half a second slower, or if a hit is lost. A hit in a session that was
  being written during the run is not counted as lost. `--allow-result-changes` excuses
  gains and changed snippets, never a loss.
- **History.** Every run appends to `_private/search-bench/history.jsonl` in the main checkout,
  also when run from a worktree, and `report` prints the trend. Every deploy runs
  `live --quick` through the deploy config's new `after_deploy` hook and prints the change
  against the previous deploy.

## Rationale

Until now search was measured with throw-away scripts: each change compared itself with
whatever query list its author picked, the numbers were deleted with the scratch directory,
and nothing ran after a deploy. Three search changes on 2026-12-10/11 each measured
correctly, but nobody could answer "is search faster than last month" or "which query got
slower".

The thresholds come from what was measured on this machine on the same day:
- Two identical builds differed by up to 1.8x on a single whole-library search.
- First-page medians of five interleaved runs stayed within about 10%.

A one-sided best-of-two for long searches and a re-measure before failing keep the gate from
firing on load alone.

## Alternatives rejected

- **Benchmark in CI.** CI has no real library; the synthetic corpus is tiny, and its timings
  say nothing about a 24 GB history.
- **A browser launched by the script** (Playwright, headless Chrome). This machine's rule is
  that agents test their own pages through the session's registered browser tool and do not
  start browsers themselves. The probe is a fixed file that the tool runs; `record` keeps
  what it measured.
- **A scheduled run (launchd / cron).** A system schedule needs the maintainer's explicit go-ahead;
  every deploy already gives a natural, frequent measuring point.

## Evidence

The first runs, before today's search work (3ca78af) against after it (d299d92): see
"First results" below and the history.

## First results

Filled in from the first `compare` and browser runs.

## Commit

Filled in on merge.
