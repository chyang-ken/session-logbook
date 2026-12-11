"""The CLI search shortcuts must change how long a search takes, never what it finds.

2026-11-29: one `search --project --since` took about three minutes on a large library.
Thousands of files passed the text prefilter, and each one had its metadata extracted in
full before --project / --since could reject it. Three shortcuts came out of that:

* a current dashboard scan-cache entry decides --project / --since without a read, and
  stands in for extraction where the metadata depends on the file alone (Claude, Pi);
* a raw line that cannot hold any term is not parsed (the dashboard matcher's rule);
* conversation identity is computed once per search.

Each test below proves the shortcut ran and that the answer equals the slow path's.
"""
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

import server
import session_logbook_cli as cli
from sources import antigravity, codex, devin, kimi, pi, search_engine

FIXTURES = Path(__file__).parent / "fixtures"
ALPHA = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
BETA = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"
CODEX_ID = "cccccccc-3333-4333-8333-cccccccccccc"
KIMI_OTHER = "session_bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


def _claude_rows(session_id, cwd, words, day):
    ts = f"2026-11-{day:02d}T10:00:00Z"
    return [
        {"type": "user", "sessionId": session_id, "cwd": cwd, "timestamp": ts,
         "uuid": f"{session_id[:8]}-u1", "message": {"role": "user", "content": words}},
        {"type": "assistant", "sessionId": session_id, "cwd": cwd, "timestamp": ts,
         "uuid": f"{session_id[:8]}-a1", "parentUuid": f"{session_id[:8]}-u1",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "noted: " + words}]}},
        # Bulk the term never appears in, as tool output usually is.
        {"type": "user", "sessionId": session_id, "cwd": cwd, "timestamp": ts,
         "uuid": f"{session_id[:8]}-t1", "parentUuid": f"{session_id[:8]}-a1",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "x", "content": "unrelated output " * 20}]}},
        {"type": "user", "sessionId": session_id, "cwd": cwd, "timestamp": ts,
         "uuid": f"{session_id[:8]}-u2", "parentUuid": f"{session_id[:8]}-t1",
         "message": {"role": "user", "content": "second turn"}},
    ]


def _write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                    encoding="utf-8")
    return path


class SearchShortcutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        stack = ExitStack()
        self.addCleanup(stack.close)
        shutil.copytree(FIXTURES / "kimi", root / "kimi")
        patches = [
            (server, "PROJECTS_DIR", root / "claude"),
            (server, "STATE_FILE", root / "state.json"),
            (server, "SCAN_CACHE_FILE", root / "scan-cache.json"),
            (server, "SCAN_CACHE_BACKUP_DIR", root / "scan-backups"),
            (server, "BACKUP_DIR", root / "backups"),
            (server, "_cache", {}),
            (server, "_state", {}),
            (server, "_state_loaded", True),
            (server, "_CWD_TRUTH_MAP", {}),
            (server, "_CWD_INDEX_SEEN", set()),
            (server, "_CWD_SEQ", {}),
            (codex, "CODEX_ROOT", root / "codex"),
            (codex, "CODEX_ARCHIVED_ROOT", root / "codex-archive"),
            (codex, "SESSION_INDEX_PATH", root / "codex-index.jsonl"),
            (codex, "_INDEX_CACHE", {"mtime_ns": None, "data": {}}),
            (kimi, "KIMI_HOME", root / "kimi"),
            (kimi, "KIMI_SESSIONS_ROOT", root / "kimi" / "sessions"),
            (kimi, "SESSION_INDEX_PATH", root / "kimi" / "session_index.jsonl"),
            (kimi, "_INDEX_CACHE", {"mtime": 0.0, "data": {}}),
            (antigravity, "AG_ROOT", root / "antigravity"),
            (antigravity, "AG_BRAIN", root / "antigravity" / "brain"),
            (antigravity, "AG_SUMMARIES", root / "antigravity" / "summaries.pb"),
            (pi, "PI_SESSIONS_ROOT", root / "pi"),
            (devin, "DEVIN_ROOT", root / "devin"),
        ]
        for target, name, value in patches:
            stack.enter_context(mock.patch.object(target, name, value))
        ag_scan = antigravity.scan_sessions
        stack.enter_context(mock.patch.object(
            antigravity, "scan_sessions", lambda root=None: ag_scan(root or antigravity.AG_BRAIN)))
        stack.enter_context(mock.patch.dict(
            "os.environ", {"SESSION_LOGBOOK_HISTORY_INDEX": str(root / "history-index.sqlite3"),
                           "SESSION_LOGBOOK_SEARCH_TEXT": str(root / "search-text")}))
        self.alpha = _write_jsonl(root / "claude" / "-Users-alice-alpha-app" / f"{ALPHA}.jsonl",
                                  _claude_rows(ALPHA, "/Users/alice/alpha-app", "ledger rollback plan", 20))
        self.beta = _write_jsonl(root / "claude" / "-Users-alice-beta-app" / f"{BETA}.jsonl",
                                 _claude_rows(BETA, "/Users/alice/beta-app", "ledger rollback drill", 10))
        self.codex = _write_jsonl(
            root / "codex" / "2026" / "11" / "20" / f"rollout-2026-11-20T10-00-00-{CODEX_ID}.jsonl", [
                {"timestamp": "2026-11-20T10:00:00Z", "type": "session_meta",
                 "payload": {"id": CODEX_ID, "cwd": "/Users/alice/alpha-app",
                             "timestamp": "2026-11-20T10:00:00Z"}},
                {"timestamp": "2026-11-20T10:00:01Z", "type": "response_item",
                 "payload": {"type": "message", "role": "user",
                             "content": [{"type": "input_text", "text": "ledger rollback for codex"}]}},
            ])
        self.kimi = next(p for p in (root / "kimi").rglob("wire.jsonl")
                         if KIMI_OTHER in str(p) and p.parent.name == "main")
        server.scan_sessions()
        for path in (self.alpha, self.beta, self.codex, self.kimi):
            self.assertIn(str(path), server._cache)
        # What the resident dashboard leaves on disk for the CLI to read.
        server._mark_scan_cache_dirty()
        self.assertTrue(server.save_scan_cache())
        # A search reads the cache; it must never write it.
        stack.enter_context(mock.patch.object(
            server, "save_scan_cache", side_effect=AssertionError("search wrote the scan cache")))

    def search(self, query, **kwargs):
        return cli.search_sessions(query, limit=50, **kwargs)

    def slow_search(self, query, **kwargs):
        """The answer with every shortcut off: no cache entries, every line parsed."""
        with mock.patch.object(cli, "_current_scan_entry", return_value=None), \
                mock.patch.object(cli, "line_prefilter", return_value=None), \
                mock.patch.object(server, "_rg_split_job", return_value=None):
            return self.search(query, **kwargs)

    def extracted(self, query, **kwargs):
        """(results, paths whose Claude metadata was extracted) for one search."""
        real = server.extract_metadata
        calls = []

        def spy(path):
            calls.append(str(path))
            return real(path)

        with mock.patch.object(server, "extract_metadata", side_effect=spy):
            return self.search(query, **kwargs), calls

    def considered(self, query, **kwargs):
        """(results, paths that reached session_metadata at all) for one search."""
        real = cli.session_metadata
        calls = []

        def spy(path, cached=None):
            calls.append(str(path))
            return real(path, cached)

        with mock.patch.object(cli, "session_metadata", side_effect=spy):
            return self.search(query, **kwargs), calls

    # ---------- the scan-cache gate ----------

    def test_cached_entry_rules_a_file_out_without_reading_it(self):
        results, calls = self.considered("ledger rollback", project="alpha-app")
        self.assertEqual([r["id"] for r in results], [CODEX_ID, ALPHA])
        self.assertIn(str(self.alpha), calls)
        self.assertNotIn(str(self.beta), calls)
        self.assertEqual(results, self.slow_search("ledger rollback", project="alpha-app"))

    def test_since_is_decided_from_the_cached_activity_time(self):
        results, calls = self.considered("ledger", since="2026-11-15", source="claude")
        self.assertEqual([r["id"] for r in results], [ALPHA])
        self.assertNotIn(str(self.beta), calls)
        self.assertEqual(results, self.slow_search("ledger", since="2026-11-15", source="claude"))

    def test_a_current_claude_entry_replaces_extraction(self):
        results, calls = self.extracted("ledger", project="alpha-app", source="claude")
        self.assertEqual([r["id"] for r in results], [ALPHA])
        self.assertEqual(calls, [])
        self.assertEqual(results, self.slow_search("ledger", project="alpha-app", source="claude"))

    def test_the_cache_is_trusted_only_while_the_file_is_unchanged(self):
        # Make the cache wrong about beta's project; while its stamp is current the CLI
        # believes it, which is how this test knows the cache is what decided.
        server._cache[str(self.beta)] = dict(server._cache[str(self.beta)],
                                             project_path="/Users/alice/alpha-app")
        believed = self.search("ledger", project="alpha-app", source="claude")
        self.assertIn(BETA, [r["id"] for r in believed])
        # Once the file grows, the stamp no longer matches and the file is read again.
        with open(self.beta, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(_claude_rows(BETA, "/Users/alice/beta-app", "more", 10)[3]) + "\n")
        results, calls = self.extracted("ledger", project="alpha-app", source="claude")
        self.assertIn(str(self.beta), calls)
        self.assertNotIn(BETA, [r["id"] for r in results])

    def test_a_fresh_process_reads_the_cache_from_disk(self):
        # The CLI starts with nothing in memory; the gate only helps if it loads the file
        # the dashboard wrote.
        expected = self.search("ledger rollback", project="alpha-app")
        server._cache.clear()
        results, calls = self.considered("ledger rollback", project="alpha-app")
        self.assertIn(str(self.beta), server._cache)
        self.assertNotIn(str(self.beta), calls)
        self.assertEqual(results, expected)

    def test_without_a_cache_the_search_reads_every_file_and_agrees(self):
        expected = self.search("ledger rollback", project="app", since="2026-11-01")
        server._cache.clear()
        with mock.patch.object(server, "SCAN_CACHE_FILE", Path(self.tmp.name) / "missing.json"):
            results, calls = self.extracted("ledger rollback", project="app", since="2026-11-01")
        self.assertIn(str(self.beta), calls)
        self.assertEqual(results, expected)

    def test_kimi_is_never_decided_from_the_cache(self):
        # A Kimi session's folder comes from a separate state.json, which can change while
        # wire.jsonl does not. A wrong cached project must not hide the session.
        server._cache[str(self.kimi)] = dict(server._cache[str(self.kimi)],
                                             project_path="/Users/alice/elsewhere")
        self.assertIsNone(cli._current_scan_entry(self.kimi))
        ids = [r["id"] for r in self.search("tests", project="other-app", source="kimi")]
        self.assertIn(KIMI_OTHER, ids)

    def test_codex_is_filtered_by_the_cache_but_still_extracted(self):
        self.assertIsNotNone(cli._current_scan_entry(self.codex))
        real = codex.extract_metadata
        calls = []
        with mock.patch.object(codex, "extract_metadata",
                               side_effect=lambda p: calls.append(str(p)) or real(p)):
            results = self.search("ledger", project="alpha-app", source="codex")
        self.assertEqual([r["id"] for r in results], [CODEX_ID])
        self.assertIn(str(self.codex), calls)

    def test_conversation_identity_is_computed_once_per_search(self):
        real = server._conversation_views
        with mock.patch.object(server, "_conversation_views", side_effect=real) as views:
            results = self.search("ledger rollback")
        self.assertGreaterEqual(len(results), 3)
        self.assertEqual(views.call_count, 1)

    # ---------- the raw-line prefilter ----------

    def test_lines_without_a_term_are_not_parsed(self):
        admits = cli.line_prefilter(["ledger"])
        with mock.patch.object(search_engine, "message_of", wraps=search_engine.message_of) as parsed:
            fast = list(cli.iter_messages(self.alpha, "claude", admits))
        self.assertEqual(parsed.call_count, 2)  # the user and assistant lines that say it
        slow = list(cli.iter_messages(self.alpha, "claude"))
        self.assertEqual(fast, [m for m in slow if m[2] and "ledger" in m[2].lower()])

    def test_line_prefilter_answers_like_lowercased_matching(self):
        admits = cli.line_prefilter(["ledger", "\u624b\u518c"])  # an ASCII and a CJK term
        self.assertTrue(admits('{"text": "LEDGER"}'))
        self.assertTrue(admits('{"text": "\u65b0\u624b\u518c"}'))
        self.assertFalse(admits('{"text": "unrelated"}'))
        # HTML-escaped forms (Project envelopes) count, exactly as in the dashboard.
        self.assertTrue(cli.line_prefilter(["<b>"])('{"text": "&lt;b&gt;"}'))
        # A term with a character JSON escapes cannot be matched by substring.
        self.assertIsNone(cli.line_prefilter(['say"hi']))
        self.assertIsNone(cli.line_prefilter(["back\\slash"]))

    def test_case_stable_characters_cannot_come_from_lowercasing_another(self):
        # _case_stable lets a form skip line.lower(). That is only sound if no other
        # character lowercases into a case-stable one; check the whole Unicode table.
        offenders = []
        for code in range(sys.maxunicode + 1):
            char = chr(code)
            for produced in char.lower():
                if produced != char and cli._case_stable(produced):
                    offenders.append((hex(code), hex(ord(produced))))
        self.assertEqual(offenders, [])

    def test_markdown_split_terms_are_found_by_every_path(self):
        # The CLI reads raw files with its own file and line prefilters; a term Markdown
        # split apart must pass both, and the snippet shows it whole.
        if not server._rg_gap_ok(server._find_ripgrep()):
            self.skipTest("ripgrep 14.1.1 or newer is needed for the gap patterns")
        phrase = "\u4fee\u590d\u6027\u80fd"  # "fix performance" in Chinese
        gamma = "dddddddd-4444-4444-8444-dddddddddddd"
        path = _write_jsonl(self.alpha.parent / f"{gamma}.jsonl",
                            _claude_rows(gamma, "/Users/alice/alpha-app",
                                         "\u4fee\u590d**\u6027\u80fd** and the **re**factor", 21))
        admits = cli.line_prefilter([phrase])
        self.assertTrue(admits(path.read_text(encoding="utf-8").splitlines()[0]))
        for query in (phrase, "refactor", "**re**factor"):
            with self.subTest(query=query):
                hits = self.search(query)
                self.assertEqual([h["id"] for h in hits], [gamma])
                self.assertEqual(hits, self.slow_search(query))
        snippet = self.search(phrase)[0]["snippets"][0]
        self.assertEqual(snippet["role"], "user")
        self.assertIn(phrase, snippet["text"])
        self.assertIn("**re**factor", self.search("**re**factor")[0]["snippets"][0]["text"])

        # Only a file Markdown split the term in gets the full line test; a file holding
        # the term only as written is read with the as-written test, as before.
        delta = "eeeeeeee-5555-4555-8555-eeeeeeeeeeee"
        plain_file = _write_jsonl(self.alpha.parent / f"{delta}.jsonl",
                                  _claude_rows(delta, "/Users/alice/alpha-app", "a refactor plan", 22))
        full_test = {}
        real = search_engine.messages

        def spy(p, source, admits=None, **kwargs):
            full_test[str(p)] = admits is not None and admits('{"text": "**re**factor"}')
            return real(p, source, admits=admits, **kwargs)

        real_job = server._rg_split_job

        def finished_job(*args):
            # The scan normally overlaps the reading; here it is done before the first file.
            job = real_job(*args)
            job.result(wait=True)
            return job

        with mock.patch.object(search_engine, "messages", side_effect=spy), \
                mock.patch.object(server, "_rg_split_job", side_effect=finished_job) as scan:
            hits = self.search("refactor")
        self.assertEqual(sorted(h["id"] for h in hits), sorted([gamma, delta]))
        self.assertEqual(hits, self.slow_search("refactor"))
        self.assertEqual(scan.call_count, 1)
        self.assertTrue(full_test[str(path)])
        self.assertFalse(full_test[str(plain_file)])

        # A scan still running when a file is read leaves that file the full test: slower,
        # never wrong.
        pending = mock.Mock(PENDING=server.RipgrepFiles.PENDING)
        pending.result.return_value = server.RipgrepFiles.PENDING
        full_test.clear()
        with mock.patch.object(search_engine, "messages", side_effect=spy), \
                mock.patch.object(server, "_rg_split_job", return_value=pending):
            self.assertEqual(self.search("refactor"), hits)
        self.assertTrue(full_test[str(plain_file)])
        pending.stop.assert_called_once()

    def test_a_file_changing_under_the_search_is_read_again_then_skipped(self):
        # An agent writing a session can make a read fail ("source changed during
        # indexing"). The file is read once more; if it fails again the search goes on
        # without it and says which file it skipped, instead of failing outright.
        expected = self.search("ledger rollback")
        real = search_engine.messages
        failures = {str(self.alpha): 1}

        def flaky(path, source, **kwargs):
            if failures.get(str(path), 0) > 0:
                failures[str(path)] -= 1
                raise ValueError("Claude source changed during indexing; retry the read")
            return real(path, source, **kwargs)

        with mock.patch.object(search_engine, "messages", side_effect=flaky):
            self.assertEqual(self.search("ledger rollback"), expected)
        failures[str(self.alpha)] = 2
        with mock.patch.object(search_engine, "messages", side_effect=flaky), \
                mock.patch("sys.stderr") as stderr:
            hits = self.search("ledger rollback")
        self.assertEqual([h["id"] for h in hits], [h["id"] for h in expected if h["id"] != ALPHA])
        self.assertIn(str(self.alpha), "".join(c.args[0] for c in stderr.write.call_args_list))

        # Where it really raises: Claude's history index, read for the record's identity.
        # Before, that error escaped the metadata read and ended the whole search.
        real_summary = cli.claude_history.summary

        def changing(path, *args, **kwargs):
            if str(path).endswith(ALPHA + ".jsonl"):
                raise ValueError("Claude source changed during indexing; retry the read")
            return real_summary(path, *args, **kwargs)

        with mock.patch.object(cli.claude_history, "summary", side_effect=changing), \
                mock.patch("sys.stderr"):
            hits = self.search("ledger rollback")
        self.assertEqual([h["id"] for h in hits], [h["id"] for h in expected if h["id"] != ALPHA])

    def test_search_results_match_with_every_shortcut_off(self):
        for query, kwargs in (("ledger rollback", {}),
                              ("rollback", {"role": "user"}),
                              ("noted", {"role": "assistant", "since": "2026-11-01"}),
                              ("tests", {"project": "other-app"})):
            with self.subTest(query=query, **kwargs):
                self.assertEqual(self.search(query, **kwargs), self.slow_search(query, **kwargs))


if __name__ == "__main__":
    unittest.main()
