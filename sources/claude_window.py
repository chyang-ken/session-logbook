"""Read a Claude conversation saved across several records as one window.

A Claude Desktop rewind or resume, and some compactions, start a new record (a new
transcript file) for what a person experiences as one conversation. The new file usually
opens with a copy of rows from earlier files, and the file before it can end with rows the
new file did not carry over. `session_identity` decides which records form a conversation;
this module only decides, row by row, how they join. Every surface that reads a window --
the browser reader, the Markdown and anchored exports, the handoff and the Agent CLI --
reads the tags computed here and never re-derives them.

Each row of each member record gets exactly one role:

* ``inherited``: its UUID already appeared in an earlier member (any earlier member, not
  only the previous one: a copied opening can reach back past its predecessor). A user,
  assistant or system row whose content differs from the earlier copy stays ``own`` and is
  reported as a ``content_conflict`` issue instead of being hidden.
* ``not_carried``: an own row of member k after the last row of member k whose UUID
  appears in member k+1. Those rows exist only in member k. Nothing here says why; the
  client's relation label (rewind, continuation, compaction) is reported as recorded.
* ``own``: everything else.

A window built for an export of a side chat has a fourth role, ``parent``: the rows its first
file copied from the session it was opened from (`own_part`). The reader never builds one.

One exception keeps real history visible. When member k+1 had already started before the
last of those rows was written, the two files ran side by side rather than one replacing the
other's end (seen once, after a compaction: 205 user turns kept going in the older file). The
rows stay ``own`` and the seam says ``parallel``.

Fail open: when member k shares no row with member k+1 the seam is unproven, and no row of
member k is marked ``not_carried``. Titles, timestamps and copied text are never evidence of
membership; this module is only called for records `session_identity` already grouped.

Coordinates never change: every row keeps its own file and physical line, so any anchor a
window surface prints still names a line in one real file. See
docs/decisions/2026-12-08-whole-window-reading.md.
"""
from collections import OrderedDict
import difflib
import json
import re
import threading
from pathlib import Path

from sources import claude_history
from sources.claude_text import anchored_user_text, normalize_record

RENDERED_TYPES = {'user', 'assistant', 'system'}
FIRST_MESSAGE_CHARS = 200
# A dropped message counts as sent again when the next file's first message matches it this
# closely. Measured on 2026-12-08: 35 of 58 dropped messages were followed by a near copy.
RESENT_RATIO = 0.8
RESENT_COMPARE_CHARS = 2_000

# One window per conversation: a live current file changes on every append, and each change
# replaces that conversation's entry instead of adding one.
_CACHE = OrderedDict()
_CACHE_LOCK = threading.Lock()
_CACHE_SIZE = 16

USER_BANNER_RE = re.compile(r"^(━+\s*\[U\d+\]\s+\[L\d+\]\s+USER\b.*?)(\s━+)$")
LEADING_ANCHOR_RE = re.compile(r"^\[L(\d+)\]")


def _read_row(path, row):
    with Path(path).open('rb') as stream:
        stream.seek(row['offset'])
        return normalize_record(json.loads(stream.read(row['end'] - row['offset'])))


class Window:
    """The members of one conversation, oldest first, with every row's role.

    Only small facts are kept: the per-row roles of inherited and not-carried rows, and a
    handful of rows (by reference to the history index) per part. Row bodies are read on
    demand.
    """

    def __init__(self, members, parent_cut=None):
        # members: [{'id', 'relation', 'path'}] oldest first, current last. `parent_cut` is the
        # last line of the first file that belongs to a side chat's parent.
        self.parts = [dict(member, path=str(Path(member['path']).resolve())) for member in members]
        self.values = [claude_history.summary(part['path']) for part in self.parts]
        self.issues = []
        self.roles = []         # per part: {line: 'inherited' | 'not_carried'}; absent = own
        self.origins = []       # per part: {line: 1-based part that first holds an inherited row}
        self._parallel = {}     # k -> (first line, last line) of rows that ran beside part k+1
        self._read_cache = {}
        self._classify()
        if parent_cut:
            self.roles[0].update({row['line']: 'parent' for row in self.values[0]['rows']
                                  if row['line'] <= parent_cut})
        self._facts = [self._part_rows(k) for k in range(len(self.parts))]
        self.user_turns = [facts['user_turns'] for facts in self._facts]
        self.offsets = [sum(self.user_turns[:k]) for k in range(len(self.parts))]
        self.seams = [self._seam(k) for k in range(len(self.parts) - 1)]

    # ---- reading rows --------------------------------------------------------------
    def _row(self, k, row):
        key = (k, row['line'])
        if key not in self._read_cache:
            try:
                self._read_cache[key] = _read_row(self.parts[k]['path'], row)
            except (OSError, ValueError):
                self._read_cache[key] = {}
        return self._read_cache[key]

    def _timestamp(self, k, row):
        value = self._row(k, row).get('timestamp') if row else None
        return value if isinstance(value, str) and value else None

    def _user_text(self, k, row):
        return (anchored_user_text(self._row(k, row)) or '') if row else ''

    # ---- classification ------------------------------------------------------------
    def _classify(self):
        origin = {}
        for k, value in enumerate(self.values):
            roles, origins = {}, {}
            for row in value['rows']:
                uuid = row['uuid']
                if not uuid:
                    continue
                if uuid in origin:
                    first_part, first_hash = origin[uuid]
                    if first_part == k:
                        continue  # An in-file copy; claude_history already renders it once.
                    if row['type'] in RENDERED_TYPES and row['hash'] != first_hash:
                        self.issues.append({'reason': 'content_conflict', 'part': k + 1,
                                            'line': row['line'], 'first_part': first_part + 1})
                        continue
                    roles[row['line']] = 'inherited'
                    origins[row['line']] = first_part + 1
                else:
                    origin[uuid] = (k, row['hash'])
            self.roles.append(roles)
            self.origins.append(origins)
        self._carried_cut = []
        for k, value in enumerate(self.values[:-1]):
            following = {row['uuid'] for row in self.values[k + 1]['rows'] if row['uuid']}
            carried = [row['line'] for row in value['rows'] if row['uuid'] in following]
            if not carried:
                self._carried_cut.append(None)
                continue
            cut = max(carried)
            self._carried_cut.append(cut)
            roles = self.roles[k]
            tail = [row for row in value['rows'] if row['line'] > cut and row['line'] not in roles]
            if tail and self._ran_beside(k, tail):
                self._parallel[k] = (tail[0]['line'], tail[-1]['line'])
                continue
            for row in tail:
                roles[row['line']] = 'not_carried'

    def _ran_beside(self, k, tail):
        """True when part k+1 had begun before part k's tail ended: two live branches."""
        last = next((self._timestamp(k, row) for row in reversed(tail) if row['uuid']), None)
        nxt = self.values[k + 1]['rows']
        first_own = next((row for row in nxt if row['uuid'] and row['line'] not in self.roles[k + 1]), None)
        started = self._timestamp(k + 1, first_own)
        return bool(last and started and started < last)

    def role(self, k, line):
        return self.roles[k].get(line, 'own')

    def origin(self, k, line):
        """The 1-based part that first holds an inherited row of part k, else None."""
        return self.origins[k].get(line)

    def _part_rows(self, k):
        """The few rows and counts the facts need, from one pass over part k's selected rows."""
        _, rows, _ = claude_history.selected(self.parts[k]['path'])
        roles = self.roles[k]
        facts = {'user_turns': 0, 'first_own': None, 'last_own': None, 'first_user': None,
                 'counts': {'own': 0, 'inherited': 0, 'not_carried': 0, 'parent': 0},
                 'dropped_first': None, 'dropped_last': None, 'dropped_rows': 0,
                 'dropped_users': 0, 'dropped_last_user': None, 'dropped_reply': False,
                 'parallel_users': 0, 'late_repeats': 0}
        parallel = self._parallel.get(k)
        for row in rows:
            role = roles.get(row['line'], 'own')
            if row['uuid']:
                facts['counts'][role] += 1
            if role == 'parent':
                continue
            if role == 'not_carried':
                facts['dropped_first'] = facts['dropped_first'] or row
                facts['dropped_last'] = row
                facts['dropped_rows'] += 1
                if row['user_turn']:
                    facts['dropped_users'] += 1
                    facts['dropped_last_user'] = row
                facts['dropped_reply'] = facts['dropped_reply'] or row['type'] == 'assistant'
                continue
            if role == 'inherited':
                if facts['first_own'] is not None and row['type'] in RENDERED_TYPES:
                    facts['late_repeats'] += 1
                continue
            if row['user_turn']:
                facts['user_turns'] += 1
                facts['first_user'] = facts['first_user'] or row
                if parallel and parallel[0] <= row['line'] <= parallel[1]:
                    facts['parallel_users'] += 1
            if row['uuid']:
                facts['first_own'] = facts['first_own'] or row
                facts['last_own'] = row
        return facts

    # ---- facts ---------------------------------------------------------------------
    def _seam(self, k):
        """How part k+1 follows part k (0-based k)."""
        facts, nxt = self._facts[k], self._facts[k + 1]
        dropped_first, dropped_last = facts['dropped_first'], facts['dropped_last']
        parallel = self._parallel.get(k)
        seam = {'from_part': k + 1, 'to_part': k + 2, 'relation': self.parts[k + 1].get('relation'),
                'proven': self._carried_cut[k] is not None,
                'parallel': parallel is not None,
                'parallel_user_turns': facts['parallel_users'] if parallel else 0,
                'parallel_first_line': parallel[0] if parallel else None,
                'parallel_last_line': parallel[1] if parallel else None,
                'not_carried_user_turns': facts['dropped_users'],
                'not_carried_rows': facts['dropped_rows'],
                'not_carried_first_line': dropped_first['line'] if dropped_first else None,
                'not_carried_last_line': dropped_last['line'] if dropped_last else None,
                'has_reply': facts['dropped_reply'],
                'resent': False,
                'repeated_rows': nxt['counts']['inherited'],
                'repeated_later_rows': nxt['late_repeats']}
        if facts['dropped_last_user'] is not None and nxt['first_user'] is not None:
            before = self._user_text(k, facts['dropped_last_user'])[:RESENT_COMPARE_CHARS]
            after = self._user_text(k + 1, nxt['first_user'])[:RESENT_COMPARE_CHARS]
            seam['resent'] = bool(before and after) and (
                difflib.SequenceMatcher(None, before, after).ratio() >= RESENT_RATIO)
        return seam

    def part_facts(self, k):
        part, facts = self.parts[k], self._facts[k]
        first_message = self._user_text(k, facts['first_user'])
        return {'index': k + 1, 'id': part['id'], 'relation': part.get('relation'),
                'path': part['path'], 'is_current': k == len(self.parts) - 1,
                'first_ts': self._timestamp(k, facts['first_own']),
                'last_ts': self._timestamp(k, facts['last_own']),
                'user_turns': self.user_turns[k],
                'first_turn_number': self.offsets[k] + 1 if self.user_turns[k] else None,
                'first_message': (first_message[:FIRST_MESSAGE_CHARS] +
                                  ('…' if len(first_message) > FIRST_MESSAGE_CHARS else '')),
                'rows': {role: n for role, n in facts['counts'].items() if n or role != 'parent'}}

    def manifest(self, conversation_id=None):
        parts = [self.part_facts(k) for k in range(len(self.parts))]
        stamps = [p['first_ts'] for p in parts if p['first_ts']] + [p['last_ts'] for p in parts if p['last_ts']]
        return {'conversation_id': conversation_id, 'current_id': self.parts[-1]['id'],
                'parts': parts, 'seams': self.seams, 'issues': self.issues,
                'totals': {'parts': len(parts), 'user_turns': sum(self.user_turns),
                           'first_ts': min(stamps) if stamps else None,
                           'last_ts': max(stamps) if stamps else None}}

    # ---- reading -------------------------------------------------------------------
    def feed(self, k, roles=('own',)):
        """`(line, record)` pairs of part k in the given roles, numbered across the window."""
        part = self.parts[k]
        value, rows, _ = claude_history.selected(part['path'])
        picked, number = [], self.offsets[k]
        for row in rows:
            role = self.role(k, row['line'])
            if role not in roles:
                continue
            if role == 'own' and row['user_turn']:
                number += 1
            picked.append(dict(row, user_turn_number=number if role == 'own' else 0))
        return claude_history.read_rows(part['path'], picked, value)

    def render_anchored(self):
        """The window's own rows as one anchored body.

        A turn banner names its file (`· F<k>`), so `[L#]` under it is a line of that file. A
        row that sits under a banner from another file -- the first rows of a file that
        continues a turn -- names its own file: `[F<k>:L#]`.
        """
        from sources import anchored_transcript
        out = []
        for k, part in enumerate(self.parts):
            body = anchored_transcript.render_claude(part['path'], records=self.feed(k))
            under_own_banner = k == 0
            for line in body.splitlines():
                match = USER_BANNER_RE.match(line)
                if match:
                    line = f"{match.group(1)} · F{k + 1}{match.group(2)}"
                    under_own_banner = True
                elif not under_own_banner:
                    line = LEADING_ANCHOR_RE.sub(f"[F{k + 1}:L\\1]", line)
                out.append(line)
        return "\n".join(out).strip("\n")

    def describe_seam(self, seam):
        """One English sentence for a seam, shared by the exports and the CLI header."""
        relation = {'rewind': 'the app recorded a rewind',
                    'continuation': 'the app recorded a continuation',
                    'compaction-continuation': 'it continued after a compaction'}.get(
                        seam['relation'], 'the app recorded no reason')
        text = f"F{seam['to_part']} starts a new file; {relation}."
        if not seam['proven']:
            return text + (f" The two files share no record, so what F{seam['from_part']} "
                           "did not carry over cannot be determined.")
        if seam.get('parallel'):
            n = seam['parallel_user_turns']
            return text + (f" F{seam['from_part']} kept going beside it: "
                           f"L{seam['parallel_first_line']}-L{seam['parallel_last_line']} "
                           f"({n} user turn{'s' if n != 1 else ''}) is not in F{seam['to_part']}; "
                           "both are shown.")
        n = seam['not_carried_user_turns']
        if seam['not_carried_rows']:
            span = f"L{seam['not_carried_first_line']}-L{seam['not_carried_last_line']}"
            what = (f"{n} user turn{'s' if n != 1 else ''}" if n else "no user turn")
            text += (f" F{seam['from_part']} {span} ({what}) was not carried into F{seam['to_part']}"
                     + (", and the message was sent again almost unchanged at its start." if seam['resent']
                        else "."))
        else:
            text += f" Everything in F{seam['from_part']} was carried over."
        return text

    def header(self, conversation_id=None, with_paths=True):
        """Self-describing header for a window download or a whole-window CLI snapshot.

        `with_paths=False` is for a reader that cannot open local files (a web chat): the
        files are still listed, by record id, but no local path leaves the machine.
        """
        facts = self.manifest(conversation_id)
        totals = facts['totals']
        lines = [
            "# ┌─ CONVERSATION WINDOW ────────────────────────────────────────────",
            f"# │ One Claude conversation saved as {totals['parts']} files. Each record is shown once, "
            "in order:",
            "# │ the copy a file opens with is left out, and so is what a file did not carry over.",
            "# │ [U#] counts user turns across the whole window.",
            "# │ [L#] is a line in the file named on the turn banner above it (· F<k>);",
            "# │ [F<k>:L#] names its file itself. Open that file at that line for full content.",
            "# └──────────────────────────────────────────────────────────────────",
            f"# CONVERSATION_ID: {conversation_id or ''}",
            f"# WINDOW: {totals['parts']} files, {totals['user_turns']} user turns, "
            f"{totals['first_ts'] or '?'} -> {totals['last_ts'] or '?'}",
        ]
        for part in facts['parts']:
            turns = (f"U{part['first_turn_number']}-U{part['first_turn_number'] + part['user_turns'] - 1}"
                     if part['user_turns'] else 'no user turns')
            lines.append(f"# FILE F{part['index']}{' (current)' if part['is_current'] else ''}: "
                         f"{part['id']}" + (f" {part['path']}" if with_paths else ''))
            lines.append(f"#   {part['first_ts'] or '?'} -> {part['last_ts'] or '?'} · {turns}"
                         + (f" · first message: {json.dumps(part['first_message'], ensure_ascii=False)}"
                            if part['first_message'] else ''))
        lines += [f"# SEAM: {self.describe_seam(seam)}" for seam in self.seams]
        lines += [f"# WINDOW_ISSUE: {json.dumps(issue, sort_keys=True)}" for issue in self.issues]
        return "\n".join(lines)


def build(members, parent_cut=None):
    """A `Window` for `members` (oldest first), reused while none of the files change.

    The cache holds one window per conversation (its member ids): a newer signature replaces
    the entry, so a live file that grows on every poll never piles up windows.
    """
    members = [dict(member) for member in members]
    files = tuple((m['id'], m.get('relation'), str(Path(m['path']).resolve())) for m in members)
    signature = tuple(json.dumps(claude_history.summary(path)['signature']) for _, _, path in files)
    identity = (files, parent_cut)
    with _CACHE_LOCK:
        cached = _CACHE.get(identity)
        if cached is not None and cached[0] == signature:
            _CACHE.move_to_end(identity)
            return cached[1]
    window = Window(members, parent_cut)
    with _CACHE_LOCK:
        _CACHE[identity] = (signature, window)
        _CACHE.move_to_end(identity)
        while len(_CACHE) > _CACHE_SIZE:
            _CACHE.popitem(last=False)
    return window


def own_part(window):
    """The window without the parent's part when it is a side chat's; otherwise the same window."""
    from sources import side_chat
    aside = side_chat.describe(window.parts[0]['path'], 'claude')
    if not aside or not aside['verified']:
        return window
    return build([{key: part.get(key) for key in ('id', 'relation', 'path')} for part in window.parts],
                 parent_cut=aside['cut'])
