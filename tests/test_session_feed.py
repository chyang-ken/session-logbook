"""Synthetic lists, pinned pagers and polling windows for the ordinary dashboard."""
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from sources import session_feed


NOW = 1900000000


def card(sid, age=0, **fields):
    return dict(dict(id=sid, source="codex", activity_at=NOW - age,
                     archived=False, starred=False, project_path="/home/alice/one", user_turn_count=2),
                **fields)


def ids(cards):
    return [row["id"] for row in cards]


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.cards = [card(str(i), i) for i in range(10)]
        self.dirty = True
        self.feed = session_feed.SessionFeed(self.refresh)
        self.clock = mock.patch.object(session_feed.time, "time", return_value=NOW).start()
        self.addCleanup(mock.patch.stopall)

    def refresh(self, cold, refresh_after):
        if self.dirty or cold:
            self.dirty = False
            return self.cards

    def page(self, **filters):
        return self.feed.page({k: [str(v)] for k, v in filters.items()})

    def test_append_update_delete_and_two_pinned_pages(self):
        first = self.page(limit=3)
        self.assertEqual(ids(first["cards"]), ["0", "1", "2"])
        self.cards = [dict(c, note="edited") if c["id"] == "4" else c
                      for c in self.cards if c["id"] != "2"] + [card("new", -5), card("newer", -6)]
        self.dirty = True
        delta = self.page(limit=3, loaded=6, since=first["revision"])
        self.assertEqual(ids(delta["cards"]), ["newer", "new", "4"])
        self.assertEqual(delta["removed"], ["2", "5"])
        self.assertNotEqual(delta["revision"], first["revision"])
        with mock.patch.object(self.feed, "refresh", side_effect=AssertionError("cursor rescanned")):
            second = self.page(limit=3, cursor=first["next"])
            self.assertEqual(ids(second["cards"]), ["3", "4", "5"])
            self.assertNotIn("note", second["cards"][1])
            self.assertEqual(ids(self.page(limit=3, cursor=delta["next"])["cards"]), ["5", "6", "7"])
        self.clock.return_value += 4
        same = self.page(limit=3, loaded=6, since=delta["revision"])
        self.assertEqual((same["cards"], same["removed"], same["revision"]), ([], [], delta["revision"]))
        self.assertNotIn("groups", same)

    def test_directory_counts_archives_confirmation_and_group_actions(self):
        self.cards = [
            card("current", conversation_id="conv"), card("old-record", conversation_current_id="current"),
            card("archive", archived=True), card("star", starred=True),
            card("other", 8*86400, project_path="/home/alice/two"), card("suspect", user_turn_count=1),
            card("human", 2, user_turn_count=1, human_confirmed=True),
            card("worker", 3, user_turn_count=1, single_turn=False),
            card("pi", source="pi")]
        timeline = self.page(source="codex", hide_suspected=1)
        self.assertEqual((timeline["total"], timeline["hidden_suspected"], timeline["source_total"]), (5, 1, 7))
        args = dict(view="project", source="codex", hide_suspected=1)
        directory = self.page(limit=0, **args)
        self.assertEqual(directory["cards"], [])
        groups = {(g["scope"], g["key"]): g for g in directory["groups"]}
        self.assertEqual(groups["recent", "one"]["count"], 3)
        self.assertEqual(groups["recent", "one"]["current_path"], "/home/alice/one")
        self.assertEqual(groups["dusty", "two"]["recentCount"], 0)
        self.assertEqual(groups["archived", "one"]["count"], 1)
        members = self.page(scope="recent", project="one", identities=1, **args)
        self.assertEqual(members["cards"], [])
        self.assertEqual(ids(members["identities"]), ["current", "human", "worker"])
        self.assertEqual(members["identities"][0]["conversation_id"], "conv")
        self.assertEqual(self.page(recent_days="all", scope="dusty", **args)["total"], 0)
        for path, key in ((None, "No workspace"), ("/home/alice", "~"), ("/", "(root)"),
                          ("/a/b/c", "b/c"), ("/Users/alice/a/b/.worktrees/branch/sub", "a/b"),
                          ("/Users/alice/a/b/.claude/worktrees/branch/sub", "a/b")):
            self.assertEqual(session_feed.project_key(path), key)

    def test_status_view_is_the_project_view_without_projects(self):
        self.cards = [
            card("a", 1), card("b", 2, project_path="/home/alice/two"), card("c", 3, project_path=None),
            card("star", 4, starred=True, project_path="/home/alice/two"),
            card("old", 9*86400), card("old-two", 10*86400, project_path="/home/alice/two"),
            card("archive", 5, archived=True), card("archive-star", 6, archived=True, starred=True),
            card("suspect", 7, user_turn_count=1)]
        args = dict(hide_suspected=1)
        directory = self.page(view="status", limit=0, **args)
        self.assertEqual(directory["cards"], [])
        self.assertEqual({(g["scope"], g["key"]): g["count"] for g in directory["groups"]},
                         {("recent", ""): 3, ("starred", ""): 1, ("dusty", ""): 2, ("archived", ""): 2})
        self.assertEqual(directory["groups"][0]["paths"], [])
        project = self.page(view="project", limit=0, **args)
        for scope in ("recent", "starred", "dusty", "archived"):
            # One section holds exactly what that section's project groups hold, in one list.
            self.assertEqual(sum(g["count"] for g in project["groups"] if g["scope"] == scope),
                             next(g["count"] for g in directory["groups"] if g["scope"] == scope))
            flat = self.page(view="status", scope=scope, identities=1, **args)["identities"]
            grouped = self.page(view="project", scope=scope, identities=1, **args)["identities"]
            self.assertEqual(ids(flat), ids(grouped))
            self.assertTrue(all(row["scope"] == scope for row in flat))
        recent = self.page(view="status", scope="recent", limit=2, **args)
        self.assertEqual(ids(recent["cards"]), ["a", "b"])
        self.assertEqual(ids(self.page(view="status", scope="recent", limit=2, cursor=recent["next"],
                                       **args)["cards"]), ["c"])
        with self.assertRaises(ValueError):
            self.page(view="status", project="one")

    def test_time_boundaries_without_source_changes(self):
        self.cards = [card("edge", 86400-1), card("always-starred", 0, starred=True)]
        args = dict(view="project", recent_days=1, limit=1)
        directory = self.page(**args)
        self.clock.return_value += 2
        delta = self.page(since=directory["revision"], loaded=2, **args)
        self.assertEqual(ids(delta["cards"]), ["edge"])
        self.assertEqual(delta["cards"][0]["scope"], "dusty")
        self.assertEqual(delta["groups"][-1]["recentCount"], 0)
        second = self.page(cursor=directory["next"], **args)
        self.assertEqual(second["cards"][0]["scope"], "recent")

    def test_invalid_filter_expired_or_mismatched_cursor_restarts_first_page(self):
        first = self.page(limit=2)
        second = self.page(limit=2, cursor=first["next"])
        self.assertTrue(self.page(source="pi", cursor=second["next"])["reset"])
        for i in range(9):
            self.cards = self.cards + [card("new" + str(i), -i-1)]
            self.dirty = True
            self.page(limit=2)
        for key, value in (("cursor", second["next"]), ("since", first["revision"]), ("cursor", "invalid")):
            page = self.page(limit=2, loaded=4, **{key: value})
            self.assertTrue(page["reset"])
            self.assertEqual(ids(page["cards"]), ["new8", "new7"])
            self.assertEqual(ids(self.page(limit=2, cursor=page["next"])["cards"]), ["new6", "new5"])
        for invalid in (dict(limit=-1), dict(limit=10000), dict(loaded=-1), dict(refresh=2),
                        dict(view="invalid"), dict(recent_days="bad"), dict(cursor="a", since="b")):
            with self.assertRaises(ValueError):
                self.page(**invalid)

    def test_pinned_cursor_does_not_wait_for_another_tabs_slow_refresh(self):
        first = self.page(limit=2)
        started, finish = threading.Event(), threading.Event()

        def slow_refresh(cold, refresh_after):
            started.set()
            finish.wait(10)
            return None

        with mock.patch.object(self.feed, "refresh", side_effect=slow_refresh):
            with ThreadPoolExecutor(max_workers=2) as pool:
                syncing = pool.submit(self.page, refresh=1, since=first["revision"])
                try:
                    self.assertTrue(started.wait(2))
                    pinned = pool.submit(self.page, limit=2, cursor=first["next"])
                    self.assertEqual(ids(pinned.result(timeout=2)["cards"]), ["2", "3"])
                finally:
                    finish.set()
                self.assertEqual(syncing.result(timeout=2)["cards"], [])

    def test_one_version_for_concurrent_tabs_and_synthetic_transfer(self):
        self.cards = [card(str(i), i, last_user_message="x"*1024) for i in range(10000)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            starts = list(pool.map(lambda _: self.page(limit=50), range(4)))
        self.assertEqual(len({start["revision"] for start in starts}), 1)
        first = starts[0]
        delta = self.page(limit=50, since=first["revision"])
        self.assertEqual(first["total"], 10000)
        self.assertLess(len(json.dumps(first)), len(json.dumps(self.cards)) // 100)
        self.assertLess(len(json.dumps(delta)), 512)
