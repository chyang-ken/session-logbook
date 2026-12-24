"""Measure transcript bytes through the ordinary list scan on synthetic Claude sessions."""
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
import server


def row(**fields):
    return json.dumps(fields, separators=(",", ":")).encode() + b"\n"


def padded(data, size):
    return data.rstrip(b"\n").ljust(size - 1, b" ") + b"\n"


APPEND = padded(row(type="user", cwd="/tmp/app", timestamp="2026-01-02T00:00:00Z",
                    message={"content": "new request"}), 157)


class CountReads:
    def __init__(self, stream):
        self.stream = stream
        self.count = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.stream.close()

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def __iter__(self):
        return iter(self.readline, b"")

    def readline(self, *args):
        data = self.stream.readline(*args)
        self.count += len(data)
        return data

    def read(self, *args):
        data = self.stream.read(*args)
        self.count += len(data)
        return data


class ClaudeAppendTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        stack = ExitStack()
        self.addCleanup(stack.close)
        project = root / "projects" / "-tmp-app"
        project.mkdir(parents=True)
        self.path = project / "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa.jsonl"
        for mod, fields in (
            (server, dict(PROJECTS_DIR=project.parent, STATE_FILE=root/"state.json",
                          SCAN_CACHE_FILE=root/"cache.json", SCAN_CACHE_BACKUP_DIR=root/"backups",
                          _cache={}, _CLAUDE_STAMPS={}, _CLAUDE_CURSORS={}, _CWD_SEQ={},
                          _CWD_TRUTH_MAP={}, _DECODE_DIR_CACHE={}, _CWD_INDEX_SEEN=set(),
                          _saved_scan_cache=(None, None), _reload_scan_cache=False,
                          _cache_generation=0, _scan_cache_dirty=False, _search_snapshot=[],
                          _last_scan_at=0, _last_scan_result=None, _codex_session_index_mtime_ns=None)),
            (server.codex_source, dict(CODEX_ROOT=root/"codex", CODEX_ARCHIVED_ROOT=root/"archive",
                                       SESSION_INDEX_PATH=root/"index")),
            (server.claude_desktop, dict(DESKTOP_ROOT=root/"desktop")),
            (server.ag_source, dict(AG_ROOT=root/"ag", AG_BRAIN=root/"brain",
                                    AG_SUMMARIES=root/"summaries", scan_sessions=lambda: [])),
            (server.kimi_source, dict(KIMI_HOME=root/"kimi", KIMI_SESSIONS_ROOT=root/"kimi-sessions")),
            (server.pi_source, dict(PI_SESSIONS_ROOT=root/"pi")),
            (server.devin_source, dict(DEVIN_ROOT=root/"devin")),
        ):
            stack.enter_context(mock.patch.multiple(mod, **fields))
        stack.enter_context(mock.patch.dict(os.environ, {
            "SESSION_LOGBOOK_HISTORY_INDEX": str(root/"history.sqlite3"),
            "SESSION_LOGBOOK_SEARCH_TEXT": str(root/"text"),
            "SESSION_LOGBOOK_EVENTS": str(root/"events.sqlite3"),
        }))

    def seed(self, rows=64):
        opener = padded(row(type="user", sessionId=self.path.stem, cwd="/tmp/app",
                            uuid="old-id", timestamp="2026-01-01T00:00:00Z",
                            message={"content": "opening request"}), 16543)
        noise = padded(row(type="progress", cwd="/tmp/app/src"), 16543)
        with self.path.open("wb") as stream:
            stream.write(opener)
            for _ in range(rows - 1):
                stream.write(noise)

    def append(self, data):
        with self.path.open("ab") as stream:
            stream.write(data)

    def scan(self, force=False):
        reads = []

        def counted(path, *args, **kwargs):
            stream = open(path, *args, **kwargs)
            if Path(path) == self.path:
                stream = CountReads(stream)
                reads.append(stream)
            return stream

        with mock.patch.object(server, "open", counted), mock.patch.object(Path, "open", counted):
            item, = server.scan_sessions(force=force)
        return item, sum(stream.count for stream in reads)

    def test_append_read_volume_is_independent_of_old_history(self):
        for length in (512, 5120):
            with self.subTest(rows=length):
                self.seed(length)
                _, cold = self.scan(force=True)
                self.assertGreaterEqual(cold, self.path.stat().st_size)
                self.assertEqual(self.scan()[1], 0)
                self.append(APPEND)
                item, count = self.scan()
                self.assertLessEqual(count, server.TAIL_BUFFER + 6 * 4096 + len(APPEND))
                self.assertEqual(self.scan()[1], 0)
                self.assertEqual(item, self.scan(force=True)[0])
                self.assertEqual(item["project_path"], "/tmp/app")
                self.assertEqual(item["head_session_id"], self.path.stem)
                self.assertEqual(item["user_turn_count"], 2)
                self.assertFalse(item["single_turn"])
                self.assertEqual(item["recent_msgs"][0]["text"], "opening request")
                self.assertEqual(item["recent_msgs"][-1]["text"], "new request")

    def test_nested_fork_keeps_its_direct_parent_without_rereading_inherited_rows(self):
        grandparent = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
        parent = "ffffffff-ffff-ffff-ffff-ffffffffffff"
        with self.path.open("wb") as stream:
            stream.write(row(type="user", sessionId=grandparent, message={"content": "shared"}))
            inherited = padded(row(type="progress", sessionId=parent), 8192)
            for _ in range(256):
                stream.write(inherited)
        self.scan(force=True)
        self.append(row(type="user", sessionId=self.path.stem, message={"content": "branch"}))
        item, count = self.scan()
        self.assertEqual(item["copied_from_record_id"], parent)
        self.assertLess(count, server.TAIL_BUFFER + 32 * 1024)
        self.assertEqual(item, self.scan(force=True)[0])

    def test_fallbacks(self):
        for scenario in ("replace", "truncate", "same size", "rewrite sampled prefix and grow",
                         "missing cursor", "new compaction"):
            with self.subTest(scenario=scenario):
                self.seed()
                self.scan(force=True)
                size = self.path.stat().st_size
                if scenario == "replace":
                    clone = self.path.with_suffix(".new")
                    clone.write_bytes(self.path.read_bytes() + APPEND)
                    clone.replace(self.path)
                elif scenario == "truncate":
                    with self.path.open("rb+") as stream:
                        stream.truncate(size // 2)
                elif scenario.startswith("rewrite") or scenario == "same size":
                    before = self.path.stat()
                    with self.path.open("rb+") as stream:
                        stream.seek(self.path.read_bytes().index(b"opening"))
                        stream.write(b"changed")
                    if scenario == "same size":
                        os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
                    else:
                        self.append(APPEND)
                elif scenario == "missing cursor":
                    # A restored warm cache has metadata but no process-local cursor.
                    self.assertTrue(server.load_scan_cache())
                    self.append(APPEND)
                else:
                    self.append(row(subtype="compact_boundary", logicalParentUuid="old-id"))
                    self.append(row(subtype="compact_boundary", logicalParentUuid="another-file"))
                item, count = self.scan()
                self.assertGreaterEqual(count, self.path.stat().st_size)
                self.assertEqual(item, self.scan(force=True)[0])
                if scenario == "new compaction":
                    self.assertEqual(item["compaction_parent_uuids"], ["another-file"])
                if scenario.startswith("rewrite") or scenario == "same size":
                    self.assertEqual(item["recent_msgs"][0]["text"], "changed request")

    def test_split_line_replays_from_last_newline(self):
        self.seed()
        self.scan()
        self.append(APPEND[:47])
        incomplete, count = self.scan()
        cursor = server._CLAUDE_CURSORS[str(self.path)]
        self.assertEqual(cursor.offset, self.path.stat().st_size - 47)
        self.assertLess(count, self.path.stat().st_size)
        self.assertTrue(incomplete["single_turn"])
        self.append(APPEND[47:])
        item, count = self.scan()
        self.assertLess(count, self.path.stat().st_size)
        self.assertEqual(item, self.scan(force=True)[0])
        self.assertFalse(item["single_turn"])

    def test_head_scan_limit_and_cwd_sequence_survive_an_append(self):
        noise = padded(row(type="progress", cwd="/tmp/app"), 2048)
        self.path.write_bytes(noise * 500 + APPEND)
        self.scan()
        self.append(row(type="custom-title", customTitle="Synthetic session"))
        self.append(row(type="progress", cwd="/tmp/app/.claude/worktrees/new"))
        self.append(noise.replace(b"/tmp/app", b"/tmp/app/.claude/worktrees/new") * 180)
        item, count = self.scan()
        self.assertLess(count, self.path.stat().st_size)
        self.assertEqual(item["project_path"], "/tmp/app/.claude/worktrees/new")
        self.assertEqual(item["custom_title"], "Synthetic session")
        self.assertEqual(item["recent_msgs"], [])
        self.assertEqual(item, self.scan(force=True)[0])

    def test_valid_unterminated_title_is_provisional(self):
        self.seed()
        self.scan()
        self.append(row(type="custom-title", customTitle="Provisional").rstrip(b"\n"))
        self.assertEqual(self.scan()[0]["custom_title"], "Provisional")
        self.append(b"!\n")
        item, _ = self.scan()
        self.assertIsNone(item["custom_title"])
        self.assertEqual(item, self.scan(force=True)[0])
