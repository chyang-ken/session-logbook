"""Search ignores Markdown syntax (sources/markdown_plain.py).

The matchers accept a term found in plain(text); every prefilter searches with pattern()
or raw_pattern() instead of the bare term. A prefilter that rejects a line a matcher
would accept loses a result silently, so the property below is checked on generated
text, and the patterns are run through every engine that uses them: Python's re,
ripgrep's default engine and ripgrep's PCRE2.
"""
import html
import json
import random
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sources import markdown_plain
from sources.markdown_plain import Text, pattern, plain, raw_pattern

CJK = "\u4fee\u590d\u6027\u80fd\u95ee\u9898\u6587\u6863"  # eight common Chinese characters


class PlainTests(unittest.TestCase):
    def test_inline_syntax_is_removed(self):
        cases = [
            ("\u4fee\u590d**\u6027\u80fd**\u95ee\u9898", "\u4fee\u590d\u6027\u80fd\u95ee\u9898"),
            ("a __strong__ and _em_ word", "a strong and em word"),
            ("~~gone~~ and *one*", "gone and one"),
            ("run `make test` now", "run make test now"),
            ("see [the guide](https://example.com/a_b?c=1&d=2) here", "see the guide here"),
            ("![chart](img/c.png)caption", "chartcaption"),
            ("[**bold link**](https://example.com)", "bold link"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(plain(text), expected)

    def test_line_start_markers_are_removed(self):
        text = "# Title\n## Sub\n> quoted\n>> nested\n- item\n* star\n+ plus\n1. one\n2) two\n> - both"
        self.assertEqual(plain(text), "Title\nSub\nquoted\nnested\nitem\nstar\nplus\none\ntwo\nboth")

    def test_text_that_is_not_syntax_is_kept(self):
        # A target with a space or a quote is not collapsed; nothing outside the listed
        # syntax is touched.
        for text in ("no markup here", "C:\\path and a < b > c", "[x](a b)", "#hashtag",
                     "3 - 1", "-flag", "\u4fee\u590d"):
            with self.subTest(text=text):
                self.assertEqual(plain(text).replace("_", ""), text.replace("_", ""))
        same = "nothing to strip"
        self.assertIs(plain(same), same)

    def test_text_prefers_the_words_as_written(self):
        hay = Text("Fix the **Slow** path in snake_case")
        self.assertTrue(hay.has("slow"))
        self.assertTrue(hay.has("theslow") is False)   # a space is still a word break
        self.assertTrue(hay.has("snake_case"))
        self.assertTrue(hay.has("snakecase"))
        self.assertEqual(hay.find("slow"), (hay.text, hay.text.lower().find("slow")))
        hay = Text("x**ab**y")
        self.assertEqual(hay.find("xaby"), ("xaby", 0))
        self.assertIsNone(hay.find("zz"))


def _random_markdown(rng):
    """A message assembled from words, wrapped in every kind of syntax plain() removes."""
    words = ["alpha", "Beta", "gamma_delta", CJK[:2], CJK[2:5], CJK[5:], "x1", "Q", '"q"',
             "a\\b", "<tag>", "R&D", "it's"]
    parts = []
    for _ in range(rng.randint(1, 8)):
        word = rng.choice(words)
        kind = rng.randrange(9)
        if kind == 0:
            word = "**" + word + "**"
        elif kind == 1:
            word = "_" + word + "_"
        elif kind == 2:
            word = "`" + word + "`"
        elif kind == 3:
            word = "~~" + word + "~~"
        elif kind == 4:
            word = "[" + word + "](https://example.com/" + rng.choice(["a", "b_c", "d?e=1&f=2"]) + ")"
        elif kind == 5:
            word = "![" + word + "](p.png)"
        parts.append(word)
        parts.append(rng.choice(["", "", " ", "\n", "\n# ", "\n> ", "\n- "]))
    return "".join(parts)


def _plain_terms(text):
    """Every whitespace-free substring of plain(text), lowercased: what a matcher accepts."""
    lowered = plain(text).lower()
    found = set()
    for word in lowered.split():
        for i in range(len(word)):
            for j in range(i + 1, min(len(word), i + 12) + 1):
                found.add(word[i:j])
    return found


def _raw_lines(text):
    """The text as a raw JSONL line, as written and as a Project envelope escapes it."""
    return [json.dumps({"text": text}, ensure_ascii=False),
            json.dumps({"text": html.escape(text, quote=True)}, ensure_ascii=False),
            json.dumps({"text": html.escape(text, quote=False)}, ensure_ascii=False)]


class PatternSupersetTests(unittest.TestCase):
    def test_every_term_plain_text_holds_is_admitted(self):
        rng = random.Random(20261210)
        checked = 0
        for _ in range(300):
            text = _random_markdown(rng)
            sidecar = text.lower()
            for term in _plain_terms(text):
                self.assertTrue(re.search(pattern(term), sidecar),
                                (term, text, "sidecar pattern"))
                # A Project envelope HTML-escapes its body; the term then appears in one of
                # the raw lines, never necessarily in all three.
                self.assertTrue(any(re.search(raw_pattern(term), line.lower())
                                    for line in _raw_lines(text)),
                                (term, text, "raw pattern"))
                checked += 1
        self.assertGreater(checked, 5000)

    def test_split_pattern_finds_every_term_only_plain_text_holds(self):
        rng = random.Random(5)
        checked = 0
        for _ in range(300):
            text = _random_markdown(rng)
            lines = [line.lower() for line in _raw_lines(text)]
            for term in _plain_terms(text):
                if term in text.lower() or not markdown_plain.can_split(term):
                    continue
                self.assertTrue(any(re.search(markdown_plain.split_pattern(term), line)
                                    for line in lines), (term, text))
                checked += 1
        self.assertGreater(checked, 500)

    def test_split_pattern_ignores_a_term_as_written(self):
        split = markdown_plain.split_pattern("refactor")
        self.assertIsNone(re.search(split, '{"text": "refactor the code"}'))
        self.assertIsNotNone(re.search(split, '{"text": "**re**factor"}'))
        self.assertIsNone(markdown_plain.split_pattern("x" * (markdown_plain.SPLIT_PATTERN_MAX + 1)))
        self.assertFalse(markdown_plain.can_split("snake_case"))
        self.assertFalse(markdown_plain.can_split("a"))

    def test_line_test_admits_what_the_matcher_finds(self):
        rng = random.Random(7)
        for _ in range(200):
            text = _random_markdown(rng)
            line = json.dumps({"text": text}, ensure_ascii=False)
            for term in list(_plain_terms(text))[:20]:
                if any(c in term for c in '"\\'):
                    continue  # such queries read every line (line_test is not used)
                self.assertTrue(markdown_plain.line_test([term])(line), (term, text))

    def test_line_test_still_rejects_unrelated_lines(self):
        admits = markdown_plain.line_test(["refactor", CJK[:4]])
        self.assertTrue(admits('{"text": "the **re**factor"}'))
        self.assertTrue(admits('{"text": "' + CJK[:2] + "**" + CJK[2:4] + '**"}'))
        self.assertFalse(admits('{"text": "re factor"}'))
        self.assertFalse(admits('{"text": "unrelated", "parent_uuid": "x"}'))


def _rg_usable():
    rg = shutil.which("rg")
    if not rg:
        return False
    import server
    with mock.patch("sys.stderr"):
        return server._rg_gap_ok(rg)


@unittest.skipUnless(_rg_usable(), "ripgrep 14.1.1 or newer is not installed")
class RipgrepEngineTests(unittest.TestCase):
    """The same pattern must compile and match in ripgrep's default engine and PCRE2."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rg = shutil.which("rg")
        r = subprocess.run([self.rg, "--pcre2-version"], capture_output=True)
        self.engines = [[], ["-P"]] if r.returncode == 0 else [[]]

    def rg_lines(self, flags, regex, lines):
        path = Path(self.tmp.name) / "lines.jsonl"
        path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        r = subprocess.run([self.rg, "-i", "-n", "--no-heading", *flags, "-e", regex, "--", str(path)],
                           capture_output=True)
        self.assertIn(r.returncode, (0, 1), r.stderr.decode())
        return {int(row.split(b":", 1)[0]) for row in r.stdout.splitlines()}

    def test_every_ascii_character_compiles_and_matches_itself(self):
        chars = [chr(c) for c in range(33, 127)]
        lines = [json.dumps({"text": "x" + c + "y"}) for c in chars]
        for flags in self.engines:
            for number, c in enumerate(chars, 1):
                with self.subTest(char=c, flags=flags):
                    self.assertIn(number, self.rg_lines(flags, raw_pattern("x" + c + "y"), lines))

    def test_engines_agree_with_python(self):
        rng = random.Random(11)
        texts = [_random_markdown(rng) for _ in range(60)]
        lines = [line for text in texts for line in _raw_lines(text)]
        terms = sorted({t for text in texts for t in _plain_terms(text) if 2 <= len(t) <= 6})
        terms = rng.sample(terms, 40) + ["zzqx", "a**", "**", "~~"]
        for term in terms:
            expected = {n for n, line in enumerate(lines, 1)
                        if re.search(raw_pattern(term), line.lower())}
            for flags in self.engines:
                with self.subTest(term=term, flags=flags):
                    self.assertEqual(self.rg_lines(flags, raw_pattern(term), lines), expected)

    def test_split_pattern_agrees_with_python(self):
        rng = random.Random(13)
        texts = [_random_markdown(rng) for _ in range(60)]
        lines = [line for text in texts for line in _raw_lines(text)]
        terms = sorted({t for text in texts for t in _plain_terms(text)
                        if 2 <= len(t) <= 6 and markdown_plain.can_split(t)})
        for term in rng.sample(terms, 30):
            split = markdown_plain.split_pattern(term)
            expected = {n for n, line in enumerate(lines, 1) if re.search(split, line.lower())}
            for flags in self.engines:
                with self.subTest(term=term, flags=flags):
                    self.assertEqual(self.rg_lines(flags, split, lines), expected)

    def test_a_pasted_uuid_is_a_usable_pattern(self):
        uuid = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
        lines = [json.dumps({"text": "see " + uuid}), json.dumps({"text": "other"})]
        for flags in self.engines:
            with self.subTest(flags=flags):
                self.assertEqual(self.rg_lines(flags, raw_pattern(uuid), lines), {1})


if __name__ == "__main__":
    unittest.main()
