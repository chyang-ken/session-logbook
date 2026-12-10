"""The memos behind the list and the reader: each must reuse work and never serve stale facts.

Opening a Session and refreshing the list used to re-derive whole-library facts on every
request: every Desktop descriptor parsed twice, conversation identity for every record, and a
comparison with every sibling transcript in the project directory. These tests pin the memos
that replaced that work to two properties: a repeated question is answered from the memo, and
any change to what the answer depends on produces a fresh answer.

All fixtures are synthetic: invented uuids, invented paths, invented text.
"""
import json
import os
import random
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import server
from sources import claude_desktop as desktop
from sources import claude_history
from sources import session_identity

R1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
R2 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
R3 = "cccccccc-cccc-cccc-cccc-cccccccccccc"
LONE = "dddddddd-dddd-dddd-dddd-dddddddddddd"
FORK = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
CONVERSATION = "local_aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

# Card fields the scan writes that conversation identity must never depend on. If identity
# starts reading one of them, add it to session_identity.IDENTITY_FIELDS instead.
VOLATILE_FIELDS = ("activity_at", "activity_at_iso", "antigravity_fingerprint", "cli_version",
                   "codex_archived", "custom_title", "devin_fingerprint", "first_user_msg",
                   "last_stop_reason", "model", "mtime", "mtime_iso", "recent_msgs",
                   "single_turn", "size", "source_kind", "user_turn_count", "parse_error")


class DescriptorFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.descriptors = self.root / "descriptors"
        self.folder = self.descriptors / "account" / "workspace"
        self.folder.mkdir(parents=True)
        self.project = str(self.root / "project")
        self.items = []
        for sid in (R1, R2, R3, LONE):
            path = self.root / (sid + ".jsonl")
            path.write_text("{}\n")
            self.items.append({"id": sid, "source": "claude", "project_path": self.project,
                               "jsonl_path": str(path), "display_title": "Example " + sid[0]})
        self.value = {"sessionId": CONVERSATION, "cliSessionId": R3, "cwd": self.project,
                      "priorCliSessionIds": [R1, R2],
                      "rewindEdges": [self.edge(R1, R2), self.edge(R2, R3)],
                      "someLargeFieldNobodyReads": ["x" * 50] * 20}
        self.save()

    def edge(self, parent, child):
        return {"parent": parent, "child": child, "forkPoint": "example-message",
                "at": 123456, "cwd": self.project}

    def save(self, value=None, name="local_example.json"):
        (self.folder / name).write_text(json.dumps(self.value if value is None else value))


class DescriptorCacheTests(DescriptorFixture):
    def test_paths_and_order_match_the_pathlib_glob_they_replace(self):
        # '-' sorts before '/' as a character but after it as a path component.
        for account, folder in (("a", "b"), ("a-b", "c"), ("a.b", "c"), ("a", "b-c"), (".hidden", "x")):
            target = self.descriptors / account / folder
            target.mkdir(parents=True, exist_ok=True)
            (target / "local_one.json").write_text("{}")
            (target / "local_two.json").write_text("{}")
            (target / "other.json").write_text("{}")
        expected = [str(p) for p in sorted(self.descriptors.glob("*/*/local_*.json"))]
        self.assertEqual(desktop._descriptor_paths(str(self.descriptors)), expected)

    def test_only_the_keys_this_module_reads_are_kept(self):
        _, descriptors = desktop.descriptor_snapshot(self.descriptors)
        self.assertEqual(len(descriptors), 1)
        self.assertEqual(set(descriptors[0]), {"sessionId", "cliSessionId", "cwd",
                                               "priorCliSessionIds", "rewindEdges"})

    def test_a_settled_descriptor_is_parsed_once(self):
        with mock.patch.object(desktop, "RACY_SECONDS", 0.0):
            first = desktop.descriptor_snapshot(self.descriptors)
            reads = desktop.stats["descriptor_reads"]
            second = desktop.descriptor_snapshot(self.descriptors)
        self.assertEqual(desktop.stats["descriptor_reads"], reads)
        self.assertEqual(first, second)

    def test_a_rewrite_that_keeps_size_and_times_is_still_seen(self):
        """A coarse filesystem clock can leave every stat field unchanged across two writes."""
        real_stat = os.stat
        frozen = {}

        def stat(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            return frozen.setdefault(str(path), result)

        with mock.patch.object(desktop.os, "stat", stat):
            before = desktop.annotate_sessions(self.items, self.descriptors)
            self.value["cliSessionId"] = R2  # same length, so the same size on disk
            self.value["rewindEdges"] = [self.edge(R1, R2)]
            self.value["priorCliSessionIds"] = [R1, R3]
            self.save()
            after = desktop.annotate_sessions(self.items, self.descriptors)
        self.assertEqual(before[0]["rewind_current_session_id"], R3)
        self.assertEqual(after[0]["rewind_current_session_id"], R2)

    def test_a_changed_descriptor_changes_the_snapshot_signature(self):
        with mock.patch.object(desktop, "RACY_SECONDS", 0.0):
            first, _ = desktop.descriptor_snapshot(self.descriptors)
            # A different size on purpose: with the racy guard off, only the stat signature
            # can show the rewrite, and a coarse filesystem clock may not move within a test.
            self.value["cliSessionId"] = R2
            self.value["priorCliSessionIds"] = [R1]
            self.save()
            second, descriptors = desktop.descriptor_snapshot(self.descriptors)
        self.assertNotEqual(first, second)
        self.assertEqual(descriptors[0]["cliSessionId"], R2)

    def test_a_removed_descriptor_leaves_the_snapshot(self):
        desktop.descriptor_snapshot(self.descriptors)
        (self.folder / "local_example.json").unlink()
        signature, descriptors = desktop.descriptor_snapshot(self.descriptors)
        self.assertEqual((signature, descriptors), ((), []))

    def test_metadata_for_session_matches_the_annotated_card(self):
        """The reader asks for one card; it must get exactly what the list card carries."""
        cases = [self.value,
                 dict(self.value, rewindEdges=[self.edge(R1, R2)], cliSessionId=R2),
                 dict(self.value, rewindEdges=[]),
                 dict(self.value, cwd=str(self.root / "elsewhere"))]
        for value in cases:
            self.save(value)
            annotated = {item["id"]: item for item in desktop.annotate_sessions(self.items, self.descriptors)}
            for sid in (R1, R2, R3, LONE, "not-a-card"):
                expected = {key: annotated[sid][key] for key in
                            ("desktop_session_id", "rewind_history", "rewind_current_session_id")
                            if sid in annotated and key in annotated[sid]}
                self.assertEqual(desktop.metadata_for_session(sid, self.items, self.descriptors),
                                 expected, (value.get("cliSessionId"), sid))


class IdentityFixture(unittest.TestCase):
    """A Desktop conversation of three records, a fork, a Pi branch and a Codex fork."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.descriptors = self.root / "descriptors"
        (self.descriptors / "account" / "organization").mkdir(parents=True)
        self.project = str(self.root / "workspace")
        self.transcripts = self.root / "transcripts"
        self.transcripts.mkdir()
        self.descriptor = {"sessionId": CONVERSATION, "cliSessionId": R3, "cwd": self.project,
                           "priorCliSessionIds": [R1, R2],
                           "rewindEdges": [self.edge(R1, R2), self.edge(R2, R3)]}
        self.write_descriptor()
        self.metas = [self.card(R1), self.card(R2), self.card(R3), self.card(LONE),
                      self.card(FORK, head_session_id=R3),
                      self.card("pi-parent", source="pi"),
                      self.card("pi-child", source="pi", pi_parent_path="pi-parent.jsonl"),
                      self.card("codex-child", source="codex",
                                codex_fork={"session_id": "codex-parent", "kind": "user"}),
                      self.card("codex-parent", source="codex")]
        for patch in (mock.patch.object(desktop, "DESKTOP_ROOT", self.descriptors),
                      mock.patch.dict(server._identity_memo, {}, clear=True)):
            patch.start()
            self.addCleanup(patch.stop)

    def edge(self, parent, child):
        return {"parent": parent, "child": child, "forkPoint": "record-uuid",
                "at": 100, "cwd": self.project}

    def write_descriptor(self):
        (self.descriptors / "account" / "organization" / "local_conversation.json").write_text(
            json.dumps(self.descriptor))

    def card(self, record_id, **extra):
        path = self.transcripts / (record_id + ".jsonl")
        path.write_text("{}\n")
        item = {"id": record_id, "source": "claude", "project_path": self.project,
                "jsonl_path": str(path), "compaction_parent_uuids": []}
        for index, field in enumerate(VOLATILE_FIELDS):
            item[field] = f"{field}-{record_id}-{index}"
        item.update(extra)
        return item

    def facts(self, metas=None):
        return server.identity_facts(self.metas if metas is None else metas)


class IdentityMemoTests(IdentityFixture):
    def test_the_fixture_exercises_every_identity_rule_it_claims(self):
        by_record, index = self.facts()
        self.assertEqual(by_record[R1]["conversation_current_id"], R3)
        self.assertEqual(index[CONVERSATION], R3)
        self.assertEqual(by_record[FORK]["forked_from_record_id"], R3)
        self.assertEqual(by_record["pi-child"]["branch_parent_id"], "pi-parent")
        self.assertEqual(by_record["codex-child"]["branch_parent_id"], "codex-parent")

    def test_fields_outside_the_key_never_change_identity(self):
        """The memo key is exact only if nothing outside IDENTITY_FIELDS is read."""
        expected = session_identity.conversation_identity(
            self.metas, desktop.descriptor_memberships(), server.compaction_links(self.metas))
        for field in VOLATILE_FIELDS:
            changed = [dict(meta, **{field: ["changed", meta["id"]]}) for meta in self.metas]
            actual = session_identity.conversation_identity(
                changed, desktop.descriptor_memberships(), server.compaction_links(changed))
            for before, after in zip(expected, actual):
                for key in server.CONVERSATION_FIELDS:
                    self.assertEqual(before.get(key), after.get(key), (field, key))

    def test_a_repeated_question_is_answered_from_the_memo(self):
        first = self.facts()
        computed = server.identity_stats["computed"]
        # A transcript that grew changes its card but not its identity.
        grown = [dict(meta, mtime=meta["mtime"] + "1", size="larger", recent_msgs=["new"])
                 for meta in self.metas]
        self.assertEqual(self.facts(grown), first)
        self.assertEqual(server.identity_stats["computed"], computed)

    def test_record_order_never_changes_identity_or_misses_the_memo(self):
        """A Session that receives a message moves to the top of the list; nothing else moves."""
        first = self.facts()
        computed = server.identity_stats["computed"]
        for seed in range(3):
            shuffled = random.Random(seed).sample(self.metas, len(self.metas))
            self.assertEqual(server.identity_facts(shuffled), first)
            fresh = session_identity.conversation_identity(
                shuffled, desktop.descriptor_memberships(), server.compaction_links(shuffled))
            self.assertEqual({item["id"]: {k: item[k] for k in server.CONVERSATION_FIELDS if k in item}
                              for item in fresh}, first[0])
        self.assertEqual(server.identity_stats["computed"], computed)

    def test_an_identity_field_change_recomputes(self):
        self.facts()
        computed = server.identity_stats["computed"]
        moved = [dict(meta, head_session_id=R2) if meta["id"] == FORK else meta
                 for meta in self.metas]
        by_record, _ = self.facts(moved)
        self.assertEqual(server.identity_stats["computed"], computed + 1)
        self.assertEqual(by_record[FORK]["forked_from_record_id"], R2)

    def test_a_descriptor_change_recomputes(self):
        self.facts()
        self.descriptor["rewindEdges"] = [self.edge(R1, R2)]
        self.descriptor["cliSessionId"] = R2
        self.descriptor["priorCliSessionIds"] = [R1]
        self.write_descriptor()
        by_record, index = self.facts()
        self.assertEqual(index[CONVERSATION], R2)
        self.assertEqual(by_record[R3]["conversation_id"], R3)

    def test_a_removed_descriptor_recomputes(self):
        self.facts()
        (self.descriptors / "account" / "organization" / "local_conversation.json").unlink()
        by_record, index = self.facts()
        self.assertEqual(index, {})
        self.assertEqual(by_record[R1]["conversation_id"], R1)

    def test_list_cards_match_identity_computed_on_the_cards_themselves(self):
        """The list used to stamp identity on its state-enriched cards; it now reuses the memo.

        Both must produce the same cards, whatever personal state a record carries.
        """
        state = {R1: {"starred": True, "starred_at": "then", "note": "older"},
                 R3: {"title_override": "Renamed", "note": "current"},
                 FORK: {"archived": True, "archived_at": "then"}}
        with mock.patch.object(server, "_state", state):
            cards = server._session_cards(self.metas)
            # What the list did before: stamp identity on the cards after state and the
            # Desktop annotation were applied to them.
            enriched = server._session_cards(self.metas, conversation_facts={})
            reference = server._session_cards(self.metas, conversation_facts={
                item["id"]: {k: item[k] for k in server.CONVERSATION_FIELDS if k in item}
                for item in server.annotate_conversations(enriched)})
        self.assertEqual(json.dumps(cards, sort_keys=True), json.dumps(reference, sort_keys=True))
        by_id = {card["id"]: card for card in cards}
        self.assertTrue(by_id[R3]["starred"])
        self.assertEqual([h["session_id"] for h in by_id[R3]["rewind_history"]], [R2, R1])


class DescribeMemoTests(unittest.TestCase):
    """claude_history.describe compares a transcript with each sibling in its directory."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name) / "project"
        self.dir.mkdir()
        index = Path(self.temp.name) / "index.sqlite3"
        for patch in (mock.patch.dict(os.environ, {"SESSION_LOGBOOK_HISTORY_INDEX": str(index)}),
                      mock.patch.dict(claude_history._MEMORY, {}, clear=True),
                      mock.patch.dict(claude_history._DESCRIBED, {}, clear=True),
                      mock.patch.dict(claude_history._UUID_MAPS, {}, clear=True)):
            patch.start()
            self.addCleanup(patch.stop)
        self.selected = self.write(R1, [self.row(R1, "u1"), self.row(R1, "u2")])
        self.sibling = self.write(R2, [self.row(R2, "x1")])

    def row(self, session_id, uuid, parent=None):
        return {"type": "user", "uuid": uuid, "parentUuid": parent, "sessionId": session_id,
                "timestamp": "2026-08-20T10:00:00Z", "message": {"content": "text " + uuid}}

    def write(self, name, rows, mode="w"):
        path = self.dir / (name + ".jsonl")
        with path.open(mode) as stream:
            for row in rows:
                stream.write(json.dumps(row, separators=(",", ":")) + "\n")
        return path

    def test_an_unchanged_directory_is_answered_from_the_memo(self):
        first = claude_history.describe(self.selected)
        computed = claude_history.describe_stats["computed"]
        second = claude_history.describe(self.selected)
        self.assertEqual(first, second)
        self.assertEqual(claude_history.describe_stats["computed"], computed)
        self.assertEqual(first, claude_history._describe(self.selected.resolve()))

    def test_the_answer_handed_out_is_a_copy(self):
        for _ in range(2):  # the first answer fills the memo, the second comes from it
            claude_history.describe(self.selected)["source_files"].append("mutated")
        self.assertNotIn("mutated", claude_history.describe(self.selected)["source_files"])

    def test_a_sibling_that_starts_sharing_history_is_seen(self):
        before = claude_history.describe(self.selected)
        self.assertEqual(len(before["source_files"]), 1)
        self.write(R2, [self.row(R2, "u1")], mode="a")  # now shares record u1
        after = claude_history.describe(self.selected)
        self.assertEqual([s["relation"] for s in after["source_files"]],
                         ["selected", "shared_history"])
        self.assertNotEqual(before["history_fingerprint"], after["history_fingerprint"])

    def test_the_selected_file_growing_is_seen(self):
        before = claude_history.describe(self.selected)
        self.write(R1, [self.row(R1, "u3", "u2")], mode="a")
        after = claude_history.describe(self.selected)
        self.assertEqual(after["source_files"][0]["last_line"], 3)
        self.assertNotEqual(before["history_fingerprint"], after["history_fingerprint"])

    def test_an_append_extends_the_index_and_its_digest(self):
        """summary() keeps the rows it has and hashes only the bytes it appends."""
        from sources import history_index
        first = claude_history.summary(self.selected)
        self.assertEqual(first["digest"], history_index.digest(self.selected, first["end"]).hexdigest())
        with self.selected.open("a") as stream:  # a complete row, then half of the next
            stream.write(json.dumps(self.row(R1, "u3", "u2"), separators=(",", ":")) + "\n{\"half\":")
        second = claude_history.summary(self.selected)
        self.assertIs(second["rows"][0], first["rows"][0])  # the append path ran
        self.assertEqual(len(first["rows"]), 2)  # and left the earlier answer alone
        self.assertEqual([r["uuid"] for r in second["rows"]], ["u1", "u2", "u3"])
        self.assertEqual(second["digest"], history_index.digest(self.selected, second["end"]).hexdigest())
        with self.selected.open("a") as stream:
            stream.write(" 1}\n")
        third = claude_history.summary(self.selected)
        self.assertIs(third["rows"][0], first["rows"][0])
        self.assertEqual(third["total_lines"], 4)
        self.assertEqual(third["digest"], history_index.digest(self.selected, third["end"]).hexdigest())

    def test_a_large_index_value_is_written_at_most_once_per_interval(self):
        """A live transcript's whole index value is not rewritten for every appended line."""
        with mock.patch.object(claude_history, "SAVE_ALWAYS_ROWS", 1), \
                mock.patch.dict(claude_history._LAST_SAVED, {}, clear=True):
            claude_history.summary(self.selected)
            saved = claude_history._load(self.selected.resolve())
            self.write(R1, [self.row(R1, "u3", "u2")], mode="a")
            claude_history.summary(self.selected)
            self.assertEqual(claude_history._load(self.selected.resolve())["total_lines"],
                             saved["total_lines"])  # deferred
            # Another reader (a new process, or this one after a restart) extends the older
            # saved value from its end and reaches the same answer.
            current = claude_history._MEMORY.pop(str(self.selected.resolve()))
            self.assertEqual(claude_history.summary(self.selected), current)
            claude_history._LAST_SAVED[str(self.selected.resolve())] -= claude_history.SAVE_INTERVAL
            self.write(R1, [self.row(R1, "u4", "u3")], mode="a")
            claude_history.summary(self.selected)
            self.assertEqual(claude_history._load(self.selected.resolve())["total_lines"], 4)

    def test_the_write_limit_holds_for_a_new_process(self):
        """Every Agent CLI call is a new process; it must not rewrite a value written just now."""
        with mock.patch.object(claude_history, "SAVE_ALWAYS_ROWS", 1), \
                mock.patch.dict(claude_history._LAST_SAVED, {}, clear=True):
            claude_history.summary(self.selected)
            saved = claude_history._load(self.selected.resolve())
            self.assertNotIn("_saved_at", saved)
            for _ in range(2):  # two more "processes", each starting from the saved value
                claude_history._MEMORY.clear()
                claude_history._LAST_SAVED.clear()
                self.write(R1, [self.row(R1, "u%d" % (3 + _), "u2")], mode="a")
                claude_history.summary(self.selected)
            self.assertEqual(claude_history._load(self.selected.resolve())["total_lines"],
                             saved["total_lines"])

    def test_a_small_index_value_is_always_written(self):
        with mock.patch.dict(claude_history._LAST_SAVED, {}, clear=True):
            claude_history.summary(self.selected)
            self.write(R1, [self.row(R1, "u3", "u2")], mode="a")
            claude_history.summary(self.selected)
            self.assertEqual(claude_history._load(self.selected.resolve())["total_lines"], 3)

    def test_a_new_sibling_file_is_seen(self):
        claude_history.describe(self.selected)
        self.write(R3, [self.row(R3, "u2")])
        after = claude_history.describe(self.selected)
        self.assertIn(str(self.dir.resolve() / (R3 + ".jsonl")),
                      [s["path"] for s in after["source_files"]])


class ConversationCacheTests(unittest.TestCase):
    """Opening a Session again reuses its parse until the file or its siblings change."""

    CWD = "/Users/alice/my-app"
    SLUG = "-Users-alice-my-app"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.projects = self.root / "projects"
        (self.projects / self.SLUG).mkdir(parents=True)
        self.path = self.projects / self.SLUG / (R1 + ".jsonl")
        self.append(self.turn("user", "first question", "u1", None),
                    self.turn("assistant", "first answer", "a1", "u1"))
        patches = [
            mock.patch.dict(os.environ, {"SESSION_LOGBOOK_HISTORY_INDEX": str(self.root / "index.sqlite3")}),
            mock.patch.object(server, "PROJECTS_DIR", self.projects),
            mock.patch.object(server, "STATE_FILE", self.root / "state.json"),
            mock.patch.object(server, "SCAN_CACHE_FILE", self.root / "scan-cache.json"),
            mock.patch.object(server, "_state", {}),
            mock.patch.object(server, "_state_loaded", True),
            mock.patch.object(desktop, "DESKTOP_ROOT", self.root / "no-descriptors"),
            mock.patch.object(server.codex_source, "scan_sessions", return_value=[]),
            mock.patch.object(server.codex_source, "CODEX_ROOT", self.root / "no-codex"),
            mock.patch.object(server.codex_source, "CODEX_ARCHIVED_ROOT", self.root / "no-codex-archive"),
            mock.patch.object(server.ag_source, "scan_sessions", return_value=[]),
            mock.patch.object(server.pi_source, "scan_sessions", return_value=[]),
            mock.patch.object(server.kimi_source, "scan_sessions", return_value=[]),
            mock.patch.object(server.devin_source, "scan_sessions", return_value=[]),
            mock.patch.dict(server._cache, {}, clear=True),
            mock.patch.dict(server._CONVERSATIONS, {}, clear=True),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        server._conversation_memo.update(generation=None, at=0.0, index={}, by_record={})
        server.scan_sessions(force=True)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = mock.patch.object(server, "PORT", self.httpd.server_address[1])  # Host check
        port.start()
        self.addCleanup(port.stop)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def turn(self, role, text, uuid, parent):
        row = {"type": role, "uuid": uuid, "parentUuid": parent, "sessionId": R1,
               "timestamp": "2026-08-20T10:00:00Z", "cwd": self.CWD}
        if role == "user":
            row["message"] = {"role": "user", "content": text}
        else:
            row["message"] = {"role": "assistant", "content": [{"type": "text", "text": text}],
                              "stop_reason": "end_turn"}
        return row

    def append(self, *rows):
        with self.path.open("a") as stream:
            for row in rows:
                stream.write(json.dumps(row, separators=(",", ":")) + "\n")

    def get(self, path):
        url = f"http://127.0.0.1:{self.httpd.server_address[1]}{path}"
        with urllib.request.urlopen(url, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))

    def texts(self, body):
        return [turn.get("text") for turn in body["turns"]]

    def test_a_second_open_reuses_the_parse(self):
        before = dict(server.conversation_cache_stats)
        first = self.get(f"/api/sessions/{R1}/conversation")
        second = self.get(f"/api/sessions/{R1}/conversation")
        self.assertEqual(first, second)
        self.assertEqual(server.conversation_cache_stats["parsed"] - before["parsed"], 1)
        self.assertEqual(server.conversation_cache_stats["reused"] - before["reused"], 1)

    def test_a_grown_file_is_parsed_again(self):
        first = self.get(f"/api/sessions/{R1}/conversation")
        self.append(self.turn("user", "second question", "u2", "a1"))
        second = self.get(f"/api/sessions/{R1}/conversation")
        self.assertNotEqual(first["fingerprint"], second["fingerprint"])
        self.assertEqual(self.texts(second)[-1], "second question")

    def test_callers_get_their_own_turns(self):
        mine = server._cached_conversation(self.path, False, True)
        for turn in mine["turns"]:
            turn.pop("line")
            turn["window_role"] = "inherited"
        again = server._cached_conversation(self.path, False, True)
        self.assertTrue(all("line" in turn and "window_role" not in turn for turn in again["turns"]))

    def test_a_sibling_growing_reuses_the_parse_but_reports_the_sibling(self):
        first = self.get(f"/api/sessions/{R1}/conversation")
        parsed = server.conversation_cache_stats["parsed"]
        sibling = self.projects / self.SLUG / (R2 + ".jsonl")
        sibling.write_text(json.dumps(dict(self.turn("user", "first question", "u1", None),
                                           sessionId=R2), separators=(",", ":")) + "\n")
        second = self.get(f"/api/sessions/{R1}/conversation")
        self.assertEqual(server.conversation_cache_stats["parsed"], parsed)
        self.assertEqual(second["turns"], first["turns"])
        self.assertEqual([s["relation"] for s in second["source_files"]],
                         ["selected", "shared_history"])
        self.assertNotEqual(first["fingerprint"], second["fingerprint"])

    def test_the_cached_answer_matches_a_fresh_parse(self):
        self.get(f"/api/sessions/{R1}/conversation")
        cached = server._cached_conversation(self.path, False, False)
        self.assertEqual(cached, server.extract_conversation(self.path))


if __name__ == "__main__":
    unittest.main()
