"""Synthetic Codex compaction snapshots and scoped rollout rows."""
import unittest

import tests
from sources.codex_handoff import collect


def message(mid, text, role="user", **extra):
    return {"type": "message", "id": mid, "role": role, **extra,
            "content": [{"type": "input_text", "text": text}]}


def row(line, payload, kind="response_item", path="demo.jsonl"):
    return {"path": path, "line": line, "record": {"type": kind, "payload": payload}}


class CodexHandoffTests(unittest.TestCase):
    def test_last_snapshot_merges_source_and_retained_evidence_by_id(self):
        latest = {
            "replacement_history": [
                message("u1", "full original request"), message("u2", "another prompt"),
                {"type": "function_call_output", "name": "notify", "output": "ack"},
                {"type": "compaction", "encrypted_content": "unreadable material"}],
            "retained_context": {
                "assistant_messages_incomplete": True,
                "user_messages": [{"message_id": "u1", "text": "short", "complete": False},
                                  {"message_id": "u2", "text": "another prompt"}],
                "assistant_messages": [{"text": "progress only", "phase": "commentary"},
                                       {"text": "finished", "phase": "final_answer", "order": 4}]}}
        items, note = collect([
            row(1, message("u1", "original"), path="first.jsonl"),
            row(2, {"message": "stale summary"}, "compacted"),
            row(3, message("a1", "pick one", "assistant", phase="final_answer")),
            row(4, message("u3", "another prompt")),
            row(5, latest, "compacted"),
            row(6, message("u4", "another prompt"))])
        self.assertIn("encrypted", note)
        self.assertIn("incomplete", note)
        self.assertEqual([item.text for item in items if item.kind != "boundary"],
                         ["full original request", "pick one", "another prompt", "another prompt",
                          "notify: ack", "finished", "another prompt"])
        self.assertEqual(items[0].selector, "payload.replacement_history.0")
        self.assertEqual(items[4].selector, "payload.replacement_history.2")
        self.assertEqual(items[5].selector, "payload.retained_context.assistant_messages.1")
        self.assertTrue(all(item.prior for item in items[:6]))
        self.assertEqual((items[-1].line, items[-1].prior), (6, False))

    def test_never_import_parent_text_into_an_owned_branch(self):
        snapshot = {"message": "parent summary",
                    "replacement_history": [message("other", "parent"), message("own", "child")],
                    "retained_context": {
                        "assistant_messages": [{"phase": "final_answer", "text": "parent answer"}]}}
        items, note = collect([row(1, message("own", "child")), row(2, snapshot, "compacted"),
                               row(3, message("later", "continue"))], branch=True)
        self.assertIn("branch", note)
        self.assertEqual([item.text for item in items if item.kind != "boundary"], ["child", "continue"])
        self.assertEqual(items[0].line, 1)

    def test_retained_speech_preserves_order_and_partial_state(self):
        retained = {"user_messages": [{"text": "yes", "order": 9, "complete": False}],
                    "assistant_messages": [{"text": "option", "order": 8, "phase": "final_answer"}]}
        items, note = collect([row(5, {"retained_context": retained}, "compacted")])
        self.assertIn("incomplete", note)
        self.assertEqual([i.kind for i in items], ["assistant", "user", "boundary"])
        self.assertIn("partial", items[1].text)

    def test_overlapping_replacement_and_retained_messages_keep_their_exchange_order(self):
        snapshot = {
            "replacement_history": [message("u1", "start"), message("u2", "yes")],
            "retained_context": {
                "user_messages": [{"message_id": "u1", "text": "start", "order": 1},
                                  {"message_id": "u2", "text": "yes", "order": 3}],
                "assistant_messages": [{"text": "option?", "phase": "final_answer", "order": 2}]}}
        items, _ = collect([row(8, snapshot, "compacted")])
        self.assertEqual([i.text for i in items[:-1]], ["start", "option?", "yes"])

    def test_idless_copies_are_matched_by_occurrence_not_by_distinct_text(self):
        copy = message(None, "go")
        items, _ = collect([row(1, copy, path="old.jsonl"),
                            row(2, {"replacement_history": [copy, copy]}, "compacted")])
        self.assertEqual([i.path for i in items if i.kind == "user"], ["old.jsonl", "demo.jsonl"])

    def test_injections_unknown_authors_images_and_receipts(self):
        metadata = "internal_chat_message_metadata_passthrough"
        harness = message("h", "wake", **{metadata: {"content_item_kinds": ["skills.body"]}})
        image = message("u", "look")
        image["content"] += [{"type": "input_text", "text": "image wrapper"},
                             {"type": "input_image", "image_url": "not text"}]
        image[metadata] = {"content_item_kinds": ["user.text", "images.wrapper", "user.image"]}
        items, _ = collect([
            row(1, {"message": "plaintext summary",
                    "replacement_history": [harness, message(None, "plaintext summary")],
                    "retained_context": {"user_messages": [{"text": "wake", "message_id": "h"}]}},
                "compacted"),
            row(2, message("sys", "not human", "developer")),
            row(3, message("ctx", "<environment_context>")),
            row(4, message("unk", "other", **{metadata: {"content_item_kinds": ["future.role"]}})),
            row(5, image), row(6, {"type": "agent_message", "content": "peer"}),
            row(7, {"type": "custom_tool_call", "name": "build", "call_id": "x", "input": "go"}),
            row(8, {"type": "custom_tool_call_output", "call_id": "x", "output": {"exit_code": 1}}),
            row(9, {"type": "turn_aborted"}, "event_msg")])
        self.assertEqual([i.text for i in items if i.kind == "user"], ["look\n[image]"])
        self.assertEqual([i.kind for i in items],
                         ["summary", "boundary", "context", "user", "context", "call", "error", "event"])
        self.assertEqual(items[0].selector, "payload.message")
        self.assertIn("build:", items[-2].text)

    def test_shell_status_header_and_call_id_survive(self):
        items, _ = collect([row(1, {"message": "done"}, "compacted"),
                            row(2, {"type": "function_call_output", "call_id": "check",
                                    "output": "Chunk ID: fake\nProcess exited with code 2\nOutput:\nfailed"})])
        self.assertEqual((items[-1].kind, items[-1].tool_id), ("error", "check"))

    def test_no_snapshot_unusable_latest_or_later_rollback(self):
        base = [row(3, {"message": "earlier"}, "compacted")]
        self.assertIsNone(collect([]))
        for invalid in (None, {}, {"replacement_history": ["unknown"]}):
            self.assertIsNone(collect(base + [row(4, invalid, "compacted")]))
        rollback = row(2, {"type": "thread_rolled_back"}, "event_msg")
        self.assertIsNone(collect(base + [rollback]))
        self.assertIsNone(collect([row(1, message("revoked", "publish")), rollback] + base))
