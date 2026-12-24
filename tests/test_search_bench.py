"""The search benchmark's own logic: queries, statistics, verdicts and history.

The measurements themselves run on a real library (scripts/search_bench.py compare / live);
this checks the parts that decide what the numbers mean.
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import tests  # noqa: E402,F401
import search_bench as bench  # noqa: E402


class QueryTests(unittest.TestCase):
    def test_fixed_queries_are_well_formed(self):
        raw = bench.QUERIES.read_bytes()
        raw.decode("ascii")  # public file: CJK only as \\u escapes
        data = json.loads(raw)
        ids = [q["id"] for q in data["queries"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(set(data["quick"]) <= set(ids))
        for q in data["queries"]:
            self.assertTrue(q["q"].strip() and q["why"].strip(), q)
        # Every kind of query the search paths treat differently is covered.
        kinds = " ".join(q["why"] for q in data["queries"])
        for word in ("common", "rare", "nothing matches", "Chinese", "quotes", "AND"):
            self.assertIn(word, kinds)

    def test_the_cli_runs_a_listed_subset(self):
        data = json.loads(bench.QUERIES.read_text())
        self.assertTrue(set(data["cli"]) <= {q["id"] for q in data["queries"]})
        self.assertEqual([q["id"] for q in bench.load_queries(subset="cli")
                          if not q["id"].startswith("local:")], [q["id"] for q in data["queries"] if q["id"] in data["cli"]])

    def test_history_lives_in_the_main_checkout(self):
        # A run from a worktree and the deploy hook in the main checkout write one history.
        self.assertNotIn(".claude/worktrees", str(bench.BENCH_DIR))
        self.assertEqual(bench.BENCH_DIR.parts[-2:], ("_private", "search-bench"))

    def test_local_queries_extend_the_fixed_ones(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "queries.local.json"
            local.write_text(json.dumps({"quick": ["mine"], "queries": [{"id": "mine", "q": "x y", "why": "w"}]}))
            with mock.patch.object(bench, "LOCAL_QUERIES", local):
                ids = [q["id"] for q in bench.load_queries()]
                quick = [q["id"] for q in bench.load_queries(quick=True)]
        self.assertIn("local:mine", ids)
        self.assertIn("local:mine", quick)
        self.assertIn("no-match", quick)


class StatisticsTests(unittest.TestCase):
    def test_summary(self):
        self.assertEqual(bench.summarize([3, 1, 2, 10, 4]), {"median": 3, "p90": 10, "best": 1})
        # A failed run (None) is not a fast one.
        self.assertEqual(bench.summarize([None, 5, 7]), {"median": 6, "p90": 7, "best": 5})
        self.assertEqual(bench.summarize([None]), {"median": None, "p90": None, "best": None})

    def test_verdict(self):
        base = {"a": 1.0, "b": 2.0, "c": 4.0}
        self.assertEqual(bench.verdict(base, {"a": 1.0, "b": 2.0, "c": 4.0})[0], "pass")
        self.assertEqual(bench.verdict(base, {"a": 1.15, "b": 2.3, "c": 4.6})[0], "warn")
        status, reasons, typical = bench.verdict(base, {"a": 1.3, "b": 2.6, "c": 5.2})
        self.assertEqual(status, "fail")
        self.assertIn("typical query", reasons[0])
        # One query much slower fails even when the others are fine...
        status, reasons, _ = bench.verdict(base, {"a": 1.0, "b": 2.0, "c": 7.0})
        self.assertEqual(status, "fail")
        self.assertIn("c 4.00s -> 7.00s", reasons)
        # ...but not when the slowdown is a fraction of a second on a fast query.
        self.assertEqual(bench.verdict({"a": 0.2, "b": 1, "c": 1}, {"a": 0.5, "b": 1, "c": 1})[0], "pass")
        self.assertEqual(bench.verdict({}, {})[0], "n/a")

    def test_result_differences_tell_a_moving_library_from_the_build(self):
        now = 1_000_000.0
        base = {"results": {"same": "x", "edited": "a", "gone": "g"},
                "mtimes": {"same": 0, "edited": now - 60, "gone": now - 10_000}}
        cand = {"results": {"same": "x", "edited": "b", "new": "n"},
                "mtimes": {"same": 0, "edited": now - 60, "new": now - 5}}
        found = bench.result_differences(base, cand, now)
        self.assertEqual(found, {"lost": {"moving": [], "unexplained": ["gone"]},
                                 "gained": {"moving": ["new"], "unexplained": []},
                                 "changed": {"moving": ["edited"], "unexplained": []}})
        # A lost hit fails the run even when result changes are expected; a gain does not.
        self.assertEqual(bench.result_failures({"q": found}, allow_result_changes=True), ["q"])
        gained = {"q": {"gained": {"moving": [], "unexplained": ["x"]}}}
        self.assertEqual(bench.result_failures(gained, allow_result_changes=True), [])
        self.assertEqual(bench.result_failures(gained, allow_result_changes=False), ["q"])


class CliAnswerTests(unittest.TestCase):
    def test_the_digest_covers_every_snippet_and_nothing_volatile(self):
        hit = {"id": "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa", "jsonl_path": "/nonexistent/a.jsonl",
               "mtime_iso": "2026-12-11T00:00:00Z", "size": 10,
               "snippets": [{"text": "a refactor plan", "role": "user", "line": 3,
                             "source_path": "/nonexistent/a.jsonl"}]}
        answer = bench.cli_answer([hit])
        results = answer["results"]
        self.assertEqual(answer["mtimes"], {hit["id"]: None})
        moved = dict(hit, mtime_iso="2026-12-12T00:00:00Z", size=99)
        self.assertEqual(bench.cli_answer([moved])["results"], results)
        for field, value in (("text", "a refactor"), ("role", "assistant"), ("line", 4),
                             ("source_path", "/nonexistent/b.jsonl")):
            with self.subTest(field=field):
                changed = dict(hit, snippets=[dict(hit["snippets"][0], **{field: value})])
                self.assertNotEqual(bench.cli_answer([changed])["results"], results)


class HistoryTests(unittest.TestCase):
    def test_report_lines_up_runs_and_queries(self):
        with tempfile.TemporaryDirectory() as tmp:
            history = Path(tmp) / "history.jsonl"
            with mock.patch.object(bench, "HISTORY", history), mock.patch.object(bench, "BENCH_DIR", Path(tmp)), \
                    mock.patch.object(bench, "REPO", Path(tmp)):
                for label, seconds in (("before", 2.0), ("after", 0.8)):
                    bench.append_history({"time": "2026-12-11T00:00:00+00:00", "mode": "live", "label": label,
                                          "commit": "abc", "load": [1, 1, 1],
                                          "scenarios": {"first-page": {"no-match": {"median": seconds}}}})
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    bench.cmd_report(mock.Mock(last=8))
        text = out.getvalue()
        self.assertIn("before", text)
        self.assertIn("after", text)
        self.assertRegex(text, r"first-page\s+no-match\s+2\.00\s+0\.80")

    def test_record_turns_a_browser_probe_into_a_history_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "probe.json"
            probe.write_text(json.dumps({"scenarios": {"reader-find": {"no-match": {"s": 0.7, "n": 0}}},
                                         "context": {"findTurns": 1224}}))
            history = Path(tmp) / "history.jsonl"
            with mock.patch.object(bench, "HISTORY", history), mock.patch.object(bench, "BENCH_DIR", Path(tmp)), \
                    contextlib.redirect_stdout(io.StringIO()):
                bench.cmd_record(mock.Mock(file=str(probe), label="live d299d92"))
            entry = json.loads(history.read_text())
        self.assertEqual(entry["mode"], "browser")
        self.assertEqual(entry["scenarios"]["reader-find"]["no-match"]["median"], 0.7)
        self.assertEqual(entry["context"]["findTurns"], 1224)


if __name__ == "__main__":
    unittest.main()
