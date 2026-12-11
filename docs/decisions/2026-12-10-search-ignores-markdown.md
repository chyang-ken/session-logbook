# Search ignores Markdown syntax

Date: 2026-12-10

## Decision

Full-text search compares a term with each message twice: as written, and with its
Markdown syntax removed (`sources/markdown_plain.py` `plain`). A hit on either counts.
`plain` removes the characters `* _ ~ ``, the `[` / `![` and `](target)` of links and
images (keeping their text), and heading, quote and list markers at the start of a line.
The query is never altered.

Every prefilter searches with a pattern that admits the term with removable syntax
between its characters (`pattern` for decoded text, `raw_pattern` for raw JSONL lines,
which also allows each character's JSON and HTML-escaped spellings). The sidecar store is
unchanged: it holds the text as written, and the pattern finds a Markdown-split term in it.

The Agent CLI tested every line of a candidate file in Python, where a regular expression
costs several times a substring search, so it first asked ripgrep which files held a term
split by syntax at all (`split_pattern`) and read every other file with the as-written
test. Superseded on 2026-12-11: the CLI now reads lines through the dashboard's ripgrep
stream, and `split_pattern` with its per-file check is gone (see
[2026-12-11-one-search-engine.md](2026-12-11-one-search-engine.md)).

A snippet is cut from the text as written whenever the term is in it as written, exactly
as before; only a term Markdown split apart is shown from the text without syntax, where
it is whole and the dashboard can highlight it.

## Rationale

The maintainer searched for a phrase and missed the session that said it, because the
assistant had bolded half of it: `...**...**...` in CJK text, which has no spaces, puts the
markers inside the phrase. The fix had to hold in every path that answers a search: the
dashboard (sidecar prefilter, raw-file prefilter, ripgrep line streaming, whole-file
Python fallback), the Codex history, Pi and Devin readers, and the Agent CLI.

**As written OR plain, not plain only.** Agents write links to file paths and pull
requests constantly, and identifiers carry underscores. Matching only the plain text
would stop `guide_v2` (a link target), `snake_case` or `**kwargs` from finding what they
found before. With OR, the new hit set contains the old one by construction.

**A gap pattern, not a second copy of the text.** A prefilter must admit every line a
matcher can accept. The first plan was to store a stripped copy of each message in the
sidecars and bump `search_text.FORMAT`, which would have rebuilt all 12,765 sidecars and
sent every search through the raw files until the rebuild finished. Instead the term
becomes a regular expression whose characters may be separated by exactly what `plain`
removes. Because `plain` only deletes, and only pieces that JSON and HTML escaping leave
untouched, a term in `plain(text)` always matches that expression in the text as written
and in its raw JSONL line. The module docstring states the argument;
`tests/test_markdown_plain.py` checks it on generated text in Python `re`, ripgrep's
default engine and PCRE2. Line-start markers need no gap: a search term has no
whitespace, so it cannot straddle them.

## Alternatives rejected

- **Strip the query too.** It would make `**` or `_` in a query match text without them
  and gives no extra recall for real queries; leaving the query alone keeps the rule easy
  to state.
- **Stripped copy in the sidecars (FORMAT bump).** Correct, but a full rebuild window and
  about twice the sidecar size for no gain once the gap pattern measured as fast as the
  literal search (below).
- **Show every snippet without syntax.** `plain` is deliberately simple; on code it would
  show `def f(args, kwargs)` for `def f(*args, **kwargs)`. Existing snippets stay as they
  were.
- **A CommonMark parser.** Exact rendering is not needed to decide whether words touch,
  and a parser would make the prefilter argument much harder to keep sound.

## Evidence

- Ripgrep over the whole raw library (17,793 files, 23.6 GB) and over the sidecar store
  (12,765 files, 1.5 GB), literal vs gap pattern, `-l`: no measurable difference (raw
  library runs are I/O bound at 2-9 s either way and vary more between repeats than
  between the two; sidecar runs 0.20-0.35 s for both).
- Deliberate breaks: each of eight prefilter or matcher changes reverted to the literal
  term (sidecar, raw file, PCRE2 line stream, non-PCRE2 line stream, Python line test,
  matcher, Codex line filter, a gap without links) fails the suite.
- Dashboard, real library, against `origin/staging`: both builds warm in their own
  process with copied state, queries interleaved (22 queries, two rounds; the machine's
  load average was 13-40 throughout). No hit lost on any query; three sessions newly
  found, each snippet showing the phrase whole; one session gained a second snippet for
  a phrase it already matched. First page median 3.66 s -> 3.56 s; whole-library search
  paired ratio median 1.04 (quartiles 0.97-1.20).
- Agent CLI: the first version ran the gap pattern on every line that lacked the term as
  written. On 1 GB of real lines that cost 3.3 s -> 11 s for a two-word English query and
  1 s -> 5 s for two Chinese words, and broad CLI queries took up to 31% longer end to
  end. Per-term patterns with a character precheck brought the line test to 7 s / 1.2 s;
  the per-file split check sends almost every file through the as-written test (3.3 s /
  0.9 s, the old cost). Re-measured end to end, interleaved with `origin/staging`:
  the four slowest queries took 195 -> 196 s, 266 -> 275 s, 302 -> 242 s and
  246 -> 254 s, with no hit lost.
- ripgrep before 14.1.1 can miss lines that a regex with inner literals should match
  (BurntSushi/ripgrep#2884). CI's distribution ripgrep (14.1.0) missed `b**al` for the
  split pattern of `bal`. Below 14.1.1, search therefore keeps the literal patterns it
  used before (`server._rg_gap_ok`), and CI installs 14.1.1 from the ripgrep release.
- Raw output (real session ids and text) stays in the main checkout's `_private/`.

## Second pass (same day): every search surface

Josh asked for the reader's find box to be fixed and for search as a whole to be reviewed,
including how a running search shows its progress.

- **Reader find** joins the text nodes of a block, so a phrase spans bold, code and link
  markup, and ignores Markdown shown as text (the source view). It uses the same gap rule
  in JavaScript; `tests/markdown_plain_cases.json` runs one table through both halves.
  Measured on a 1,224-turn conversation (same browser, same session):
  common word 1.8 s -> 0.75 s, rare word 0.61 s -> 0.67 s, Chinese word 1.77 s -> 0.91 s.
  A first version that built a character map for every block cost up to 2.9 s; the gap
  pattern now runs only on blocks that hold syntax and every character of the phrase.
- **Branch find** uses the same rule.
- **Search progress.** Before: two different numbers on one line ("13 matches · 24 found
  so far"), the list frozen at its first page for up to 16 s, no sense of how far it had
  got, and the × hidden for the whole search. Now `/api/search` pages report `searched` /
  `total`; the count line shows one number and a percentage, a 2px line in the box fills,
  and the × stays. Redrawing 411 results measured 120 ms (timeline), so the list is drawn
  while its first screenful fills: newer matches appear page by page.
- **First results.** One real Codex session whose parent history cannot be verified was
  never stored as a plan, so every search page resolved its whole chain again (0.85 s).
  `history_index.segment_paths` now remembers that verdict while the files of its
  sessions are unchanged. Warm first page for common words: 2.4 s -> 1.5 s.
- **Incomplete continuations are prefiltered** (third PR). A continuation without a verified
  chain used to pass the text prefilter unconditionally and was read in full (0.85-1.2 s)
  on every page that reached it, whatever the query. Its full read draws only from the
  files its incomplete plan lists, so `segment_paths` now reports those files and the
  prefilter asks them, as it asks a complete chain's pages. The Agent CLI did not prefilter
  continuations at all: it read all 17 in full on every search (2.1-2.3 s). It now skips
  one whose files and metadata cannot hold every term. Median first page, same copy of the
  library, two rounds: 'deploy' 1.70 s -> 0.75 s, a Chinese phrase 1.2-1.5 s -> 0.7 s,
  'pull/86' 1.5-1.75 s -> 0.9 s. Queries that do occur in that session still read it, as
  they must. Continuation hits for 7 queries are identical to before.
- **Agent CLI.** A file being written could fail the whole search ("source changed during
  indexing"). Each file is now read once more and, if it still fails, skipped with a
  warning that names it.
- **Snippets** repeated across the records of one conversation show once.
- **A search result opens the reader at its first match** (new behaviour): the find box is
  filled with the term that snippet matched. The conversation is painted first; on the
  1,224-turn session it shows in 0.8 s as before and the match lands at about 2.9 s, still
  in view once previews settle. A term the reader cannot show (found only in a link
  target) finds nothing, and the conversation opens where it normally would. As with any
  find, a running session stops following new messages while the box holds text.
- **Checks against `origin/staging`** on a copy of the real library: dashboard results for
  six queries and CLI results for three are identical; scroll position holds while results
  stream in.
- **Files panel** name search answers in 0.01-0.12 s on large roots, so it needs no
  progress display.

## Commit

PR #87 (chyang-ken/session-logbook); second pass: the PR that follows it.
