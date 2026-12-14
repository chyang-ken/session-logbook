"""Versioned, newest-first windows over immutable dashboard cards."""
import hashlib
import json
import math
import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from functools import lru_cache
from threading import Lock

from sources.activity import activity_time


@lru_cache(maxsize=8192)
def project_key(path):
    """Match the dashboard's two-level key, including deleted worktree paths."""
    path = re.sub(r"/\.worktrees/.+$|/\.claude/worktrees/.+$", "", path or "")
    if not path:
        return "No workspace"
    home = re.fullmatch(r"/(?:Users|home)/[^/]+(?:/(.*))?", path)
    if home:
        path = home.group(1) or ""
        if not path:
            return "~"
    parts = [part for part in path.split("/") if part]
    return "/".join(parts[-2:]) or "(root)"


@dataclass(frozen=True)
class Filters:
    view: str
    source: str
    hide_suspected: bool
    recent_days: int
    scope: str
    project: str

    def scope_for(self, card, now):
        if card["archived"]:
            return "archived"
        if card["starred"]:
            return "starred"
        if self.recent_days == 0 or activity_time(card) > now - self.recent_days * 86400:
            return "recent"
        return "dusty"

    def tag(self):
        return hashlib.sha256(json.dumps(self.__dict__, sort_keys=True).encode()).hexdigest()[:16]


def _number(raw, minimum, maximum, name):
    if not re.fullmatch(r"[0-9]{1,10}", raw):
        raise ValueError("invalid " + name)
    value = int(raw)
    if not minimum <= value <= maximum:
        raise ValueError("invalid " + name)
    return value


def _token(token, filters, parts):
    fields = token.split(".")
    if (len(fields) != parts or not re.fullmatch(r"[a-f0-9]{32}", fields[0])
            or fields[1] != filters.tag()):
        return None
    if any(not re.fullmatch(r"[0-9]{1,12}", field) for field in fields[2:]):
        return None
    return fields[0], int(fields[2]), int(fields[3]) if parts == 4 else 0


class Snapshot:
    def __init__(self, cards, previous):
        self.key = uuid.uuid4().hex
        self.cards = {}
        self.selections = OrderedDict()
        self.selection_lock = Lock()
        # The preceding versions normally share every card except the handful a
        # source or the user just changed. Never copy a transcript or preview here.
        for card in sorted(cards, key=activity_time, reverse=True):
            sid = card["id"]
            if (card.get("conversation_current_id") or sid) != sid:
                continue
            old = previous.cards.get(sid) if previous else None
            self.cards[sid] = old if old == card else card

    def select(self, filters, now):
        with self.selection_lock:
            cached = self.selections.get(filters)
            if cached and cached[0] <= now < cached[1]:
                return cached[2]
            value, expires = self._select(filters, now)
            self.selections[filters] = now, expires, value
            self.selections.move_to_end(filters)
            if len(self.selections) > 8:
                self.selections.popitem(last=False)
            return value

    def _select(self, filters, now):
        ids, groups = [], {}
        expires = float("inf")
        source_total = hidden = 0
        for sid, card in self.cards.items():
            if filters.source != "all" and card.get("source", "claude") != filters.source:
                continue
            source_total += 1
            if (filters.hide_suspected and card.get("user_turn_count") == 1
                    and card.get("single_turn") is not False and not card.get("human_confirmed")):
                hidden += 1
                continue
            active_at = activity_time(card)
            scope = filters.scope_for(card, now)
            if scope == "recent" and filters.recent_days:
                expires = min(expires, math.ceil(active_at + filters.recent_days * 86400))
            if (filters.view == "timeline" and scope == "archived") or (filters.scope and scope != filters.scope):
                continue
            if filters.view in ("project", "status"):
                # The status view is the project view without the project level: one group
                # per scope, keyed "" (project_key never returns ""), so the dashboard pages
                # a whole section through the same window machinery as a project group.
                path = card.get("project_path") or ""
                key = project_key(path) if filters.view == "project" else ""
                if filters.project and key != filters.project:
                    continue
                if not filters.project:
                    group = groups.get((scope, key))
                    if group is None:
                        group = groups[scope, key] = dict(scope=scope, key=key, count=0,
                            mostRecent=activity_time(card), recentCount=0, paths={},
                            current_path=path if key else "")
                    group["count"] += 1
                    if active_at >= now - 86400:
                        group["recentCount"] += 1
                        expires = min(expires, math.floor(active_at + 86400) + 1)
                    if key:
                        group["paths"][path or "No workspace"] = None
            ids.append(sid)
        for group in groups.values():
            group["paths"] = list(group["paths"])
        return (ids, list(groups.values()), source_total, hidden), expires


class SessionFeed:
    """Retain several immutable versions so concurrent pagers and polling tabs agree."""
    def __init__(self, refresh):
        self.refresh = refresh
        self.versions = OrderedDict()
        self.lock = Lock()
        self.refresh_lock = Lock()

    def page(self, qs):
        def get(name, default=""):
            return (qs.get(name) or [default])[0]

        view, days, hide = get("view", "timeline"), get("recent_days", "7"), get("hide_suspected", "0")
        scope = get("scope")
        if (view not in ("timeline", "project", "status") or hide not in ("0", "1")
                or scope not in ("", "recent", "starred", "dusty", "archived")
                or (get("project") and view != "project")):
            raise ValueError("invalid session feed filter")
        filters = Filters(view, get("source", "all"), hide == "1",
                          0 if days == "all" else _number(days, 1, 36500, "recent_days"),
                          scope, get("project"))
        limit = _number(get("limit", "50"), 1 if view == "timeline" else 0, 200, "limit")
        loaded = _number(get("loaded", str(limit)), 0, 2**31 - 1, "loaded")
        cursor, since = get("cursor"), get("since")
        identities = get("identities", "0")
        if ((cursor and since) or identities not in ("0", "1")
                or get("refresh", "0") not in ("0", "1")):
            raise ValueError("invalid session feed request")
        requested_at = time.time()
        now = int(requested_at)
        token = _token(cursor or since, filters, 4 if cursor else 3) if cursor or since else None
        with self.lock:
            prior = self.versions.get(token[0]) if token and token[1] <= now else None
        if cursor and prior:
            snapshot, moment, offset = prior, token[1], token[2]
        else:
            # Serialize publishers while already pinned pagers remain independent of a scan.
            with self.refresh_lock:
                with self.lock:
                    snapshot = next(reversed(self.versions.values()), None)
                refresh_after = requested_at if get("refresh") == "1" else None
                cards = self.refresh(snapshot is None, refresh_after)
                if cards is not None:
                    snapshot = Snapshot(cards, snapshot)
                    with self.lock:
                        self.versions[snapshot.key] = snapshot
                        if len(self.versions) > 8:
                            self.versions.popitem(last=False)
            moment, offset = int(time.time()), 0

        selection = snapshot.select(filters, moment)
        ids, groups, source_total, hidden = selection
        reset = bool((cursor or since) and not prior)
        if offset > len(ids):
            raise ValueError("invalid session feed offset")
        end = min(len(ids), offset + limit)
        revision = f"{snapshot.key}.{filters.tag()}.{moment}"
        result = dict(revision=revision, reset=reset, total=len(ids), source_total=source_total,
                      hidden_suspected=hidden, removed=[])
        chosen = ids[offset:end]
        old_groups = None
        if since and prior:
            old_selection = prior.select(filters, token[1])
            old_ids, old_groups, _, _ = old_selection
            if prior is snapshot and (selection is old_selection or moment == token[1]):
                revision = result["revision"] = since
            before = set(old_ids[:loaded])
            end = min(len(ids), loaded)
            window = ids[:end]
            result["removed"] = sorted(before.difference(window))
            chosen = [sid for sid in window if sid not in before
                      or snapshot.cards[sid] is not prior.cards.get(sid)
                      or filters.scope_for(snapshot.cards[sid], moment) !=
                         filters.scope_for(prior.cards[sid], token[1])]
        result["next"] = f"{revision}.{end}" if limit and end < len(ids) else None
        if old_groups != groups:
            result["groups"] = groups
        if identities == "1":
            result["identities"] = [
                dict(id=sid, conversation_id=snapshot.cards[sid].get("conversation_id") or sid,
                     scope=filters.scope_for(snapshot.cards[sid], moment),
                     project_path=snapshot.cards[sid].get("project_path")) for sid in ids]
            chosen = []
        result["cards"] = [dict(snapshot.cards[sid], scope=filters.scope_for(snapshot.cards[sid], moment))
                           for sid in chosen]
        return result
