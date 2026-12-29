"""Claude side chats are exported as themselves, and an export for this Mac is saved here.

A Claude Desktop side chat is a new transcript that opens with a copy of its parent's records:
each copy keeps the parent's `sessionId`, and its uuid is still in the parent's file. The app's
own description of the session (`spawnedFrom.btw`) is what says it is a side chat. Every export
holds the side chat's own records, a pointer to the parent and the parent's last exchange;
where the branch point cannot be proven, the whole file is exported and says why. The Codex
half of the same rule is in test_codex_branch_sessions.py.

All fixtures are synthetic: invented ids, an invented project path, invented text.
"""
import io
import json
import re
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import tests
import server
import session_logbook_cli as cli
from sources import (antigravity, claude_desktop, claude_history, codex, devin, kimi, pi,
                     side_chat)

PARENT = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
SIDE = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"
SIDE2 = "cccccccc-3333-4333-8333-cccccccccccc"
PARENT_CHAT = "local_" + PARENT
SIDE_CHAT = "local_" + SIDE
CWD = "/Users/alice/my-app"
FAKE_KEY = "sk-ant-api03-" + "Q" * 40

OPENING = "Parent opening: plant the orchard"
LAST_ASK = "Parent last question: which pears?"
LAST_REPLY = "Parent last reply: the early ones"
LATER = "Parent goes on after the side chat"
ASK = "Side question: how tall do they grow?"
REPLY = "Side reply: about four metres"
SECOND = "Side question two"


def row(kind, text, sec, sid, uuid, parent=None, **extra):
    value = {"type": kind, "timestamp": f"2026-08-20T10:00:{sec:02d}Z", "cwd": CWD,
             "sessionId": sid, "uuid": uuid, "parentUuid": parent, **extra}
    value["message"] = ({"role": "user", "content": text} if kind == "user" else
                        {"role": "assistant", "content": [{"type": "text", "text": text}],
                         "model": "claude-test", "stop_reason": "end_turn"})
    return value


def shared():
    return [row("user", OPENING, 1, PARENT, "p1"),
            row("assistant", "Parent first reply", 2, PARENT, "p2", "p1"),
            row("user", LAST_ASK, 3, PARENT, "p3", "p2"),
            row("assistant", LAST_REPLY, 4, PARENT, "p4", "p3")]


def own(sid=SIDE):
    return [row("user", ASK, 10, sid, "s1", "p4"),
            row("assistant", REPLY + " and so on." * 150, 11, sid, "s2", "s1"),
            row("user", SECOND, 12, sid, "s3", "s2"),
            row("assistant", "Side reply two." * 150, 13, sid, "s4", "s3")]


class SideChatFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name).resolve()
        stack = ExitStack()
        self.addCleanup(stack.close)
        # Every source root is repointed, not only Claude's (see CLAUDE.md section 9).
        for module, key, value in [
            (server, "PROJECTS_DIR", root / "projects"),
            (server, "STATE_FILE", root / "state" / "state.json"),
            (server, "SCAN_CACHE_FILE", root / "scan.json"),
            (server, "SCAN_CACHE_BACKUP_DIR", root / "scan-backups"),
            (server, "BACKUP_DIR", root / "backups"),
            (server, "_cache", {}), (server, "_state", {}), (server, "_state_loaded", True),
            (server, "_conversation_memo", {"generation": None, "at": 0.0, "index": {}, "by_record": {}}),
            (codex, "CODEX_ROOT", root / "codex"),
            (codex, "CODEX_ARCHIVED_ROOT", root / "codex-archive"),
            (codex, "SESSION_INDEX_PATH", root / "codex-index.jsonl"),
            (antigravity, "AG_ROOT", root / "antigravity"),
            (antigravity, "AG_BRAIN", root / "antigravity" / "brain"),
            (kimi, "KIMI_HOME", root / "kimi"),
            (kimi, "KIMI_SESSIONS_ROOT", root / "kimi" / "sessions"),
            (pi, "PI_SESSIONS_ROOT", root / "pi"),
            (devin, "DEVIN_ROOT", root / "devin"),
            (claude_desktop, "DESKTOP_ROOT", root / "desktop"),
        ]:
            stack.enter_context(patch.object(module, key, value))
        stack.enter_context(patch.dict("os.environ", {
            "SESSION_LOGBOOK_HISTORY_INDEX": "off",
            "SESSION_LOGBOOK_EVENTS": str(root / "events.sqlite"),
            "SESSION_LOGBOOK_SEARCH_TEXT": str(root / "search-text")}))
        self.folder = server.PROJECTS_DIR / "-Users-alice-my-app"
        self.folder.mkdir(parents=True)
        self.parent = self.write(PARENT, shared() + [row("user", LATER, 20, PARENT, "p5", "p4")])
        self.describe(PARENT_CHAT, PARENT, title="Orchard plan")
        self.describe(SIDE_CHAT, SIDE, title="btw: how tall", forkedFromSessionId=PARENT_CHAT,
                      spawnedFrom={"sessionId": PARENT_CHAT, "userFork": True, "btw": True})

    def write(self, sid, rows, folder=None):
        path = (folder or self.folder) / f"{sid}.jsonl"
        path.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
        for memo in (claude_history._MEMORY, side_chat._KNOWN, side_chat._STAMPS):
            memo.clear()
        return path

    def describe(self, desktop, current, **fields):
        path = claude_desktop.DESKTOP_ROOT / "account" / "folder" / f"{desktop}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"sessionId": desktop, "cliSessionId": current, "cwd": CWD, **fields}))

    def cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = cli.main([str(a) for a in args])
        self.assertEqual(result, code, err.getvalue())
        return out.getvalue() if code == 0 else err.getvalue()

    def exports(self, path, with_parent=False):
        flag = ["--with-parent"] if with_parent else []
        surfaces = {
            "markdown": server.markdown_transcript(path, with_parent),
            "anchored": server.anchored_download(path, with_parent)[1],
            "web": server.handoff_text(path, "web", with_parent)[0],
            "local": server.handoff_text(path, "local", with_parent)[0],
            "cli context": self.cli("context", path, *flag),
            "cli handoff": self.cli("context", path, "--handoff", *flag),
        }
        if not with_parent:
            surfaces["cli follow"] = self.cli("follow", path, "--cursor-line", "0")
            surfaces["cli observe"] = json.loads(self.cli("observe", path))["conversation"]
        with patch.object(server, "HANDOFF_WEB_BUDGET", 4000):
            text, info = server.handoff_text(path, "web", with_parent)
        self.assertEqual(info["mode"], "compacted")
        surfaces["web compacted"] = text
        return surfaces

    def serve(self):
        httpd = tests.HandlerServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        port = httpd.server_address[1]
        port_patch = patch.object(server, "PORT", port)
        port_patch.start()
        self.addCleanup(port_patch.stop)

        def request(route, body=None, headers=None):
            data = None if body is None else json.dumps(body).encode()
            req = urllib.request.Request(f"http://127.0.0.1:{port}{route}", data=data, headers={
                **({"Content-Type": "application/json"} if data is not None else {}), **(headers or {})})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.status, r.read().decode()
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, error.read().decode()
        return request


class ClaudeSideChatTests(SideChatFixture):
    def test_every_export_holds_the_side_chat_a_pointer_and_the_last_exchange(self):
        path = self.write(SIDE, shared() + own())
        for name, text in self.exports(path).items():
            with self.subTest(surface=name):
                self.assertIn(f"This session is a side chat of Claude Code session {PARENT} "
                              '("Orchard plan"), opened after line 4 of its log', text)
                self.assertIn(str(self.parent), text)
                quoted, body = text.split("--- The side chat starts here ---")
                self.assertIn("> " + LAST_ASK, quoted)
                self.assertIn("> " + LAST_REPLY, quoted)
                self.assertIn(ASK, body)
                for word in (OPENING, "Parent first reply", LATER):
                    self.assertNotIn(word, text)
                self.assertNotIn(LAST_ASK, body)
                if "[U1]" in body:
                    self.assertIn(ASK, body.split("[U1]", 1)[1].split("[U2]", 1)[0])
        # [L#] still names the line in the side chat's own file.
        self.assertRegex(self.exports(path)["anchored"], r"\[U1\] \[L5\] USER")

    def test_with_parent_puts_the_parent_part_back(self):
        path = self.write(SIDE, shared() + own())
        for name, text in self.exports(path, with_parent=True).items():
            with self.subTest(surface=name):
                self.assertIn("included here at your request: it is L1-L4", text)
                self.assertIn(OPENING, text)
                self.assertIn(ASK, text)
                self.assertNotIn("The side chat starts here", text)
                self.assertNotIn(LATER, text)

    def test_a_turn_slice_and_a_later_cursor_do_not_repeat_the_quote(self):
        path = self.write(SIDE, shared() + own())
        sliced = self.cli("context", path, "--last-turns", "1")
        self.assertIn("# TURN_SLICE: U2-U2 (1 of 2 rendered turns)", sliced)
        self.assertNotIn(LAST_ASK, sliced)

    def test_with_parent_is_refused_for_any_other_session(self):
        self.assertIn("only applies to a side chat", self.cli("context", self.parent, "--with-parent", code=1))
        status, text = self.serve()(f"/api/sessions/{PARENT}/transcript?with_parent=1")
        self.assertEqual((status, text), (400, "with_parent only applies to a side chat"))

    def test_an_ordinary_fork_is_exported_as_before(self):
        self.describe(SIDE_CHAT, SIDE, title="btw: only the title says so", forkedFromSessionId=PARENT_CHAT,
                      spawnedFrom={"sessionId": PARENT_CHAT, "userFork": True})
        path = self.write(SIDE, shared() + own())
        self.assertIsNone(side_chat.describe(path, "claude"))
        text = server.markdown_transcript(path)
        self.assertIn(OPENING, text)
        self.assertNotIn("side chat", text)

    def test_an_unproven_branch_point_exports_the_whole_file_and_says_why(self):
        mixed = shared()[:2] + own()[:2] + shared()[2:] + own()[2:]
        cases = {
            "copy_not_contiguous": mixed,
            "no_copied_records": own(),
            # A record stamped as the side chat's own that the parent also holds.
            "evidence_disagrees": shared() + own() + [row("user", LATER, 20, SIDE, "p5", "s4")],
        }
        for reason, rows in cases.items():
            with self.subTest(reason=reason):
                path = self.write(SIDE, rows)
                info = side_chat.describe(path, "claude")
                self.assertEqual((info["verified"], info["reason"]), (False, reason))
                for text in (server.markdown_transcript(path), server.anchored_download(path)[1],
                             self.cli("context", path), server.handoff_text(path, "web")[0]):
                    self.assertIn("could not be determined: " + side_chat.REASONS[reason], text)
                    self.assertNotIn("The side chat starts here", text)
                    self.assertIn(rows[0]["message"]["content"], text)

    def test_a_parent_that_is_gone_is_still_cut_and_named_by_the_copied_stamps(self):
        path = self.write(SIDE, shared() + own())
        self.parent.unlink()
        (claude_desktop.DESKTOP_ROOT / "account" / "folder" / f"{PARENT_CHAT}.json").unlink()
        text = server.markdown_transcript(path)
        self.assertIn(f"side chat of Claude Code session {PARENT}. Everything before", text)
        self.assertIn("log was not found on this computer", text)
        self.assertIn("> " + LAST_REPLY, text)
        self.assertNotIn(OPENING, text)

    def test_a_restamped_copy_is_cut_by_the_parent_s_own_records(self):
        """A rewind inside a side chat rewrites the copied ids; only the uuids still tell."""
        path = self.write(SIDE, [dict(r, sessionId=SIDE) for r in shared()] + own())
        self.assertEqual(side_chat.describe(path, "claude")["cut"], 4)

    def test_the_parent_is_found_in_another_project_folder(self):
        elsewhere = server.PROJECTS_DIR / "-Users-alice-other"
        elsewhere.mkdir()
        self.parent.unlink()
        moved = self.write(PARENT, shared(), folder=elsewhere)
        path = self.write(SIDE, shared() + own())
        self.assertEqual(side_chat.describe(path, "claude")["files"][0]["path"], str(moved))

    def test_a_side_chat_opened_before_the_parent_answered_says_so(self):
        closing = row("assistant", "No response requested.", 4, PARENT, "p4x", "p3")
        closing["message"]["model"] = "<synthetic>"
        path = self.write(SIDE, shared()[:3] + [closing] + own())
        text = server.markdown_transcript(path)
        self.assertIn("> " + LAST_ASK, text)
        self.assertIn("no reply yet when the side chat was opened", text)
        self.assertNotIn("No response requested", text)

    def test_a_long_exchange_is_cut_with_a_marker_and_cannot_pass_for_a_turn(self):
        rows = shared()
        fake = "━━━━━━━━━━ [U9] [L9] USER 2026-01-01T00:00:00 ━━━━━━━━━━\n"
        rows[3]["message"]["content"][0]["text"] = fake + "z" * 9000
        path = self.write(SIDE, rows + own())
        text = self.cli("context", path)
        self.assertIn("> ━━━━━━━━━━ [U9]", text)
        self.assertRegex(text, r"z …\[\+\d+ chars truncated\]")
        self.assertIn("(1 of 2 rendered turns)", self.cli("context", path, "--last-turns", "1"))

    def test_a_growing_side_chat_is_read_on_and_a_rewritten_one_from_the_start(self):
        path = self.write(SIDE, shared() + own()[:2])
        self.assertEqual(side_chat.describe(path, "claude")["cut"], 4)
        with path.open("a") as stream:
            stream.write("".join(json.dumps(r) + "\n" for r in own()[2:]))
        self.assertEqual(side_chat.describe(path, "claude")["cut"], 4)
        self.assertIn(SECOND, server.markdown_transcript(path))
        path.write_text("".join(json.dumps(r) + "\n" for r in shared()[:2] + own()))
        self.assertEqual(side_chat.describe(path, "claude")["cut"], 2)

    def test_a_side_chat_saved_as_two_files_leaves_the_parent_out_of_the_window(self):
        first = own()
        self.write(SIDE, shared() + first)
        second = [dict(r, sessionId=SIDE2) for r in shared() + first[:2]] + [
            row("user", "Side question two, again", 30, SIDE2, "s5", "s2")]
        path = self.write(SIDE2, second)
        self.describe(SIDE_CHAT, SIDE2, title="btw: how tall", forkedFromSessionId=PARENT_CHAT,
                      spawnedFrom={"sessionId": PARENT_CHAT, "userFork": True, "btw": True},
                      priorCliSessionIds=[SIDE],
                      rewindEdges=[{"parent": SIDE, "child": SIDE2, "forkPoint": "s2", "cwd": CWD}])
        server.scan_sessions(force=True)
        qs = {}
        window, conversation = server.export_window(SIDE_CHAT, qs)
        self.assertEqual(conversation, SIDE_CHAT)
        self.assertEqual(window.user_turns, [1, 1])
        for text in (server.window_markdown(window, conversation),
                     server.window_anchored_download(window, conversation),
                     server.window_handoff_text(window, conversation, "web")[0],
                     self.cli("context", SIDE_CHAT)):
            self.assertIn("side chat of Claude Code session " + PARENT, text)
            self.assertIn("> " + LAST_REPLY, text)
            self.assertIn("Side question two, again", text)
            self.assertNotIn(OPENING, text)
        whole, _ = server.export_window(SIDE_CHAT, qs, with_parent=True)
        self.assertIn(OPENING, server.window_markdown(whole, conversation, with_parent=True))
        # The reader's own window is untouched: it still shows the parent's part.
        self.assertEqual(server.conversation_window(SIDE_CHAT)[0].user_turns, [3, 1])
        # One file of it, by its own id, is cut the same way.
        self.assertNotIn(OPENING, server.markdown_transcript(path))

    def test_reader_and_locate_report_the_side_chat_and_the_reader_keeps_everything(self):
        path = self.write(SIDE, shared() + own())
        status, text = self.serve()(f"/api/sessions/{SIDE}/conversation")
        conv = json.loads(text)
        self.assertEqual(status, 200)
        self.assertEqual(conv["branch"], {
            "kind": "side_chat", "session_id": PARENT, "conversation_id": PARENT_CHAT,
            "title": "Orchard plan", "verified": True, "reason": None, "first_line": 5,
            "parent_files": [{"path": str(self.parent), "session_id": PARENT,
                              "first_line": 1, "last_line": 4}]})
        users = [t["text"] for t in conv["turns"] if t["type"] == "user"]
        self.assertEqual(users, [OPENING, LAST_ASK, ASK, SECOND])
        self.assertEqual(json.loads(self.cli("locate", path))["branch"], conv["branch"])


class SavedExportTests(SideChatFixture):
    def setUp(self):
        super().setUp()
        self.write(SIDE, shared() + own() + [row("user", "the key is " + FAKE_KEY, 14, SIDE, "s5", "s4")])

    def test_an_export_is_saved_masked_and_private_and_its_path_returned(self):
        request = self.serve()
        status, text = request(f"/api/sessions/{SIDE}/export", {"title": "How tall? / pears"})
        self.assertEqual(status, 200, text)
        saved = Path(json.loads(text)["path"])
        self.assertEqual(saved, self.root / "state" / "exports" / f"How-tall-pears-{SIDE}.txt")
        content = saved.read_text(encoding="utf-8")
        self.assertIn(ASK, content)
        self.assertNotIn(OPENING, content)
        self.assertNotIn(FAKE_KEY, content)
        self.assertEqual(json.loads(text)["headers"]["X-Redacted"], "1")
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(saved.parent.stat().st_mode & 0o777, 0o700)

    def test_exporting_again_replaces_the_file_and_a_variant_has_its_own_name(self):
        request = self.serve()

        def save(**body):
            status, text = request(f"/api/sessions/{SIDE}/export", {"title": "Pears", **body})
            self.assertEqual(status, 200, text)
            return Path(json.loads(text)["path"])
        first = save()
        self.write(SIDE, shared() + own() + [row("user", "A newer question", 15, SIDE, "s6", "s4")])
        self.assertEqual(save(), first)
        self.assertIn("A newer question", first.read_text(encoding="utf-8"))
        whole = save(with_parent=True)
        self.assertEqual(whole.name, f"Pears-{SIDE}-with-parent.txt")
        self.assertIn(OPENING, whole.read_text(encoding="utf-8"))
        self.assertEqual(sorted(p.name for p in first.parent.iterdir()), sorted([first.name, whole.name]))

    def test_the_route_has_the_same_guards_as_every_other_write(self):
        request = self.serve()
        route = f"/api/sessions/{SIDE}/export"
        for headers in ({"Host": "192.168.1.20:47821"}, {"Origin": "http://evil.example"},
                        {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(request(route, {}, headers)[0], 403, headers)
        self.assertEqual(request(route, {}, {"Content-Type": "text/plain"})[0], 400)
        self.assertEqual(request(route, ["not an object"])[0], 400)
        self.assertEqual(request("/api/sessions/unknown/export", {})[0], 404)
        self.assertEqual(request(f"/api/sessions/{PARENT}/export", {"with_parent": True})[0], 400)
        self.assertEqual(request(route)[0], 404)  # a GET never writes
        self.assertFalse((self.root / "state" / "exports").exists())

    def test_a_name_never_leaves_the_folder_and_needs_no_quoting(self):
        for title in ("../../etc/passwd", "a/b\\c:d", "$(touch x) `y` 'z' \"q\" & ;", "", "...", "\u68a8 \u6811" * 60,
                      "\x00\n\t"):
            for sid in (SIDE, "../up", "session_1/2"):
                name = server.export_file_name(title, sid, "with-parent")
                self.assertRegex(name, r"^[\w][\w.-]*\.txt$")
                self.assertNotIn("..", name)
                self.assertLessEqual(len(name.encode()), 255)

    def test_a_failed_write_leaves_the_earlier_file_and_no_leftover(self):
        first = server.save_export("first", "x.txt")
        with patch.object(server.os, "replace", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                server.save_export("second", "x.txt")
        self.assertEqual([p.name for p in first.parent.iterdir()], ["x.txt"])
        self.assertEqual(first.read_text(), "first")


class PageTests(unittest.TestCase):
    HTML = (Path(__file__).resolve().parents[1] / "index.html").read_text(encoding="utf-8")

    def test_the_page_saves_through_the_server_and_starts_no_browser_download(self):
        self.assertIn("`${base}export`", self.HTML)
        self.assertNotIn("a.download", self.HTML)
        self.assertNotIn("createObjectURL", self.HTML)

    def test_every_notice_line_takes_its_size_from_the_notices_block(self):
        block = re.search(r"\.conv-notices \{(.*?)\n  \}", self.HTML, re.S).group(1)
        self.assertIn("font-size: 12px", block)
        self.assertIn(".conv-notices a {", self.HTML)

    def test_form_controls_inherit_the_page_font(self):
        self.assertIn("button, input, select, textarea { font-family: inherit; }", self.HTML)


if __name__ == "__main__":
    unittest.main()
