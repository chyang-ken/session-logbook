"""Codex rollouts compressed to .jsonl.zst read exactly like the plain file they were.

Codex compresses a rollout it has finished writing in place: x.jsonl becomes x.jsonl.zst.
Identity comes from the decompressed session_meta, never the file name; [L#] anchors and
cursors are lines of the decompressed content, so they are the same before and after; and
nothing is ever written to or next to a source file.
"""
import contextlib
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
import server
import session_logbook_cli as cli
from sources import codex as codex_source
from sources import codex_history, history_index, transcript_io
from tests.zstd_fixture import compress, compress_in_place, zstd_available

SID = "abcdabcd-1111-4111-8111-abcdabcdabcd"
PAGED = "dcbadcba-2222-4222-8222-dcbadcbadcba"


def codex_message(role, text):
    kind = "input_text" if role == "user" else "output_text"
    return {"type": "response_item", "payload": {"type": "message", "role": role,
            "content": [{"type": kind, "text": text}]}}


def write_rollout(path, sid, rows, ts, base=None):
    meta = {"id": sid, "cwd": "/Users/alice/my-app", "timestamp": ts}
    if base:
        meta.update(history_base=base, history_mode="paginated", session_id=sid)
    records = [{"type": "session_meta", "payload": meta}, *rows]
    offset = (base or {}).get("end_ordinal_exclusive", 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(dict(r, ordinal=i + offset, timestamp=ts)) + "\n"
                            for i, r in enumerate(records)))
    return path


def forced(overrides):
    return mock.patch.multiple(transcript_io, **overrides) if overrides else contextlib.nullcontext()


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@unittest.skipUnless(zstd_available(), "no zstd compressor on this machine")
class TranscriptIoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.content = b"".join(b'{"n": %d, "text": "%s"}\n' % (i, b"x" * (i % 300))
                                for i in range(5000))
        self.path = Path(self.tmp.name) / "rollout-a.jsonl.zst"
        self.path.write_bytes(compress(self.content))
        transcript_io.clear_cache()
        self.addCleanup(transcript_io.clear_cache)

    def backends(self):
        """Each decompressor this machine has, forced in turn."""
        yield "default", {}
        if transcript_io._libzstd() is not None:
            yield "libzstd", {"_stdlib": lambda: None, "_zstandard": lambda: None}
        none_lib = {"_lib_state": {"done": True, "value": None}}
        if transcript_io._stdlib() is not None:
            yield "compression.zstd", {**none_lib, "_zstandard": lambda: None}
        if transcript_io._zstandard() is not None:
            yield "zstandard", {**none_lib, "_stdlib": lambda: None}
        if transcript_io.zstd_command() is not None:
            yield "zstd command", {**none_lib, "_stdlib": lambda: None, "_zstandard": lambda: None}

    def test_every_backend_reads_the_same_content(self):
        lines = self.content.splitlines(True)
        for name, overrides in self.backends():
            with self.subTest(backend=name):
                transcript_io.clear_cache()
                with forced(overrides):
                    with transcript_io.open_binary(self.path) as f:
                        self.assertEqual(f.read(), self.content)
                    with transcript_io.open_stream(self.path) as f:
                        self.assertEqual([f.readline() for _ in range(3)], lines[:3])
                    with transcript_io.open_stream(self.path) as f:
                        self.assertEqual(list(f), lines)
                    with transcript_io.open_text(self.path) as f:
                        self.assertEqual(f.readline(), lines[0].decode())
                    self.assertEqual(transcript_io.first_line(self.path), lines[0])
                    self.assertEqual(transcript_io.content_size(self.path), len(self.content))

    def test_concatenated_frames_read_as_one_file(self):
        half = len(self.content) // 2
        cut = self.content.index(b"\n", half) + 1
        self.path.write_bytes(compress(self.content[:cut]) + compress(self.content[cut:]))
        for name, overrides in self.backends():
            with self.subTest(backend=name):
                transcript_io.clear_cache()
                with forced(overrides):
                    with transcript_io.open_binary(self.path) as f:
                        self.assertEqual(f.read(), self.content)
                    self.assertEqual(transcript_io.content_size(self.path), len(self.content))

    def test_a_corrupt_file_is_an_unreadable_file(self):
        self.path.write_bytes(compress(self.content)[:200] + b"garbage")
        with self.assertRaises(OSError):
            transcript_io.open_binary(self.path).read()
        self.path.write_bytes(b"not zstd at all\n")
        transcript_io.clear_cache()
        self.assertIsNone(codex_source._read_session_meta(self.path))

    def test_names(self):
        self.assertEqual(transcript_io.logical_stem("/x/rollout-a-1.jsonl.zst"), "rollout-a-1")
        self.assertEqual(transcript_io.logical_stem("/x/rollout-a-1.jsonl"), "rollout-a-1")
        plain = self.path.with_name("rollout-a.jsonl")
        self.assertEqual(transcript_io.current_path(plain), self.path)
        self.assertEqual(transcript_io.current_path(self.path), self.path)


@unittest.skipUnless(zstd_available(), "no zstd compressor on this machine")
class CompressedCodexSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.root = root
        self.day = root / "codex" / "2026" / "01" / "02"
        patches = [
            mock.patch.object(server, "PROJECTS_DIR", root / "claude"),
            mock.patch.object(codex_source, "CODEX_ROOT", root / "codex"),
            mock.patch.object(codex_source, "CODEX_ARCHIVED_ROOT", root / "codex-archive"),
            mock.patch.object(codex_source, "SESSION_INDEX_PATH", root / "codex-index.jsonl"),
            mock.patch.object(codex_source, "_INDEX_CACHE", {"mtime_ns": None, "data": {}}),
            mock.patch.object(server.devin_source, "DEVIN_ROOT", root / "devin"),
            mock.patch.object(cli.pi_source, "PI_SESSIONS_ROOT", root / "no-pi"),
            mock.patch.object(cli.ag_source, "AG_BRAIN", root / "no-ag"),
            mock.patch.object(cli.ag_source, "AG_SUMMARIES", root / "no-summaries.pb"),
            mock.patch.object(cli.ag_source, "_TITLE_CACHE", {"mtime": 0.0, "data": {}}),
            mock.patch.object(cli.kimi_source, "KIMI_SESSIONS_ROOT", root / "no-kimi"),
            mock.patch.object(server, "_cache", {}),
            mock.patch.object(server, "SCAN_CACHE_FILE", root / "scan-cache.json"),
            mock.patch.object(server, "_state", {}),
            mock.patch.object(server, "_state_loaded", True),
            mock.patch.dict("os.environ", {
                "SESSION_LOGBOOK_HISTORY_INDEX": str(root / "history-index.sqlite3"),
                "SESSION_LOGBOOK_SEARCH_TEXT": "off"}),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        transcript_io.clear_cache()
        self.addCleanup(transcript_io.clear_cache)
        self.plain = write_rollout(self.day / f"rollout-2026-01-02T00-00-00-{SID}.jsonl", SID, [
            codex_message("user", "Tune the gramophone before the recital"),
            {"type": "response_item", "payload": {"type": "function_call", "name": "shell",
                                                  "arguments": "{\"cmd\": \"ls\"}", "call_id": "c1"}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1",
                                                  "output": "listing"}},
            codex_message("assistant", "Gramophone tuned"),
            {"type": "event_msg", "payload": {"type": "task_complete"}},
        ], "2026-01-02T00:00:00Z")

    def test_context_is_the_same_before_and_after_compression(self):
        before = cli.render_context(cli.resolve_target(SID))
        compressed = compress_in_place(self.plain)
        transcript_io.clear_cache()
        owner = cli.resolve_target(SID)
        self.assertEqual(owner, compressed)
        after = cli.render_context(owner)
        note = [line for line in after.splitlines() if "A .zst source is zstd-compressed" in line]
        self.assertEqual(len(note), 1)
        self.assertIn("[L2]", after)
        same = (after.replace(note[0] + "\n", "")
                .replace(codex_source.encode_cursor(compressed, 6),
                         codex_source.encode_cursor(self.plain, 6))
                .replace(str(compressed), str(self.plain)))
        self.maxDiff = None
        self.assertEqual(same, before)

    def test_identity_comes_from_the_content_not_the_name(self):
        compressed = compress_in_place(self.plain)
        # A file named for this id that holds another session does not own the id.
        impostor_id = "eeeeeeee-3333-4333-8333-eeeeeeeeeeee"
        impostor = write_rollout(self.day / f"rollout-2026-01-02T00-00-01-{impostor_id}.jsonl",
                                 SID.replace("abcd", "ffff"), [codex_message("user", "other")],
                                 "2026-01-02T00:00:01Z")
        compress_in_place(impostor)
        self.assertEqual(cli.resolve_target(SID), compressed)
        with self.assertRaises(cli.SessionNotFound):
            cli.resolve_target(impostor_id)

    def test_status_search_follow_and_evidence_read_it_without_changing_it(self):
        compressed = compress_in_place(self.plain)
        original = digest(compressed)
        listing = sorted(p.name for p in self.day.iterdir())

        status = cli.status_for(cli.resolve_target(SID))
        self.assertEqual((status["id"], status["total_lines"]), (SID, 6))
        self.assertEqual(status["jsonl_path"], str(compressed))

        hits = cli.search_sessions("gramophone recital", source="codex")
        self.assertEqual([h["id"] for h in hits], [SID])

        # A cursor taken on the plain file before Codex compressed it still resumes there.
        old_cursor = codex_source.encode_cursor(self.plain, 4)
        self.assertEqual(codex_source.resume_cursor(compressed, old_cursor), (4, False))
        followed = cli.render_context(compressed, after_line=old_cursor)
        self.assertIn("SOURCE_CHANGED: false", followed)
        self.assertIn("Gramophone tuned", followed)
        self.assertNotIn("before the recital", followed)
        followed = cli.render_context(compressed, after_line=4, cursor_source_path=str(self.plain))
        self.assertIn("SOURCE_CHANGED: false", followed)

        self.assertIn("Tune the gramophone", cli.read_evidence(compressed, 2, 0, 1000))

        server.scan_sessions(force=True)
        meta = next(m for m in server._cache.values() if m["id"] == SID)
        self.assertEqual((meta["jsonl_path"], meta["size"]), (str(compressed), compressed.stat().st_size))
        self.assertEqual(meta["first_user_msg"], "Tune the gramophone before the recital")

        self.assertEqual(digest(compressed), original)
        self.assertEqual(sorted(p.name for p in self.day.iterdir()), listing)

    def test_long_matching_lines_are_read_in_one_pass(self):
        sid = "fedcfedc-4444-4444-8444-fedcfedcfedc"
        filler = "x" * (server.SEARCH_LONG_LINE_BYTES + 100)
        path = write_rollout(self.day / f"rollout-2026-01-02T03-00-00-{sid}.jsonl", sid, [
            codex_message("user", "first long note " + filler + " gramophone"),
            {"type": "response_item", "payload": {"type": "function_call_output",
                                                  "output": "gramophone " + filler}},
            codex_message("assistant", "second long note gramophone " + filler),
        ], "2026-01-02T03:00:00Z")
        compressed = compress_in_place(path)
        with mock.patch.object(server, "_codex_long_line", side_effect=AssertionError), \
                mock.patch.object(server, "_codex_long_lines",
                                  wraps=server._codex_long_lines) as batched:
            hits = cli.search_sessions("gramophone", source="codex")
        self.assertIn(sid, [h["id"] for h in hits])
        # All three long matching lines of the compressed file came from one read.
        calls = [c for c in batched.call_args_list if c.args[0] == str(compressed)]
        self.assertEqual(len(calls), 1, batched.call_args_list)
        self.assertEqual(len(calls[0].args[1]), 3)

    def test_a_compressed_page_still_continues_into_the_plain_one(self):
        first = write_rollout(self.day / f"rollout-2026-01-02T01-00-00-{PAGED}.jsonl", PAGED,
                              [codex_message("user", "Inherited goal: build the orchard index"),
                               codex_message("assistant", "Started")], "2026-01-02T01:00:00Z")
        prefix = codex_history.read_segment(first)[0]
        second = write_rollout(self.day / f"rollout-2026-01-02T02-00-00-{PAGED}.jsonl", PAGED,
                               [codex_message("user", "Continued page request")],
                               "2026-01-02T02:00:00Z",
                               base={"thread_id": PAGED, "end_ordinal_exclusive": 3,
                                     "end_byte_offset": prefix[-1]["end"]})
        before = codex_history.resolve(second)
        compressed = compress_in_place(first)
        transcript_io.clear_cache()
        after = codex_history.resolve(second)
        self.assertTrue(after["complete"], after["issues"])
        self.assertEqual([(r["line"], r["record"]) for r in after["records"]],
                         [(r["line"], r["record"]) for r in before["records"]])
        self.assertEqual({r["path"] for r in after["records"]}, {str(compressed), str(second)})
        plan = history_index.plan(second, codex_history.resolve)
        self.assertEqual([s["path"] for s in plan["segments"]], [str(compressed), str(second)])
        self.assertEqual([h["id"] for h in cli.search_sessions("orchard index", source="codex")],
                         [PAGED])
        page_alias = transcript_io.logical_stem(compressed)
        self.assertTrue(page_alias.endswith(PAGED))


if __name__ == "__main__":
    unittest.main()
