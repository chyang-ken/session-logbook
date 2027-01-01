"""Handoff sizing (`sources/handoff.py`), secret masking (`sources/redact.py`) and the
surfaces that use them: the `/handoff` route, the masked exports and `context --handoff`.

A handoff goes to a reader that cannot use the Agent CLI, so it must fit that reader and must
say what it left out. Every test that shortens something also checks the note that names the
cut: a silently shorter transcript is the failure this file exists to prevent.

All fixtures are synthetic: invented ids, an invented project path, invented text. Strings
shaped like secrets below are made up and match only by shape.
"""
import io
import json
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
from sources import (agent_handoff, antigravity, claude_desktop, claude_history, codex, devin, handoff, kimi,
                     pi, redact)

SID = "aaaaaaaa-1111-4222-8333-444444444444"
CWD = "/Users/alice/my-app"
FAKE_KEY = "sk-ant-api03-" + "Q" * 40


def turn(number, user_text, *items, line=None):
    line = line or number * 10
    rows = [f"━━━━━━━━━━ [U{number}] [L{line}] USER 2026-01-01T00:00:00 ━━━━━━━━━━", user_text]
    rows += [f"[L{line + offset + 1}] {item}" for offset, item in enumerate(items)]
    return "\n".join(rows)


def body(count, assistant_len=300, user_len=60):
    return "\n".join(
        turn(n, f"request {n} " + "u" * user_len,
             f"ASSISTANT: thinking out loud {n} " + "x" * assistant_len,
             f"  🔧 Bash: ls step {n}",
             f"  ⮑ TOOL_RESULT OK: [3 lines, 90 chars hidden; use evidence]",
             f"ASSISTANT: conclusion of turn {n} " + "y" * assistant_len)
        for n in range(1, count + 1))


class FitTests(unittest.TestCase):
    HEAD = "# SOURCE: synthetic\n# SESSION_ID: " + SID

    def test_a_transcript_that_fits_is_returned_unchanged(self):
        text = self.HEAD + "\n" + body(3)
        out, info = handoff.fit(text, 50_000)
        self.assertEqual(out, text)
        self.assertEqual(info["mode"], "full")

    def test_recent_turns_stay_verbatim_and_earlier_turns_keep_user_words_and_last_reply(self):
        text = self.HEAD + "\n" + body(60)
        out, info = handoff.fit(text, 20_000)
        self.assertLessEqual(len(out), 20_000)
        self.assertEqual(info["mode"], "compacted")
        self.assertTrue(out.startswith(self.HEAD))
        recent, earlier = out.split("RECENT TURNS (verbatim)")[1], out.split("RECENT TURNS (verbatim)")[0]
        # The newest turn is whole, including its tool line and both assistant messages.
        self.assertIn("🔧 Bash: ls step 60", recent)
        self.assertIn("thinking out loud 60", recent)
        # An early turn keeps what the user said and its conclusion only.
        self.assertIn("request 1 ", earlier)
        self.assertIn("conclusion of turn 1", earlier)
        self.assertNotIn("thinking out loud 1 ", earlier)
        self.assertNotIn("ls step 1\n", earlier)
        self.assertIn("earlier item(s) of this turn left out (L11-L13)", earlier)
        # And the header names both parts and how to read them.
        self.assertIn(f"# HANDOFF_RECENT: {info['recent']} verbatim.", out)
        self.assertRegex(out, r"# HANDOFF_EARLIER: U1[-,]")
        self.assertIn("ASSISTANT lines are the previous agent's statements", out)
        self.assertIn("recovered from the source at the cited [L#]/[N#] anchor", out)

    def test_a_long_paste_is_cut_with_the_renderer_marker(self):
        text = "\n".join([turn(1, "P" * 50_000, "ASSISTANT: ok"), body(30)])
        out, _ = handoff.fit(text, 15_000)
        self.assertRegex(out, r"P+ …\[\+\d+ chars truncated\]")
        self.assertLessEqual(len(out), 15_000)

    def test_when_even_compacted_turns_do_not_fit_the_oldest_go_but_the_first_stays(self):
        text = "\n".join([turn(1, "THE ORIGINAL TASK", "ASSISTANT: understood")] +
                         [turn(n, f"request {n} " + "u" * 300, "ASSISTANT: done " + "y" * 300)
                          for n in range(2, 800)])
        out, info = handoff.fit(text, 30_000)
        self.assertLessEqual(len(out), 30_000)
        self.assertIn("THE ORIGINAL TASK", out)
        self.assertTrue(info["dropped"].startswith("U2-U"))
        self.assertIn(f"# HANDOFF_DROPPED: {info['dropped']} left out entirely to fit (U1", out)
        self.assertRegex(out, r"# HANDOFF_EARLIER: U1, U\d+-U\d+ compacted")

    def test_a_single_enormous_last_turn_is_capped_and_says_so(self):
        text = turn(1, "go", "ASSISTANT: " + "z" * 80_000)
        out, info = handoff.fit(text, 10_000)
        self.assertLessEqual(len(out), 10_000)
        self.assertIn(f"1 item(s) over {handoff.LAST_TURN_ITEM_CAP} characters were cut", out)

    def test_a_last_turn_of_many_small_items_keeps_the_newest_and_names_the_rest(self):
        # A dispatched run: one instruction, thousands of tool calls, no later human turn.
        items = [f"  🔧 Bash: step {n}" for n in range(3_000)] + ["ASSISTANT: all done"]
        out, info = handoff.fit(turn(1, "run the batch", *items), 20_000)
        self.assertLessEqual(len(out), 20_000)
        self.assertIn("run the batch", out)
        self.assertIn("ASSISTANT: all done", out)
        self.assertIn("step 2999", out)
        self.assertNotIn("step 0\n", out)
        self.assertRegex(out, r"its \d+ oldest item\(s\) were left out")
        self.assertRegex(out, r"… \d+ earlier item\(s\) of this turn left out to fit \(L11-L\d+\)")

    def test_a_huge_preamble_cannot_crowd_out_the_conversation(self):
        text = "\n".join(["# injected " + "c" * 100] * 2_000) + "\n" + body(40)
        out, _ = handoff.fit(text, 20_000)
        self.assertLessEqual(len(out), 20_000)
        self.assertIn("conclusion of turn 40", out)

    def test_the_budget_holds_across_shapes(self):
        shapes = [body(5, assistant_len=9_000), body(400, assistant_len=20, user_len=5),
                  "\n".join(turn(n, "q" * (n * 37 % 5_000), *(["ASSISTANT: " + "a" * (n * 53 % 3_000)] * (n % 7 + 1)))
                            for n in range(1, 300))]
        for text in shapes:
            for budget in (1_000, 5_000, 20_000, 100_000):
                out, _ = handoff.fit(text, budget)
                self.assertLessEqual(len(out), budget, (len(text), budget))

    def test_no_turns_means_the_start_is_cut_and_reported(self):
        text = "\n".join(f"[L{n}] ASSISTANT: line {n} " + "w" * 80 for n in range(1, 2000))
        out, info = handoff.fit(text, 5_000)
        self.assertEqual(info["mode"], "truncated")
        self.assertLessEqual(len(out), 5_000)
        self.assertTrue(out.startswith("# HANDOFF: truncated"))
        self.assertIn("line 1999", out)

    def test_every_rendered_turn_shape_is_compacted(self):
        # Pi's bare banner and Devin's `##` heading, as anchored_transcript prints them.
        pi_shape = "\n".join(f"\n[U{n}] [L{n * 3}] USER t\nask {n}\n[L{n * 3 + 1}] ASSISTANT: answer {n} "
                             + "a" * 400 for n in range(1, 80))
        devin_shape = "\n".join(f"## [U{n}] [N{n * 3}] USER\nask {n}\n## [N{n * 3 + 1}] ASSISTANT\nanswer {n} "
                                + "a" * 400 for n in range(1, 80))
        for shape in (pi_shape, devin_shape):
            out, info = handoff.fit(shape, 8_000)
            self.assertEqual(info["mode"], "compacted")
            self.assertIn("ask 1\n", out)
            self.assertIn("answer 79", out)

    def test_anchor_free_mode_promises_no_recovery_and_strip_keeps_turn_numbers(self):
        out, _ = handoff.fit(body(60), 20_000, anchored=False)
        self.assertNotIn("left out (L", out)
        self.assertIn("carries no source references", out)
        stripped = handoff.strip_anchors(out)
        self.assertNotRegex(stripped, r"\[L\d+\]")
        self.assertIn("[U60]", stripped)

    def test_a_budget_too_small_to_mean_anything_is_an_error(self):
        with self.assertRaises(ValueError):
            handoff.fit("x", 10)


class NativeFitTests(unittest.TestCase):
    def render(self, rows, budget):
        items = [agent_handoff.Item("one", n, kind, body) for n, (kind, body) in enumerate(rows, 1)]
        return agent_handoff.render((items, "source"), budget, [], ["one"])

    def test_large_early_pastes_and_recent_tool_loops_cannot_displace_the_task(self):
        rows = [('user', 'original request'), ('boundary', 'cut'), ('summary', 'native summary'),
                ('assistant', 'option 1 or option 2'), ('user', 'the second')]
        rows += [('result', f'payload {n} ' + 'x' * 300) for n in range(600)]
        rows += [('error', 'failure reason'), ('result', 'fresh evidence')]
        for budget in (1000, 3000, 20_000):
            out = self.render(rows, budget)
            self.assertLessEqual(len(out), budget)
            for phrase in ('original request', 'native summary', 'option 1 or option 2',
                           'the second', 'failure reason', 'fresh evidence', 'omitted to fit'):
                self.assertIn(phrase, out)
            if budget >= 3000:
                self.assertIn("# HANDOFF_GAP:", out)

    def test_only_exact_tool_repeats_are_folded_and_evidence_stays_addressable(self):
        rows = [('user', 'go'), ('result', 'alpha'), ('error', 'alpha'),
                ('user', 'go'), ('result', 'beta'), ('result', 'alpha'), ('result', FAKE_KEY)]
        out = self.render(rows, 5000)
        self.assertEqual(out.count('USER: go'), 2)
        self.assertIn('[L2] RESULT: same output as [L6]', out)
        self.assertIn('[L6] RESULT: alpha', out)
        self.assertIn('[L3] ERROR: alpha', out)
        self.assertIn('[L5] RESULT: beta', out)
        self.assertNotIn(FAKE_KEY, out)
        self.assertIn(redact.MASK, out)

    def test_repeated_pastes_keep_both_edits_and_the_source_reference(self):
        common = ''.join(f'long repeated line number {n}\n' for n in range(180))
        out = self.render([('user', 'start\n' + common + 'old edit'),
                           ('user', 'next\n' + common + 'new edit')], 3000)
        for token in ('[L1] USER: start', 'old edit', 'repeated in [L2]', 'new edit', '[cut;'):
            self.assertIn(token, out)


class RedactTests(unittest.TestCase):
    def test_vendor_tokens_bearer_assignments_and_key_blocks_are_masked(self):
        text = "\n".join([
            f"export ANTHROPIC_API_KEY={FAKE_KEY}",
            "token ghp_" + "a" * 36 + " was used",
            "curl -H 'Authorization: Bearer " + "b" * 40 + "'",
            '{"client_secret": "' + "c" * 24 + '"}',
            "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----",
            "AWS AKIA" + "D" * 16,
        ])
        out, count = redact.mask(text)
        for secret in (FAKE_KEY, "a" * 36, "b" * 40, "c" * 24, "MIIabc", "D" * 16):
            self.assertNotIn(secret, out)
        self.assertEqual(count, 6)
        # The label survives, so a reader still knows what was there.
        self.assertIn("ANTHROPIC_API_KEY=sk-ant-api03-" + redact.MASK, out)
        self.assertIn("Bearer " + redact.MASK, out)

    def test_references_and_ordinary_prose_are_left_alone(self):
        text = ("Use $OPENROUTER_API_KEY or ${GITHUB_TOKEN}; set api_key=<your key>; "
                "max_output_tokens: 13500; the task-force met; see credentials.env")
        self.assertEqual(redact.mask(text), (text, 0))


def claude_rows(turns, secret=False):
    rows = []
    for n in range(turns):
        rows.append({"type": "user", "timestamp": f"2026-08-20T10:{n // 60:02d}:{n % 60:02d}Z",
                     "cwd": CWD, "sessionId": SID, "uuid": f"u{n}",
                     "message": {"content": f"request number {n} " + "r" * 200}})
        text = f"answer number {n} " + "s" * 2_000
        if secret and n == turns - 1:
            text += f" key {FAKE_KEY}"
        rows.append({"type": "assistant", "timestamp": f"2026-08-20T10:{n // 60:02d}:{n % 60:02d}Z",
                     "cwd": CWD, "sessionId": SID, "uuid": f"a{n}",
                     "message": {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}})
    return rows


class SurfaceTests(unittest.TestCase):
    """The route, the masked exports and the CLI flag, over an isolated library."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        stack = ExitStack()
        self.addCleanup(stack.close)
        for module, key, value in [
            (server, 'PROJECTS_DIR', self.root / 'claude'),
            (server, 'STATE_FILE', self.root / 'state.json'),
            (server, 'SCAN_CACHE_FILE', self.root / 'scan.json'),
            (server, 'SCAN_CACHE_BACKUP_DIR', self.root / 'scan-backups'),
            (server, 'BACKUP_DIR', self.root / 'backups'),
            (server, '_cache', {}), (server, '_state', {}),
            (server, '_state_loaded', True),
            (codex, 'CODEX_ROOT', self.root / 'codex'),
            (codex, 'CODEX_ARCHIVED_ROOT', self.root / 'codex-archive'),
            (codex, 'SESSION_INDEX_PATH', self.root / 'codex-index.jsonl'),
            (antigravity, 'AG_ROOT', self.root / 'antigravity'),
            (antigravity, 'AG_BRAIN', self.root / 'antigravity' / 'brain'),
            (kimi, 'KIMI_HOME', self.root / 'kimi'),
            (kimi, 'KIMI_SESSIONS_ROOT', self.root / 'kimi' / 'sessions'),
            (pi, 'PI_SESSIONS_ROOT', self.root / 'pi'),
            (devin, 'DEVIN_ROOT', self.root / 'devin'),
            (claude_desktop, 'DESKTOP_ROOT', self.root / 'desktop'),
        ]:
            stack.enter_context(patch.object(module, key, value))
        stack.enter_context(patch.dict('os.environ', {
            'SESSION_LOGBOOK_HISTORY_INDEX': str(self.root / 'history.sqlite'),
            'SESSION_LOGBOOK_EVENTS': str(self.root / 'events.sqlite'),
            'SESSION_LOGBOOK_SEARCH_TEXT': str(self.root / 'search-text')}))
        claude_history._MEMORY.clear()
        self.addCleanup(claude_history._MEMORY.clear)
        self.path = server.PROJECTS_DIR / '-Users-alice-my-app' / (SID + '.jsonl')
        self.path.parent.mkdir(parents=True)

    def write(self, rows):
        self.path.write_text(''.join(json.dumps(row, separators=(',', ':')) + '\n' for row in rows))
        claude_history._MEMORY.clear()

    def serve(self):
        httpd = tests.HandlerServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        port = httpd.server_address[1]
        # The handler rejects requests whose Host is not its own configured port.
        port_patch = patch.object(server, "PORT", port)
        port_patch.start()
        self.addCleanup(port_patch.stop)

        def get(route):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{route}", timeout=30) as r:
                return r.read().decode("utf-8"), dict(r.headers)
        return get

    def run_cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            code = cli.main(list(map(str, args)))
        return code, output.getvalue()

    def test_web_handoff_is_the_markdown_export_when_it_fits(self):
        self.write(claude_rows(3))
        text, info = server.handoff_text(self.path, "web")
        self.assertEqual(info["mode"], "full")
        self.assertEqual(text, server.markdown_transcript(self.path))

    def test_web_handoff_of_a_long_session_is_compacted_without_anchors(self):
        self.write(claude_rows(120))
        text, info = server.handoff_text(self.path, "web")
        self.assertEqual(info["mode"], "compacted")
        self.assertLessEqual(len(text), server.HANDOFF_WEB_BUDGET)
        self.assertTrue(text.startswith("# HANDOFF of a Claude Code agent session, shortened"))
        self.assertNotRegex(text, r"\[L\d+\]")
        self.assertIn("answer number 119", text)
        self.assertIn("request number 0", text)

    def test_local_handoff_keeps_anchors_and_the_download_header(self):
        self.write(claude_rows(3))
        text, info = server.handoff_text(self.path, "local")
        self.assertEqual(info["mode"], "full")
        self.assertIn("COMPACT SESSION DIGEST", text)
        self.assertRegex(text, r"\[L\d+\] ASSISTANT: answer number 2")

    def test_routes_mask_secrets_and_report_what_they_did(self):
        self.write(claude_rows(120, secret=True))
        get = self.serve()
        for route in (f"/api/sessions/{SID}/handoff?for=web", f"/api/sessions/{SID}/handoff?for=local",
                      f"/api/sessions/{SID}/transcript", f"/api/sessions/{SID}/anchored"):
            text, headers = get(route)
            self.assertNotIn(FAKE_KEY, text, route)
            self.assertEqual(headers["X-Redacted"], "1", route)
        text, headers = get(f"/api/sessions/{SID}/handoff?for=web")
        self.assertEqual(headers["X-Handoff-Mode"], "compacted")
        self.assertEqual(int(headers["X-Handoff-Chars"]), len(text))
        self.assertGreater(int(headers["X-Full-Chars"]), len(text))
        self.assertTrue(headers["X-Handoff-Recent"].startswith("U"))
        _, headers = get(f"/api/sessions/{SID}/handoff?for=local")
        self.assertIn("attachment", headers["Content-Disposition"])

    def test_an_unknown_reader_is_refused(self):
        self.write(claude_rows(2))
        get = self.serve()
        with self.assertRaises(urllib.error.HTTPError) as raised:
            get(f"/api/sessions/{SID}/handoff?for=fax")
        self.assertEqual(raised.exception.code, 400)

    def test_cli_handoff_is_a_no_op_when_it_fits_and_compacts_when_asked_to(self):
        self.write(claude_rows(40))
        _, plain = self.run_cli('context', self.path)
        _, same = self.run_cli('context', self.path, '--handoff')
        self.assertEqual(plain, same)
        _, small = self.run_cli('context', self.path, '--handoff', '--budget', 20_000)
        self.assertLessEqual(len(small.rstrip("\n")), 20_000)
        self.assertIn("# HANDOFF: compacted to fit 20000 characters", small)
        self.assertIn("# SESSION_ID: " + SID, small)   # the CLI header survives intact
        # Local readers keep anchors, and the CLI never masks: it reads what the file says.
        self.assertRegex(small, r"\[L\d+\] ASSISTANT: answer number 39")

    def test_native_claude_handoff_preserves_only_the_verified_chain_and_last_summary(self):
        def row(kind, uid, content, **kw):
            return dict(claude_rows(1)[0], type=kind, uuid=uid, message={"content": content}, **kw)

        saved = {"headUuid": "h", "tailUuid": "t", "anchorUuid": "summary"}
        boundary = row("system", "b", "", subtype="compact_boundary",
                       compactMetadata={"preservedSegment": saved})
        rows = [row("user", "u", "original task"),
                row("system", "old", "", subtype="compact_boundary"),
                row("user", "s", "superseded", isCompactSummary=True),
                row("assistant", "h", [{"type": "tool_use", "name": "Read",
                                         "id": "read", "input": {"file_path": "target"}}]),
                row("user", "other", [{"type": "tool_result", "content": "unrelated receipt"}]),
                row("user", "t", [{"type": "tool_result", "content": "preserved receipt",
                                   "tool_use_id": "read"}], parentUuid="h"),
                boundary, row("user", "summary", "retained decision", isCompactSummary=True),
                row("user", "meta", "client-only", isMeta=True),
                row("user", "q", "what next?"),
                row("user", "tool", [{"type": "tool_result", "is_error": True, "content": "failed check"}])]
        self.write(rows)
        code, out = self.run_cli("context", self.path, "--handoff")
        self.assertEqual(code, 0, out)
        for phrase in ("[L1] USER: original task", "[L8] SUMMARY: retained decision",
                       "[L4] [read] CALL: Read: target", "[L6] [read] RESULT: preserved receipt",
                       "[L10] USER: what next?", "[L11] ERROR: failed check", "# NEXT_CURSOR: L11"):
            self.assertIn(phrase, out)
        self.assertLess(out.index("retained decision"), out.index("preserved receipt"))
        for phrase in ("superseded", "unrelated receipt", "client-only"):
            self.assertNotIn(phrase, out)
        # Neither the normal transcript nor explicit slices switch to the native selection.
        self.assertIn("superseded", self.run_cli("context", self.path)[1])
        sliced = self.run_cli("context", self.path, "--handoff", "--last-turns", 1)[1]
        self.assertNotIn("retained decision", sliced)
        self.assertIn("what next?", sliced)
        saved["tailUuid"] = "missing"
        self.write(rows)
        self.assertEqual(self.run_cli("context", self.path), self.run_cli("context", self.path, "--handoff"))

    def test_claude_confirmation_and_out_of_order_results_keep_their_context(self):
        def row(kind, content, **fields):
            return dict(claude_rows(1)[0], type=kind, uuid=None, message={"content": content}, **fields)

        calls = [{"type": "tool_use", "id": name, "name": "Read", "input": {"file_path": name}}
                 for name in ("left", "right")]
        paragraph = "This is ordinary prose with whitespace and enough words to look like a long log " * 40
        receipts = [{"type": "tool_result", "tool_use_id": "right", "content": "second result"},
                    {"type": "tool_result", "tool_use_id": "left", "content": paragraph}]
        self.write([row("user", "Choose a path"), row("assistant", [{"type": "text", "text": "Left or right?"}]),
                    row("assistant", [{"type": "thinking", "thinking": "internal"}]), row("user", "second"),
                    row("system", "", subtype="compact_boundary"),
                    row("user", "latest summary", isCompactSummary=True),
                    row("assistant", calls), row("user", receipts)])
        code, out = self.run_cli("context", self.path, "--handoff")
        self.assertEqual(code, 0, out)
        self.assertIn("[L2] ASSISTANT: Left or right?", out)
        self.assertIn("[L4] USER: second", out)
        self.assertIn("[L7] [--item message.content.1] [right] CALL: Read: right", out)
        self.assertIn("[L8] [--item message.content.0] [right] RESULT: second result", out)
        self.assertIn("[L8] [--item message.content.1] [left] RESULT: " + paragraph, out)
        evidence = self.run_cli("evidence", self.path, "--line", 8, "--item", "message.content.0")[1]
        self.assertIn("second result", evidence)
        self.assertNotIn("ordinary prose", evidence)

    def test_selector_is_applied_before_truncation_without_neighbors_or_fallback(self):
        self.write([claude_rows(1)[0], {"payload": {"replacement_history": [
            {"text": "unrelated" * 5000}, {"text": "selected"}]}}, claude_rows(1)[1]])
        args = ("evidence", self.path, "--line", 2, "--item")
        code, out = self.run_cli(*args, "payload.replacement_history.1")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), '[L2] [--item payload.replacement_history.1] {"text": "selected"}')
        for suffix in ("-1", "2", "", "bad", "1.missing"):
            code, out = self.run_cli(*args, "payload.replacement_history." + suffix)
            self.assertNotEqual(code, 0)
            self.assertNotIn("unrelated", out)

    def test_cli_budget_without_handoff_is_an_error(self):
        self.write(claude_rows(2))
        code, out = self.run_cli('context', self.path, '--budget', 5000)
        self.assertNotEqual(code, 0)
        self.assertIn("--budget only applies with --handoff", out)


class FrontendGuardTests(unittest.TestCase):
    """Static guards on the export menu: who-receives-it items, no model-written summary."""

    HTML = (Path(__file__).resolve().parents[1] / "index.html").read_text(encoding="utf-8")

    def test_the_menu_is_organised_by_reader(self):
        for item in ('conv-export-web', 'conv-export-local', 'conv-export-copy'):
            self.assertIn(f'id="{item}"', self.HTML)
        self.assertIn("handoff?for=web", self.HTML)
        self.assertIn("save: true", self.HTML)

    def test_the_summary_item_and_raw_label_are_gone(self):
        self.assertNotIn('id="conv-export-brief"', self.HTML)
        self.assertNotIn('?brief=1', self.HTML)
        self.assertNotIn("'raw on' : 'raw'", self.HTML)

    def test_a_blocked_clipboard_keeps_the_text_one_click_away(self):
        self.assertIn("Clipboard was blocked", self.HTML)
        self.assertIn("label: 'Copy now'", self.HTML)


if __name__ == "__main__":
    unittest.main()
