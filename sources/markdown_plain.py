"""Search ignores Markdown syntax: a message reading `fix the **slow**er path` is found by
`slower`, and CJK text, which has no spaces, by a phrase that runs across its emphasis.

Both halves of that rule live here so they cannot drift apart:

- `plain(text)` is the text with Markdown syntax removed. A matcher counts a term as
  present when it is in the text as written **or** in `plain(text)` (`Text.has`). Every
  search that matched before still matches; a word that emphasis, inline code or a link
  split apart now matches too. The query itself is never altered, so a search for a file
  path, a URL inside a link, `snake_case` or `**kwargs` finds what it found before.
- `pattern(term)` / `raw_pattern(term)` are regular expressions that a line must satisfy
  for its text to hold such a match. Every prefilter - ripgrep over raw files and over
  the search-text sidecars, and the per-line checks before a JSON parse - uses them
  instead of the bare term, so a prefilter remains a superset of the matchers.

Why the prefilters stay supersets. A search term never contains whitespace (queries are
split on it). `plain()` removes, between two characters it keeps, only:

1. the characters `* _ ~ ``, wherever they are;
2. the `[` or `![` that opens a link or image, and the `](target)` that closes it, when
   the target holds no whitespace, parenthesis, quote, `<`, `>` or backslash.

It also removes heading, quote and list markers at the start of a line. Those end in
whitespace (a bare `>` aside) and start a line, so no whitespace-free term can straddle
them: they only tidy what a snippet shows. `GAP` matches any run of the pieces in 1 and
2, so if `term` occurs in `plain(text)`, then the characters of `term` occur in `text`,
in order, separated only by runs `GAP` matches. None of those pieces is changed by JSON
escaping or by `html.escape` (the link target class excludes every character that is,
and `GAP` accepts any target without parentheses), so the same holds in a raw JSONL line
once each term character may also take its escaped spellings (`raw_pattern`). A term
found as written is the case with every gap empty.

Nothing else is removed: no backslash escapes, HTML tags or entities, whose escaped
spellings the gap would then have to know.
"""
import html
import json
import re

# Characters removed wherever they appear: emphasis, strong emphasis, strikethrough and
# inline-code delimiters.
DROPPED = "*_~`"
_DROP = {ord(c): None for c in DROPPED}

# A link or image: the visible text is kept, the target is removed. A target holding a
# character that JSON or HTML escaping would rewrite is left alone (see the module notes).
_LINK = re.compile(r"!?\[([^\[\]\n]*)\]\([^()\s\"'<>\\]*\)")

# Heading, quote and list markers at the start of a line, possibly nested ("> - item").
_BLOCK = re.compile(r"(?m)^[ \t]*(?:(?:#{1,6}|[-+*]|\d{1,9}[.)])[ \t]+|>[ \t]?)+")

# Whether plain() could change the text at all.
_SYNTAX = re.compile(r"[*_~`\[]|(?m:^[ \t]*(?:[#>+-]|\d))")
# Whether it could change the text inside a word: only inline syntax can (line-start markers
# end in whitespace, which no search term holds).
_INLINE = re.compile(r"[*_~`\[]")

# What plain() may remove between two characters it keeps. The target part is wider than
# _LINK's on purpose: in a raw line it may hold escaped characters.
GAP = r"(?:[*_~`]|!?\[|\]\([^()]*\))*"


def plain(text):
    """`text` with Markdown syntax removed: roughly what a reader of the rendered text sees.

    Returns the same object when there is nothing to remove.
    """
    if not text or not _SYNTAX.search(text):
        return text
    out = _BLOCK.sub("", text)
    if "](" in out:
        out = _LINK.sub(r"\1", out)
    out = out.translate(_DROP)
    return text if out == text else out


class Text:
    """One message as search sees it: the words as written and without Markdown syntax."""

    __slots__ = ("text", "lower", "_plain", "_plain_lower", "_inline")

    def __init__(self, text):
        self.text = text
        self.lower = text.lower()
        self._plain = None
        self._plain_lower = None
        self._inline = None

    def _could_split(self, term):
        """Whether `term`, not written out here, could still be in the text without syntax.

        plain() only deletes, so that needs inline syntax in the text and every character of
        the term in it. Most messages fail one of the two, and are spared building plain().
        """
        if self._plain is not None:
            return True
        if self._inline is None:
            self._inline = _INLINE.search(self.text) is not None
        return self._inline and all(c in self.lower for c in set(term))

    def _strip(self):
        if self._plain is None:
            self._plain = plain(self.text)
            self._plain_lower = (self.lower if self._plain is self.text
                                 else self._plain.lower())
        return self._plain_lower

    @property
    def plain(self):
        """The text without Markdown syntax."""
        self._strip()
        return self._plain

    def has(self, term):
        """Whether `term` (lowercase) is in the text as written or without its syntax."""
        return term in self.lower or (self._could_split(term) and term in self._strip())

    def find(self, term):
        """(text to show, index of `term` in it), or None when the term is absent.

        The text as written is preferred, so a snippet that showed before shows unchanged.
        Only a term that Markdown split apart is shown in the text without its syntax,
        where it is contiguous and the dashboard can highlight it.
        """
        at = self.lower.find(term)
        if at >= 0:
            return self.text, at
        if not self._could_split(term):
            return None
        at = self._strip().find(term)
        if at >= 0:
            return self._plain, at
        return None


def snippet(text, at, length, before, after):
    """The window of `text` around [at, at + length), whitespace collapsed, ellipses where cut."""
    start = max(0, at - before)
    end = min(len(text), at + length + after)
    body = re.sub(r"\s+", " ", text[start:end].strip())
    return ("…" if start > 0 else "") + body + ("…" if end < len(text) else "")


# ---------- prefilter patterns ----------

def pattern(term):
    """A regex matching any text whose plain() form, or itself, contains `term`.

    For decoded text: the search-text sidecars, a message already read from its record.
    """
    return GAP.join(re.escape(c) for c in term)


def _spellings(char):
    """`char` as it can appear in a raw JSONL line: as is, JSON-escaped, HTML-escaped."""
    found = []
    for text in (char, html.escape(char, quote=False), html.escape(char, quote=True)):
        for value in (text, json.dumps(text, ensure_ascii=False)[1:-1]):
            if value not in found:
                found.append(value)
    return found


def _raw_char(c):
    """One character of a term as a raw-line regex: any of its spellings."""
    spellings = [re.escape(s) for s in _spellings(c)]
    return spellings[0] if len(spellings) == 1 else "(?:" + "|".join(spellings) + ")"


def raw_pattern(term):
    """A regex every raw JSONL line must match if a message in it can match `term`.

    The raw-line counterpart of pattern(): each character may also be spelled the way
    JSON and the HTML escaping of Project envelopes write it (see server._raw_forms).
    """
    return GAP.join(_raw_char(c) for c in term)


# split_pattern() grows with the square of the term's length; past this a caller treats
# every file as possibly holding a split term. 64 keeps a pasted session id (36) inside: its
# pattern is about 20 KB, and ripgrep runs it over 2.6 GB in under a second.
SPLIT_PATTERN_MAX = 64


def can_split(term):
    """Whether Markdown syntax can split `term` so that only plain() text holds it.

    A one-character term cannot be split, and a term holding a character plain() always
    removes can never be in plain() text, so either matches only as written.
    """
    return len(term) > 1 and not any(c in DROPPED for c in term)


def split_pattern(term):
    """A raw-line regex for `term` with at least one non-empty gap, or None if too long.

    raw_pattern() also matches the term as written. This one matches only where syntax
    sits inside the term, so a file it finds nothing in needs only the as-written test
    (line_test(split=False)), which costs what search cost before Markdown was ignored.
    It is an alternation over where the first non-empty gap falls.
    """
    if len(term) > SPLIT_PATTERN_MAX:
        return None
    parts = [_raw_char(c) for c in term]
    gap_plus = GAP[:-1] + "+"
    return "(?:" + "|".join("".join(parts[:k]) + gap_plus + GAP.join(parts[k:])
                            for k in range(1, len(parts))) + ")"


def line_test(terms, raw=True, split=True):
    """A fast test for whether one line can hold any of `terms` (all lowercase).

    The line is compared lowercased, as the matchers compare a message, unless every
    character is caseless. The spellings as written are tried first with a substring
    search. With `split`, a term's gap pattern then runs, one term at a time, and only on
    a line holding every character the term must contain there. With split=False only
    the spellings as written count: for a file known to hold no term split by syntax.
    """
    build = raw_pattern if raw else pattern
    spellings = set()
    for term in terms:
        if raw:
            spellings.update(form.lower() for form in raw_forms(term))
        else:
            spellings.add(term)
    exact = tuple(sorted(form for form in spellings if _case_stable(form)))
    folded = tuple(sorted(spellings.difference(exact)))
    # (characters every split occurrence holds as themselves, compiled gap pattern)
    gapped = []
    if split:
        for term in terms:
            if can_split(term):
                needed = "".join(sorted({c for c in term
                                         if not raw or _spellings(c) == [c]}))
                gapped.append((needed, re.compile(build(term))))
    caseless = not folded and all(_case_stable(needed) for needed, _ in gapped)

    def admits(line):
        for form in exact:
            if form in line:
                return True
        if not folded and not gapped:
            return False
        text = line if caseless else line.lower()
        for form in folded:
            if form in text:
                return True
        for needed, compiled in gapped:
            if all(c in text for c in needed) and compiled.search(text) is not None:
                return True
        return False

    return admits


def raw_forms(term):
    """The spellings a whole term can take in a raw JSONL line, gaps aside.

    Project envelopes HTML-escape message bodies before JSON escapes the record.
    """
    forms = []
    for text in (term, html.escape(term, quote=False), html.escape(term, quote=True)):
        for value in (text, json.dumps(text, ensure_ascii=False)[1:-1]):
            if value not in forms:
                forms.append(value)
    return forms


def _case_stable(form):
    """Whether `form in line` and `form in line.lower()` always agree.

    True when no character of the form has case and none can appear in another
    character's lowercase mapping. The one caseless character that does is U+0307, which
    U+0130 lowercases into; tests/test_logbook_search_speed.py checks the whole Unicode
    table so a future Python cannot change this silently.
    """
    return all(ch.lower() == ch == ch.upper() and ch != "\u0307" for ch in form)
