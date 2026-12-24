"""Scan hot-cache tests."""
from contextlib import closing
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests  # noqa: E402,F401
import server  # noqa: E402
import session_logbook_cli as cli  # noqa: E402


class ScanCacheTestCase(unittest.TestCase):
    def setUp(self):
        pi_patch = mock.patch.object(server.pi_source, "scan_sessions", return_value=[])
        pi_patch.start()
        self.addCleanup(pi_patch.stop)
        self.old_cache = dict(server._cache)
        self.old_truth = dict(server._CWD_TRUTH_MAP)
        self.old_seen = set(server._CWD_INDEX_SEEN)
        self.old_seq = {k: list(v) for k, v in server._CWD_SEQ.items()}
        self.old_stamps = server._CLAUDE_STAMPS
        self.old_saved = server._saved_scan_cache
        self.old_reload = server._reload_scan_cache
        self.old_dirty = server._scan_cache_dirty
        self.old_decode = dict(server._DECODE_DIR_CACHE)
        self.old_codex_index_mtime = server._codex_session_index_mtime_ns
        server._cache.clear()
        server._CWD_TRUTH_MAP.clear()
        server._CWD_INDEX_SEEN.clear()
        server._CWD_SEQ.clear()
        server._CLAUDE_STAMPS = {}
        server._saved_scan_cache = (None, None)
        server._reload_scan_cache = False
        server._DECODE_DIR_CACHE.clear()
        server._codex_session_index_mtime_ns = None
        server._scan_cache_dirty = False

    def tearDown(self):
        server._cache.clear()
        server._cache.update(self.old_cache)
        server._CWD_TRUTH_MAP.clear()
        server._CWD_TRUTH_MAP.update(self.old_truth)
        server._CWD_INDEX_SEEN.clear()
        server._CWD_INDEX_SEEN.update(self.old_seen)
        server._CWD_SEQ.clear()
        server._CWD_SEQ.update({k: list(v) for k, v in self.old_seq.items()})
        server._CLAUDE_STAMPS = self.old_stamps
        server._saved_scan_cache = self.old_saved
        server._reload_scan_cache = self.old_reload
        server._DECODE_DIR_CACHE.clear()
        server._DECODE_DIR_CACHE.update(self.old_decode)
        server._codex_session_index_mtime_ns = self.old_codex_index_mtime
        server._scan_cache_dirty = self.old_dirty

    def _patch_cache_paths(self, root: Path):
        return mock.patch.multiple(
            server,
            SCAN_CACHE_FILE=root / "scan-cache.json",
            SCAN_CACHE_BACKUP_DIR=root / "backups",
        )


class TestScanCachePersistence(ScanCacheTestCase):
    def test_read_only_legacy_import_and_corrupt_database_recovery(self):
        with tempfile.TemporaryDirectory() as td, self._patch_cache_paths(Path(td)):
            server._cache["/tmp/a.jsonl"] = {"id": "a"}
            original = json.dumps(server._scan_cache_payload()).encode()
            legacy = server.SCAN_CACHE_FILE
            db = legacy.with_suffix(".sqlite3")
            legacy.write_bytes(original)
            server._cache.clear()
            self.assertTrue(server.load_scan_cache())
            self.assertEqual(server._cache["/tmp/a.jsonl"], {"id": "a"})
            self.assertFalse(db.exists())

            corrupt = b"Broken SQLite file"
            db.write_bytes(corrupt)
            self.assertTrue(server.load_scan_cache())
            self.assertTrue(server.save_scan_cache())
            self.assertEqual(legacy.read_bytes(), original)
            quarantined, = db.parent.glob("*.corrupt")
            self.assertEqual(quarantined.read_bytes(), corrupt)
            with mock.patch.object(server.scan_cache, "write", side_effect=AssertionError):
                self.assertTrue(server.load_scan_cache())
            self.assertFalse(server._scan_cache_dirty)

    def test_reseed_from_legacy_does_not_read_the_previous_database(self):
        with tempfile.TemporaryDirectory() as td, self._patch_cache_paths(Path(td)):
            server._cache.update({"/tmp/b.jsonl": {"id": "b"}, "/tmp/a.jsonl": {"id": "a"}})
            server._CWD_TRUTH_MAP["/tmp/example"] = "/tmp/example"
            server._CWD_INDEX_SEEN.add("/tmp/example")
            server._CWD_SEQ["/tmp/example"] = ["/tmp/b.jsonl", "/tmp/a.jsonl"]
            server._CLAUDE_STAMPS["/tmp/b.jsonl"] = [1, 2, 3, 4, 5]
            expected = server._scan_cache_payload()
            server.SCAN_CACHE_FILE.write_text(json.dumps(expected), encoding="utf-8")
            server._mark_scan_cache_dirty()
            self.assertTrue(server.save_scan_cache())
            db = server.SCAN_CACHE_FILE.with_suffix(".sqlite3")
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("INSERT INTO entries VALUES (?, ?, ?)",
                             ("cache", "/tmp/obsolete.jsonl", "invalid JSON"))

            self.assertTrue(server.load_scan_cache())
            with mock.patch.object(server.scan_cache, "_read_maps", side_effect=AssertionError):
                self.assertTrue(server.save_scan_cache())
            restored = server.scan_cache.read(db)
            restored.pop("storage_generation")
            self.assertEqual(restored, expected)
            self.assertEqual(list(restored["cache"]), list(expected["cache"]))

    def test_large_cache_serializes_only_the_changed_record_and_retries_failures(self):
        with tempfile.TemporaryDirectory() as td, self._patch_cache_paths(Path(td)):
            server._cache.update({f"/tmp/{i}.jsonl": {"id": i, "preview": "a" * 1024}
                                  for i in range(4000)})
            server._mark_scan_cache_dirty()
            self.assertTrue(server.save_scan_cache())
            db = server.SCAN_CACHE_FILE.with_suffix(".sqlite3")
            key = "/tmp/123.jsonl"
            before = server.scan_cache.read(db)
            server._cache[key] = {"id": 123, "preview": "changed"}
            server._mark_scan_cache_dirty()
            with mock.patch.object(server.scan_cache, "_encode", side_effect=ValueError("cannot serialize")):
                self.assertFalse(server.save_scan_cache())
            self.assertEqual(server.scan_cache.read(db), before)
            self.assertTrue(server._scan_cache_dirty)
            with mock.patch.object(server.scan_cache, "_encode", wraps=server.scan_cache._encode) as encode:
                self.assertTrue(server.save_scan_cache())
            encode.assert_called_once_with(server._cache[key])
            after = server.scan_cache.read(db)
            self.assertEqual(list(after["cache"]), list(before["cache"]))
            self.assertEqual(after["cache"][key], server._cache[key])
            self.assertFalse(server.save_scan_cache())
            db.unlink()
            self.assertTrue(server.save_scan_cache())
            self.assertEqual(server.scan_cache.read(db)["cache"], after["cache"])

    def test_stale_writer_cannot_overwrite_a_newer_commit(self):
        with tempfile.TemporaryDirectory() as td, self._patch_cache_paths(Path(td)):
            key = "/tmp/a.jsonl"
            server._cache[key] = {"id": "a"}
            server._mark_scan_cache_dirty()
            self.assertTrue(server.save_scan_cache())
            db = server.SCAN_CACHE_FILE.with_suffix(".sqlite3")
            previous = server.scan_cache.read(db)
            server.scan_cache.write(db, dict(previous, cache={key: {"id": "new"}}), previous)
            server._cache[key] = {"id": "stale"}
            server._mark_scan_cache_dirty()
            self.assertFalse(server.save_scan_cache())
            self.assertEqual(server.scan_cache.read(db)["cache"][key]["id"], "new")
            self.assertTrue(server._reload_scan_cache)

    def test_cache_round_trip(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with self._patch_cache_paths(root):
                server._cache["/tmp/a.jsonl"] = {
                    "id": "a",
                    "project_path": "/tmp",
                    "jsonl_path": "/tmp/a.jsonl",
                    "mtime": 123.0,
                    "mtime_iso": "2026-01-01T00:00:00+00:00",
                    "size": 10,
                    "recent_msgs": [],
                    "last_stop_reason": None,
                    "user_turn_count": 1,
                    "custom_title": None,
                }
                server._CWD_TRUTH_MAP["-tmp"] = "/tmp"
                server._CWD_INDEX_SEEN.add("/tmp/a.jsonl")
                server._CWD_SEQ["/tmp/a.jsonl"] = ["/tmp"]
                expected = (
                    dict(server._cache),
                    dict(server._CWD_TRUTH_MAP),
                    set(server._CWD_INDEX_SEEN),
                    {k: list(v) for k, v in server._CWD_SEQ.items()},
                    123456789,
                )

                server._codex_session_index_mtime_ns = expected[4]
                server._scan_cache_dirty = True
                self.assertTrue(server.save_scan_cache())
                self.assertFalse((root / "backups").exists())

                server._cache.clear()
                server._CWD_TRUTH_MAP.clear()
                server._CWD_INDEX_SEEN.clear()
                server._CWD_SEQ.clear()
                server._codex_session_index_mtime_ns = None

                self.assertTrue(server.load_scan_cache())
                self.assertEqual(server._cache, expected[0])
                self.assertEqual(server._CWD_TRUTH_MAP, expected[1])
                self.assertEqual(server._CWD_INDEX_SEEN, expected[2])
                self.assertEqual(server._CWD_SEQ, expected[3])
                self.assertEqual(server._codex_session_index_mtime_ns, expected[4])

    def test_schema_version_mismatch_returns_false_and_leaves_globals(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with self._patch_cache_paths(root):
                server.SCAN_CACHE_FILE.write_text(
                    json.dumps({
                        "schema_version": server.CACHE_SCHEMA_VERSION + 1,
                        "cache": {},
                        "cwd_truth_map": {},
                        "cwd_index_seen": [],
                        "cwd_seq": {},
                    }),
                    encoding="utf-8",
                )
                server._cache["sentinel"] = {"id": "sentinel"}
                server._CWD_TRUTH_MAP["encoded"] = "/sentinel"
                server._CWD_INDEX_SEEN.add("seen")
                server._CWD_SEQ["seen"] = ["/sentinel"]
                before = (
                    dict(server._cache),
                    dict(server._CWD_TRUTH_MAP),
                    set(server._CWD_INDEX_SEEN),
                    {k: list(v) for k, v in server._CWD_SEQ.items()},
                )

                self.assertFalse(server.load_scan_cache())
                self.assertEqual(server._cache, before[0])
                self.assertEqual(server._CWD_TRUTH_MAP, before[1])
                self.assertEqual(server._CWD_INDEX_SEEN, before[2])
                self.assertEqual(server._CWD_SEQ, before[3])

    def test_corrupt_file_returns_false_without_crash(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with self._patch_cache_paths(root):
                server.SCAN_CACHE_FILE.write_text("{not-json", encoding="utf-8")
                self.assertFalse(server.load_scan_cache())

    def test_missing_file_returns_false_without_crash(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with self._patch_cache_paths(root):
                self.assertFalse(server.load_scan_cache())


class TestScanCacheIncremental(ScanCacheTestCase):
    def test_same_mtime_and_size_overwrite_invalidates_warm_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            project = root / "projects" / "-tmp-project"
            project.mkdir(parents=True)
            path = project / "a.jsonl"
            path.write_text('{"type":"custom-title","customTitle":"First"}\n', encoding="utf-8")
            with self._patch_cache_paths(root), \
                    mock.patch.object(server, "PROJECTS_DIR", project.parent), \
                    mock.patch.object(server.codex_source, "scan_sessions", return_value=[]), \
                    mock.patch.object(server.ag_source, "scan_sessions", return_value=[]), \
                    mock.patch.object(server.kimi_source, "scan_sessions", return_value=[]), \
                    mock.patch.object(server.devin_source, "scan_sessions", return_value=[]):
                self.assertEqual(server.scan_sessions(force=True)[0]["custom_title"], "First")
                self.assertTrue(server.load_scan_cache())
                self.assertEqual(cli._current_scan_entry(path)["custom_title"], "First")
                old = path.stat()
                path.write_text('{"type":"custom-title","customTitle":"Other"}\n', encoding="utf-8")
                os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
                self.assertIsNone(cli._current_scan_entry(path))
                self.assertEqual(server.scan_sessions()[0]["custom_title"], "Other")

    def _write_session(self, path: Path, cwd: str, text: str):
        path.write_text(
            json.dumps({
                "type": "user",
                "cwd": cwd,
                "timestamp": "2026-01-01T00:00:00Z",
                "message": {"role": "user", "content": text},
            }) + "\n",
            encoding="utf-8",
        )

    def _fake_meta(self, path: Path):
        st = path.stat()
        return {
            "id": path.stem,
            "project_path": "/tmp/project",
            "jsonl_path": str(path),
            "mtime": st.st_mtime,
            "mtime_iso": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            "size": st.st_size,
            "recent_msgs": [],
            "last_stop_reason": None,
            "user_turn_count": 1,
            "custom_title": None,
        }

    def test_changed_mtime_is_reread_and_unchanged_sessions_are_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            project = projects_dir / "-tmp-project"
            project.mkdir(parents=True)
            a = project / "a.jsonl"
            b = project / "b.jsonl"
            self._write_session(a, "/tmp/project", "a1")
            self._write_session(b, "/tmp/project", "b1")
            base = time.time() - 100
            os.utime(a, (base, base))
            os.utime(b, (base, base))

            calls = []

            def fake_extract(path, **kwargs):
                calls.append(Path(path).name)
                return self._fake_meta(Path(path))

            with self._patch_cache_paths(root), \
                    mock.patch.object(server, "PROJECTS_DIR", projects_dir), \
                    mock.patch.object(server.codex_source, "scan_sessions", return_value=[]), \
                    mock.patch.object(server.ag_source, "scan_sessions", return_value=[]), \
                    mock.patch.object(server.kimi_source, "scan_sessions", return_value=[]), \
                    mock.patch.object(server, "extract_metadata", side_effect=fake_extract):
                server.scan_sessions(force=True)
                self.assertCountEqual(calls, ["a.jsonl", "b.jsonl"])

                calls.clear()
                server.scan_sessions(force=False)
                self.assertEqual(calls, [])

                self._write_session(a, "/tmp/project", "a2")
                new_time = base + 50
                os.utime(a, (new_time, new_time))

                server.scan_sessions(force=False)
                self.assertEqual(calls, ["a.jsonl"])

    def test_codex_title_index_change_refreshes_unchanged_transcript(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            transcript = root / "rollout-test.jsonl"
            transcript.write_text("{}\n", encoding="utf-8")
            calls = []
            session_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

            def fake_extract(path):
                calls.append(Path(path).name)
                meta = self._fake_meta(Path(path))
                meta["id"] = session_id
                meta["custom_title"] = "Fallback title"
                return meta

            with self._patch_cache_paths(root), \
                    mock.patch.object(server, "PROJECTS_DIR", root / "no-claude"), \
                    mock.patch.object(server.codex_source, "scan_sessions", return_value=[transcript]), \
                    mock.patch.object(server.codex_source, "extract_metadata", side_effect=fake_extract), \
                    mock.patch.object(server.codex_source, "session_index_mtime_ns", side_effect=[10, 10, 20]), \
                    mock.patch.object(server.codex_source, "session_index_titles", side_effect=[
                        {session_id: "Title 1"}, {session_id: "Title 2"}]), \
                    mock.patch.object(server.codex_source, "is_codex_path", return_value=True), \
                    mock.patch.object(server.ag_source, "scan_sessions", return_value=[]):
                server.scan_sessions(force=True)
                server.scan_sessions(force=False)
                server.scan_sessions(force=False)

            self.assertEqual(calls, ["rollout-test.jsonl"])
            self.assertEqual(server._cache[str(transcript)]["custom_title"], "Title 2")


if __name__ == "__main__":
    unittest.main()
