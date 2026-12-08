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

_CACHE = OrderedDict()
_CACHE_LOCK = threading.Lock()
_CACHE_SIZE = 16

USER_BANNER_RE = re.compile(r"^(━+\s*\[U\d+\]\s+\[L\d+\]\s+USER\b.*?)(\s━+)$")
LEADING_ANCHOR_RE = re.compile(r"^\[L(\d+)\]")


def _read_row(path, row):
    with Path(path).open('rb') as stream:
        stream.seek(row['offset'])
        return normalize_record(json.loads(stream.read(row['end'] - row['offset'])))


def _user_text(path, row):
    try:
        return anchored_user_text(_read_row(path, row)) or ''
    except (OSError, ValueError):
        return ''


def _timestamp(path, row):
    try:
        value = _read_row(path, row).get('timestamp')
    except (OSError, ValueError):
        return None
    return value if isinstance(value, str) and value else None


class Window:
    """The members of one conversation, oldest first, with every row's role."""

    def __init__(self, members):
        # members: [{'id', 'relation', 'path'}] oldest first, current last.
        self.parts = [dict(member, path=str(Path(member['path']).resolve())) for member in members]
        self.values = [claude_history.summary(part['path']) for part in self.parts]
        self.issues = []
        self.roles = []         # per part: {line: 'inherited' | 'not_carried'}; absent = own
        self.origins = []       # per part: {line: 1-based part that first holds an inherited row}
        self._classify()
        self._selected = [claude_history.selected_rows(part['path'])[1] for part in self.parts]
        self.user_turns = []    # per part: own turns, the not-carried tail excluded
        for k, rows in enumerate(self._selected):
            roles = self.roles[k]
            self.user_turns.append(sum(1 for row in rows if row['user_turn'] and row['line'] not in roles))
        self.offsets = [sum(self.user_turns[:k]) for k in range(len(self.parts))]
        self.seams = [self._seam(k) for k in range(len(self.parts) - 1)]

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
            for row in value['rows']:
                if row['line'] > cut and row['line'] not in roles:
                    roles[row['line']] = 'not_carried'

    def role(self, k, line):
        return self.roles[k].get(line, 'own')

    def origin(self, k, line):
        """The 1-based part that first holds an inherited row of part k, else None."""
        return self.origins[k].get(line)

    # ---- facts ---------------------------------------------------------------------
    def _seam(self, k):
        """How part k+1 follows part k (0-based k)."""
        nxt = self.parts[k + 1]
        cut = self._carried_cut[k]
        rows = self._selected[k]
        dropped = [row for row in rows if self.roles[k].get(row['line']) == 'not_carried']
        dropped_users = [row for row in dropped if row['user_turn']]
        seam = {'from_part': k + 1, 'to_part': k + 2, 'relation': nxt.get('relation'),
                'proven': cut is not None,
                'not_carried_user_turns': len(dropped_users),
                'not_carried_rows': len(dropped),
                'not_carried_first_line': dropped[0]['line'] if dropped else None,
                'not_carried_last_line': dropped[-1]['line'] if dropped else None,
                'has_reply': any(row['type'] == 'assistant' for row in dropped),
                'resent': False,
                'repeated_rows': sum(1 for role in self.roles[k + 1].values() if role == 'inherited'),
                'repeated_later_rows': self._late_repeats(k + 1)}
        if dropped_users:
            first_new = next((row for row in self._selected[k + 1]
                              if row['user_turn'] and self.role(k + 1, row['line']) == 'own'), None)
            if first_new is not None:
                before = _user_text(self.parts[k]['path'], dropped_users[-1])[:RESENT_COMPARE_CHARS]
                after = _user_text(nxt['path'], first_new)[:RESENT_COMPARE_CHARS]
                seam['resent'] = bool(before and after) and (
                    difflib.SequenceMatcher(None, before, after).ratio() >= RESENT_RATIO)
        return seam

    def _late_repeats(self, k):
        """Inherited rows after the first own row: a copy in the middle of the file."""
        rows = [row for row in self._selected[k] if row['uuid']]
        first_own = next((row['line'] for row in rows if self.role(k, row['line']) == 'own'), None)
        if first_own is None:
            return 0
        return sum(1 for row in rows if row['line'] > first_own
                   and self.role(k, row['line']) == 'inherited' and row['type'] in RENDERED_TYPES)

    def part_facts(self, k):
        part, rows = self.parts[k], self._selected[k]
        own = [row for row in rows if self.role(k, row['line']) == 'own' and row['uuid']]
        first_user = next((row for row in own if row['user_turn']), None)
        first_message = _user_text(part['path'], first_user) if first_user else ''
        counts = {'own': 0, 'inherited': 0, 'not_carried': 0}
        for row in rows:
            if row['uuid']:
                counts[self.role(k, row['line'])] += 1
        return {'index': k + 1, 'id': part['id'], 'relation': part.get('relation'),
                'path': part['path'], 'is_current': k == len(self.parts) - 1,
                'first_ts': _timestamp(part['path'], own[0]) if own else None,
                'last_ts': _timestamp(part['path'], own[-1]) if own else None,
                'user_turns': self.user_turns[k],
                'first_turn_number': self.offsets[k] + 1 if self.user_turns[k] else None,
                'first_message': (first_message[:FIRST_MESSAGE_CHARS] +
                                  ('…' if len(first_message) > FIRST_MESSAGE_CHARS else '')),
                'rows': counts}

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
        value, rows = claude_history.selected_rows(part['path'])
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

    def header(self, conversation_id=None):
        """Self-describing header for a window download or a whole-window CLI snapshot."""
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
                         f"{part['id']} {part['path']}")
            lines.append(f"#   {part['first_ts'] or '?'} -> {part['last_ts'] or '?'} · {turns}"
                         + (f" · first message: {json.dumps(part['first_message'], ensure_ascii=False)}"
                            if part['first_message'] else ''))
        lines += [f"# SEAM: {self.describe_seam(seam)}" for seam in self.seams]
        lines += [f"# WINDOW_ISSUE: {json.dumps(issue, sort_keys=True)}" for issue in self.issues]
        return "\n".join(lines)


def build(members):
    """A `Window` for `members` (oldest first), reused while none of the files change."""
    members = [dict(member) for member in members]
    key = tuple((m['id'], m.get('relation'), str(Path(m['path']).resolve()),
                 json.dumps(claude_history.summary(m['path'])['signature'])) for m in members)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None:
            _CACHE.move_to_end(key)
            return cached
    window = Window(members)
    with _CACHE_LOCK:
        _CACHE[key] = window
        while len(_CACHE) > _CACHE_SIZE:
            _CACHE.popitem(last=False)
    return window
