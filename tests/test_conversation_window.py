"""A conversation saved as several files, read as one window (sources/claude_window.py).

All fixtures are synthetic: invented uuids, an invented project path, invented text.

The fixture is a three-file Claude Desktop conversation shaped like the real ones:
- F1 asks two questions, then a third that the next file does not carry over;
- F2 opens with a copy of F1's first two turns, sends the third question again with one
  character changed, and asks a fourth;
- F3 opens with a copy that reaches back past F2 into F1, continues a turn with an assistant
  row before any user row of its own, and asks a fifth question.
"""
import json
import re
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

import tests
import server
import session_logbook_cli as cli
from sources import anchored_transcript, claude_desktop, claude_window, handoff

R1 = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
R2 = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"
R3 = "cccccccc-3333-4333-8333-cccccccccccc"
LONE = "dddddddd-4444-4444-8444-dddddddddddd"
CONVERSATION = "local_eeeeeeee-5555-4555-8555-eeeeeeeeeeee"
CWD = "/Users/alice/my-app"
SLUG = "-Users-alice-my-app"


def row(kind, text, sec, sid, uuid, parent=None):
    value = {"type": kind, "timestamp": f"2026-08-20T10:{sec // 60:02d}:{sec % 60:02d}Z",
             "cwd": CWD, "sessionId": sid, "uuid": uuid, "parentUuid": parent}
    if kind == "user":
        value["message"] = {"role": "user", "content": text}
    else:
        value["message"] = {"role": "assistant", "content": [{"type": "text", "text": text}],
                            "stop_reason": "end_turn"}
    return value


def copy(rows, sid):
    """A rewind re-stamps every copied row with the new file's session id."""
    return [dict(r, sessionId=sid) for r in rows]


F1_SHARED = [row("user", "First question about the orchard", 1, R1, "u-q1"),
             row("assistant", "First answer", 2, R1, "u-a1", "u-q1"),
             row("user", "Second question about the quince module", 3, R1, "u-q2", "u-a1"),
             row("assistant", "Second answer", 4, R1, "u-a2", "u-q2")]
F1_TAIL = [row("user", "Please tidy the orchard fixtures now", 5, R1, "u-q3", "u-a2"),
           row("assistant", "Started tidying", 6, R1, "u-a3", "u-q3")]
F2_OWN = [row("user", "Please tidy the orchard fixtures now!", 10, R2, "u-q3b", "u-a2"),
          row("assistant", "Tidied", 11, R2, "u-a3b", "u-q3b"),
          row("user", "Fourth question about pears", 12, R2, "u-q4", "u-a3b"),
          row("assistant", "Fourth answer", 13, R2, "u-a4", "u-q4")]
F3_OWN = [row("assistant", "Continuing where the fourth answer stopped", 20, R3, "u-a4c", "u-a4"),
          row("user", "Fifth question about plums", 21, R3, "u-q5", "u-a4c"),
          row("assistant", "Fifth answer", 22, R3, "u-a5", "u-q5")]
FILES = {
    R1: F1_SHARED + F1_TAIL,
    R2: copy(F1_SHARED, R2) + F2_OWN,
    R3: copy(F1_SHARED, R3) + copy(F2_OWN, R3) + F3_OWN,
}


def write(directory, sid, rows):
    path = directory / f"{sid}.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


class WindowFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.directory = self.root / "projects" / SLUG
        self.directory.mkdir(parents=True)
        self.paths = {sid: write(self.directory, sid, rows) for sid, rows in FILES.items()}
        claude_window._CACHE.clear()

    def window(self):
        return claude_window.build([
            {"id": R1, "relation": None, "path": self.paths[R1]},
            {"id": R2, "relation": "rewind", "path": self.paths[R2]},
            {"id": R3, "relation": "rewind", "path": self.paths[R3]},
        ])


class ClassificationTests(WindowFixture):
    def test_the_copied_opening_is_inherited_from_the_file_that_first_holds_it(self):
        w = self.window()
        self.assertEqual(sorted(w.roles[1].values()), ["inherited"] * 4)
        self.assertEqual(set(w.origins[1].values()), {1})
        # F3's opening reaches back past F2: the first four rows come from F1, the rest from F2.
        self.assertEqual([w.origins[2][line] for line in sorted(w.origins[2])], [1] * 4 + [2] * 4)

    def test_what_the_next_file_did_not_carry_over_is_marked_and_nothing_else(self):
        w = self.window()
        self.assertEqual([w.role(0, line) for line in range(1, 7)],
                         ["own"] * 4 + ["not_carried"] * 2)
        self.assertNotIn("not_carried", w.roles[1].values())

    def test_every_record_appears_exactly_once_across_the_window(self):
        w = self.window()
        seen = {}
        for k, value in enumerate(w.values):
            for r in value["rows"]:
                if w.role(k, r["line"]) != "inherited":
                    seen.setdefault(r["uuid"], []).append(k)
        self.assertTrue(all(len(parts) == 1 for parts in seen.values()), seen)
        self.assertEqual(len(seen), len({r["uuid"] for rows in FILES.values() for r in rows}))

    def test_user_turns_exclude_the_copy_and_the_tail_and_number_across_the_window(self):
        w = self.window()
        self.assertEqual(w.user_turns, [2, 2, 1])
        self.assertEqual(w.offsets, [0, 2, 4])
        facts = w.manifest(CONVERSATION)
        self.assertEqual(facts["totals"]["user_turns"], 5)
        self.assertEqual([p["first_turn_number"] for p in facts["parts"]], [1, 3, 5])
        self.assertEqual(facts["parts"][1]["first_message"], "Please tidy the orchard fixtures now!")

    def test_a_seam_reports_the_dropped_tail_and_a_near_copy_sent_again(self):
        first, second = self.window().seams
        self.assertTrue(first["proven"])
        self.assertEqual((first["not_carried_user_turns"], first["not_carried_rows"]), (1, 2))
        self.assertEqual((first["not_carried_first_line"], first["not_carried_last_line"]), (5, 6))
        self.assertTrue(first["resent"])
        self.assertTrue(first["has_reply"])
        self.assertEqual(first["repeated_rows"], 4)
        self.assertTrue(second["proven"])
        self.assertEqual(second["not_carried_rows"], 0)

    def test_a_seam_with_no_shared_record_is_unproven_and_claims_nothing(self):
        lone = write(self.directory, LONE, [row("user", "Unrelated", 1, LONE, "u-lone")])
        w = claude_window.build([{"id": R1, "relation": None, "path": self.paths[R1]},
                                 {"id": LONE, "relation": "continuation", "path": lone}])
        self.assertFalse(w.seams[0]["proven"])
        self.assertEqual(w.roles[0], {})
        self.assertIn("cannot be determined", w.describe_seam(w.seams[0]))

    def test_a_copy_whose_content_changed_stays_visible_and_is_reported(self):
        changed = copy(F1_SHARED, R2)
        changed[0] = dict(changed[0], message={"role": "user", "content": "Edited first question"})
        path = write(self.directory, R2, changed + F2_OWN)
        w = claude_window.build([{"id": R1, "relation": None, "path": self.paths[R1]},
                                 {"id": R2, "relation": "rewind", "path": path}])
        self.assertEqual(w.role(1, 1), "own")
        self.assertEqual(w.issues, [{"reason": "content_conflict", "part": 2, "line": 1, "first_part": 1}])


class ParallelAndCacheTests(WindowFixture):
    def test_a_tail_written_after_the_next_file_began_stays_visible_as_parallel(self):
        # The older file keeps going after the newer one already started: two live branches,
        # not a rewind. Nothing is folded away and the seam says so.
        late_tail = [row("user", "Kept going in the older file", 30, R1, "u-late", "u-a2"),
                     row("assistant", "Still here", 31, R1, "u-late-a", "u-late")]
        older = write(self.directory, R1, F1_SHARED + late_tail)
        w = claude_window.build([{"id": R1, "relation": None, "path": older},
                                 {"id": R2, "relation": "compaction-continuation", "path": self.paths[R2]}])
        self.assertNotIn("not_carried", w.roles[0].values())
        seam = w.seams[0]
        self.assertTrue(seam["parallel"])
        self.assertEqual((seam["parallel_user_turns"], seam["not_carried_user_turns"]), (1, 0))
        self.assertEqual(w.user_turns[0], 3)
        self.assertIn("kept going beside it", w.describe_seam(seam))
        self.assertIn("Kept going in the older file", w.render_anchored())

    def test_a_tail_written_before_the_next_file_began_is_not_parallel(self):
        self.assertFalse(self.window().seams[0]["parallel"])

    def test_the_web_header_lists_files_without_local_paths(self):
        w = self.window()
        self.assertIn(str(self.paths[R1].resolve()), w.header(CONVERSATION))
        self.assertNotIn(str(self.root), w.header(CONVERSATION, with_paths=False))
        self.assertIn(f"# FILE F1: {R1}", w.header(CONVERSATION, with_paths=False))
        with mock.patch.object(server, "HANDOFF_WEB_BUDGET", 2_000):
            text, _ = server.window_handoff_text(w, CONVERSATION, "web")
        self.assertNotIn(str(self.root), text)
        text, _ = server.window_handoff_text(w, CONVERSATION, "web")
        self.assertNotIn(str(self.root), text)

    def test_a_growing_file_replaces_its_window_instead_of_adding_one(self):
        first = self.window()
        with self.paths[R3].open("a") as stream:
            stream.write(json.dumps(row("user", "A sixth question", 40, R3, "u-q6", "u-a5")) + "\n")
        second = self.window()
        self.assertIsNot(first, second)
        self.assertEqual(second.user_turns, [2, 2, 2])
        self.assertEqual(len(claude_window._CACHE), 1)
        self.assertIs(self.window(), second)


class RenderingTests(WindowFixture):
    def test_the_anchored_body_names_a_file_for_every_anchor(self):
        body = self.window().render_anchored()
        banners = [line for line in body.splitlines() if anchored_transcript.USER_TURN_RE.match(line)]
        self.assertEqual([re.search(r"\[U(\d+)\]", b).group(1) for b in banners], ["1", "2", "3", "4", "5"])
        self.assertEqual([b.rstrip("━ ").rsplit("· ", 1)[1] for b in banners], ["F1", "F1", "F2", "F2", "F3"])
        # F3's first own row continues a turn whose banner belongs to F2, so it names F3 itself.
        self.assertIn("[F3:L9] ASSISTANT: Continuing where the fourth answer stopped", body)
        self.assertNotIn("Started tidying", body)          # not carried over
        self.assertEqual(body.count("First answer"), 1)     # the copies are left out

    def test_anchors_survive_fitting_and_turn_slicing(self):
        w = self.window()
        body = w.header(CONVERSATION) + "\n\n" + w.render_anchored()
        fitted, info = handoff.fit(body, 1_500)
        self.assertEqual(info["mode"], "compacted")
        # Every [L#] that survives sits under a turn banner naming its file; a row from another
        # file carries its own [F<k>:L#]. Fitting may drop turns, never the file a line belongs to.
        banner_file = None
        for line in fitted.splitlines():
            if anchored_transcript.USER_TURN_RE.match(line):
                banner_file = re.search(r"· (F\d+) ━", line).group(1)
            elif re.match(r"^\[L\d+\]", line):
                self.assertIsNotNone(banner_file, line)
        sliced, notes = anchored_transcript.slice_from_turn(w.render_anchored(), first_turn=5)
        self.assertIn("[U5]", sliced)
        self.assertIn("· F3", sliced)
        self.assertEqual(handoff.strip_anchors("[F3:L9] ASSISTANT: x [L4] y"), "ASSISTANT: x y")

    def test_the_header_lists_every_file_and_seam(self):
        header = self.window().header(CONVERSATION)
        self.assertIn(f"# CONVERSATION_ID: {CONVERSATION}", header)
        self.assertIn("# WINDOW: 3 files, 5 user turns", header)
        self.assertIn(f"# FILE F1: {R1}", header)
        self.assertIn(f"# FILE F3 (current): {R3}", header)
        self.assertIn("U3-U4", header)
        self.assertIn("F1 L5-L6 (1 user turn) was not carried into F2, and the message was sent again", header)
        self.assertIn("Everything in F2 was carried over.", header)

    def test_markdown_for_people_keeps_the_tail_under_its_own_heading(self):
        text = server.window_markdown(self.window(), CONVERSATION)
        self.assertIn("# File 1 of 3", text)
        self.assertIn("## NOT CARRIED INTO THE NEXT FILE", text)
        self.assertIn("Started tidying", text)
        self.assertEqual(text.count("First answer"), 1)
        web = server.window_markdown(self.window(), CONVERSATION, include_not_carried=False)
        self.assertNotIn("Started tidying", web)

    def test_the_web_handoff_shrinks_with_one_header_for_every_file(self):
        w = self.window()
        with mock.patch.object(server, "HANDOFF_WEB_BUDGET", 2_000):
            text, info = server.window_handoff_text(w, CONVERSATION, "web")
        self.assertLessEqual(len(text), 2_000)
        self.assertIn("saved as 3 files", text)
        self.assertNotIn("[F3:L", text)
        self.assertNotRegex(text, r"\[L\d+\]")


class ApiFixture(WindowFixture):
    def setUp(self):
        super().setUp()
        write(self.directory, LONE, [row("user", "A lone question", 1, LONE, "u-lone"),
                                     row("assistant", "A lone answer", 2, LONE, "u-lone-a", "u-lone")])
        self.descriptors = self.root / "descriptors"
        (self.descriptors / "account" / "organization").mkdir(parents=True)
        edge = lambda p, c: {"parent": p, "child": c, "forkPoint": "u-a2", "at": 100, "cwd": CWD}
        (self.descriptors / "account" / "organization" / "local_one.json").write_text(json.dumps(
            {"sessionId": CONVERSATION, "cliSessionId": R3, "cwd": CWD, "priorCliSessionIds": [R1, R2],
             "rewindEdges": [edge(R1, R2), edge(R2, R3)]}))
        self.state = {}
        patches = [
            mock.patch.object(server, "PROJECTS_DIR", self.root / "projects"),
            mock.patch.object(server, "STATE_FILE", self.root / "state.json"),
            mock.patch.object(server, "SCAN_CACHE_FILE", self.root / "scan-cache.json"),
            mock.patch.object(server, "_state", self.state),
            mock.patch.object(server, "_state_loaded", True),
            mock.patch.object(claude_desktop, "DESKTOP_ROOT", self.descriptors),
            mock.patch.object(server.codex_source, "scan_sessions", return_value=[]),
            mock.patch.object(server.codex_source, "CODEX_ROOT", self.root / "no-codex"),
            mock.patch.object(server.codex_source, "CODEX_ARCHIVED_ROOT", self.root / "no-codex-archive"),
            mock.patch.object(server.codex_source, "SESSION_INDEX_PATH", self.root / "no-codex-index"),
            mock.patch.object(server.ag_source, "AG_ROOT", self.root / "no-ag"),
            mock.patch.object(server.ag_source, "AG_BRAIN", self.root / "no-ag-brain"),
            mock.patch.object(server.ag_source, "scan_sessions", return_value=[]),
            mock.patch.object(server.pi_source, "PI_SESSIONS_ROOT", self.root / "no-pi"),
            mock.patch.object(server.pi_source, "scan_sessions", return_value=[]),
            mock.patch.object(server.kimi_source, "KIMI_HOME", self.root / "no-kimi"),
            mock.patch.object(server.kimi_source, "KIMI_SESSIONS_ROOT", self.root / "no-kimi-sessions"),
            mock.patch.object(server.kimi_source, "scan_sessions", return_value=[]),
            mock.patch.object(server.devin_source, "DEVIN_ROOT", self.root / "no-devin"),
            mock.patch.object(server.devin_source, "scan_sessions", return_value=[]),
            mock.patch.dict(server._cache, {}, clear=True),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        server._conversation_memo.update(generation=None, at=0.0, index={}, by_record={})
        server._COMPACTION_UUID_OWNERS.clear()
        server.scan_sessions(force=True)


class HttpTests(ApiFixture):
    def setUp(self):
        super().setUp()
        self.httpd = tests.HandlerServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        patch = mock.patch.object(server, "PORT", self.port)
        patch.start()
        self.addCleanup(patch.stop)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def fetch(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as r:
            return r.read().decode("utf-8"), dict(r.headers)

    def get(self, path):
        return json.loads(self.fetch(path)[0])

    def test_the_window_lists_every_file_and_says_which_one_was_addressed(self):
        manifest = self.get(f"/api/sessions/{CONVERSATION}/window")
        self.assertEqual([p["id"] for p in manifest["parts"]], [R1, R2, R3])
        self.assertEqual(manifest["addressed_part"], 3)
        self.assertEqual(self.get(f"/api/sessions/{R1}/window")["addressed_part"], 1)
        with self.assertRaises(urllib.error.HTTPError):
            self.get(f"/api/sessions/{LONE}/window")

    def test_reader_turns_carry_the_window_tags_and_a_lone_session_is_untouched(self):
        current = self.get(f"/api/sessions/{CONVERSATION}/conversation")
        self.assertEqual(current["window"], {"part": 3, "parts": 3})
        roles = [(t.get("window_role"), t.get("window_origin")) for t in current["turns"]]
        self.assertEqual(roles[:8], [("inherited", 1)] * 4 + [("inherited", 2)] * 4)
        self.assertTrue(all("line" not in t for t in current["turns"]))
        first = self.get(f"/api/sessions/{R1}/conversation")
        self.assertEqual([t.get("window_role") for t in first["turns"]][-2:], ["not_carried"] * 2)
        lone = self.get(f"/api/sessions/{LONE}/conversation")
        self.assertNotIn("window", lone)
        self.assertTrue(all(set(t) <= {"type", "text", "ts"} for t in lone["turns"]), lone["turns"])

    def test_a_window_id_exports_the_whole_window_and_a_record_id_one_file(self):
        whole, headers = self.fetch(f"/api/sessions/{CONVERSATION}/transcript")
        self.assertIn("# File 3 of 3 (current)", whole)
        self.assertIn("Started tidying", whole)
        one, _ = self.fetch(f"/api/sessions/{R3}/transcript")
        self.assertTrue(one.startswith(f"# Session {R3}"))
        scoped, _ = self.fetch(f"/api/sessions/{CONVERSATION}/transcript?scope=record")
        self.assertTrue(scoped.startswith(f"# Session {R3}"))
        widened, _ = self.fetch(f"/api/sessions/{R1}/transcript?scope=window")
        self.assertIn("# File 1 of 3", widened)
        anchored, _ = self.fetch(f"/api/sessions/{CONVERSATION}/anchored")
        self.assertIn("CONVERSATION WINDOW", anchored)
        web, headers = self.fetch(f"/api/sessions/{CONVERSATION}/handoff?for=web")
        self.assertEqual(headers["X-Window-Parts"], "3")
        _, headers = self.fetch(f"/api/sessions/{LONE}/handoff?for=web")
        self.assertEqual(headers["X-Window-Parts"], "1")


class CliTests(ApiFixture):
    def args(self, *argv):
        return cli.parse_args(list(argv))

    def test_a_window_id_reads_the_whole_conversation_and_keeps_the_cursor_contract(self):
        self.assertTrue(cli.wants_whole_window(self.args("context", CONVERSATION), CONVERSATION))
        text = cli.render_window_context(CONVERSATION)
        self.assertIn("# READ_SCOPE: whole conversation, 3 files (F1-F3)", text)
        self.assertIn(f"# SESSION_ID: {R3}", text)
        self.assertIn(f"# CURSOR_SOURCE_PATH: {self.paths[R3].resolve()}", text)
        self.assertIn(f"# NEXT_CURSOR: L{len(FILES[R3])}", text)
        self.assertEqual(text.count("First answer"), 1)
        self.assertIn("[U5]", text)
        tail = cli.render_window_context(CONVERSATION, last_turns=1)
        self.assertIn("# TURN_SLICE: U5-U5", tail)

    def test_native_handoff_uses_window_roles_and_physical_file_anchors(self):
        with self.paths[R3].open("a") as stream:
            for entry in [dict(row("system", "", 50, R3, "cut"), subtype="compact_boundary"),
                          dict(row("user", "client summary", 51, R3, "summary"), isCompactSummary=True),
                          row("user", "continue please", 52, R3, "after")]:
                stream.write(json.dumps(entry) + "\n")
        out = cli.render_window_context(CONVERSATION, handoff_budget=30000)
        self.assertEqual(out.count("First question about the orchard"), 1)
        self.assertNotIn("Started tidying", out)
        self.assertIn("[F1:L1] USER: First question", out)
        self.assertIn(f"[F3:L{len(FILES[R3])+2}] SUMMARY: client summary", out)
        self.assertIn(f"# NEXT_CURSOR: L{len(FILES[R3])+3}", out)
        self.assertIn(f"# FILE F3: {self.paths[R3].resolve()}", out)
        self.assertIn("# SEAM:", out)

    def test_a_whole_conversation_handoff_keeps_the_file_list_and_the_cursor(self):
        import contextlib
        import io
        # Grow the current file until the window no longer fits the budget.
        with self.paths[R3].open("a") as stream:
            for i in range(80):
                stream.write(json.dumps(row("user", f"Plum question {i} " + "detail " * 70,
                                            100 + i, R3, f"u-x{i}")) + "\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["context", CONVERSATION, "--handoff", "--budget", "30000"])
        text = out.getvalue()
        self.assertEqual(code, 0)
        self.assertLessEqual(len(text), 30_001)
        for expected in ("# FILE F1:", "# FILE F3 (current):", "# SEAM: F2 starts a new file",
                         "# READ_SCOPE: whole conversation", "# HANDOFF: compacted",
                         "# NEXT_CURSOR: L", "# CURSOR_SOURCE_PATH:"):
            self.assertIn(expected, text)

    def test_a_cursor_a_record_id_or_the_opt_out_reads_one_file(self):
        self.assertFalse(cli.wants_whole_window(self.args("context", R3), R3))
        self.assertFalse(cli.wants_whole_window(self.args("context", CONVERSATION, "--current-record"), CONVERSATION))
        self.assertFalse(cli.wants_whole_window(self.args("context", CONVERSATION, "--after-line", "4"), CONVERSATION))
        self.assertFalse(cli.wants_whole_window(self.args("follow", CONVERSATION, "--cursor-line", "4"), CONVERSATION))
        self.assertFalse(cli.wants_whole_window(self.args("context", LONE), LONE))
        rendered = cli.render_context(cli.resolve_target(R2), target=R2)
        self.assertIn(f"# WINDOW_PART: this transcript is F2 of 3 files of conversation {CONVERSATION}", rendered)
        lone = cli.render_context(cli.resolve_target(LONE), target=LONE)
        self.assertNotIn("WINDOW_PART", lone)

    def test_discovery_reports_how_many_files_a_conversation_spans(self):
        rows = {r["id"]: r for r in cli.recent_sessions(since="100000d", limit=10, include_suspected=True)}
        self.assertEqual(rows[R3]["conversation_parts"], 3)
        self.assertEqual(rows[LONE]["conversation_parts"], 1)
        hits = {h["id"]: h for h in cli.search_sessions("question", source="claude")}
        self.assertEqual(hits[R1]["conversation_parts"], 3)
        self.assertEqual(cli.status_for(cli.resolve_target(R1))["conversation_parts"], 3)


class SharedIdTests(ApiFixture):
    """A conversation linked by compaction alone takes its first record's id as its id.

    That id keeps naming the record: reading or exporting it gives that file, and the whole
    window is one explicit step away.
    """

    def setUp(self):
        super().setUp()
        records = [{"id": R1, "relation": None, "is_current": False},
                   {"id": R2, "relation": "compaction-continuation", "is_current": False},
                   {"id": R3, "relation": "compaction-continuation", "is_current": True}]
        facts = {"conversation_id": R1, "conversation_current_id": R3, "conversation_records": records}
        views = ({R1: dict(facts), R2: dict(facts), R3: dict(facts),
                  LONE: {"conversation_id": LONE, "conversation_current_id": LONE,
                         "conversation_records": [{"id": LONE, "relation": None, "is_current": True}]}},
                 {R1: R3})
        patch = mock.patch.object(server, "_conversation_views", return_value=views)
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_shared_id_reads_its_record_and_the_window_on_request(self):
        args = cli.parse_args(["context", R1])
        self.assertFalse(cli.wants_whole_window(args, R1))
        self.assertTrue(cli.wants_whole_window(cli.parse_args(["context", R1, "--whole-conversation"]), R1))
        self.assertTrue(cli.wants_whole_window(cli.parse_args(["context", R2, "--whole-conversation"]), R2))
        window, _, index = server.conversation_window(R1)
        self.assertEqual((len(window.parts), index), (3, 0))

    def test_the_hint_names_a_command_that_reads_the_whole_window(self):
        rendered = cli.render_context(cli.resolve_target(R2), target=R2)
        self.assertIn(f"read the whole conversation with: context {R2} --whole-conversation", rendered)

    def test_exports_keep_the_record_unless_the_window_is_asked_for(self):
        self.assertEqual(server.export_window(R1, {}), (None, None))
        window, conversation_id = server.export_window(R1, {"scope": ["window"]})
        self.assertEqual((len(window.parts), conversation_id), (3, R1))


if __name__ == "__main__":
    unittest.main()
