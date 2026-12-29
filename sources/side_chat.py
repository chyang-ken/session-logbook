"""A side chat is exported as itself, with a pointer back to the session it was opened from.

Codex Desktop and Claude Desktop both let a person open a side chat beside a running
session. The model receives the parent's history, but the conversation is a separate one, so
an export that opens with the whole parent buries the few turns the person wanted to hand on.
Every export therefore holds, by default:

- the side chat's own records;
- a pointer: which session it left, where, and which local file holds the earlier part;
- the parent's last exchange before the branch point, quoted, so the opening question makes
  sense on its own.

`with_parent` asks for the parent's part as well. User forks are not handled here.

The two clients store the parent's part differently. A Codex side chat's file holds only its
own records (`codex_history.export_scope`). A Claude side chat's file opens with a copy of the
parent's records, so the branch point has to be found. Two facts can prove it: a copied record
keeps the `sessionId` it was written under, and its `uuid` is still in the parent's own file.
A rewind inside the side chat re-stamps the copy, which leaves only the second. When the facts
disagree, or the copy is not one leading run, nothing is cut: the export holds the whole file
and says why. See docs/decisions/2026-12-28-side-chat-exports.md.
"""
from collections import OrderedDict
import json
from pathlib import Path
import re
import threading

# Each side of the quoted exchange is cut here; the pointer names the file with the rest.
QUOTE_CHARS = 4_000

REASONS = {
    'no_copied_records': 'no record in this file could be matched to the parent session',
    'copy_not_contiguous': "the parent's records are not one continuous run at the start of the file",
    'evidence_disagrees': 'records written in this side chat also appear in the parent session',
    'unreadable': 'the history could not be read while it was being written',
}


# ───────────────────────── Claude ─────────────────────────

def _find_record(path, record_id):
    """A sibling transcript by id: same project folder first, then the other projects."""
    direct = path.parent / f'{record_id}.jsonl'
    if direct.is_file():
        return direct
    return next((p for p in sorted(path.parent.parent.glob(f'*/{record_id}.jsonl')) if p.is_file()), None)


def _summary(path, attempts=3):
    from sources import claude_history
    for attempt in range(attempts):
        try:
            return claude_history.summary(path)
        except ValueError:  # it grew while being indexed; a fresh attempt reads the new file
            if attempt == attempts - 1:
                raise


def _leading_run(flags):
    """How many leading flags are set, or None when a later one is set too."""
    count = next((i for i, flag in enumerate(flags) if not flag), len(flags))
    return None if any(flags[count:]) else count


_STAMP = re.compile(rb'"sessionId":"([^"\\\\]+)"')


_STAMPS = OrderedDict()  # path -> (last row read, {line: sessionId}); a transcript only grows


def _stamps(path, rows):
    """{line: sessionId} for these `summary()` rows of one transcript.

    A line that names one id only is read without parsing it: these files reach hundreds of
    megabytes. One that names several (a quoted record, say) is parsed for its own. A live
    file is read on from the last row, provided that row is still where it was.
    """
    key, known, start = str(path), {}, 0
    with _KNOWN_LOCK:
        last, found = _STAMPS.get(key, (None, {}))
    if last is not None and len(found) <= len(rows) and rows[len(found) - 1] == last:
        known, start = dict(found), len(found)
    with Path(path).open('rb') as stream:
        for row in rows[start:]:
            stream.seek(row['offset'])
            raw = stream.read(row['end'] - row['offset'])
            named = set(_STAMP.findall(raw))
            known[row['line']] = (named.pop().decode('utf-8', 'replace') if len(named) == 1
                                  else json.loads(raw).get('sessionId'))
    if rows:
        with _KNOWN_LOCK:
            _STAMPS[key] = (rows[-1], known)
            _STAMPS.move_to_end(key)
            while len(_STAMPS) > _KNOWN_SIZE:
                _STAMPS.popitem(last=False)
    return known


# One export asks several times (header, body, pointer). An answer holds while the side chat,
# the parent files and the app's own description of them do.
_KNOWN = OrderedDict()
_KNOWN_LOCK = threading.Lock()
_KNOWN_SIZE = 32


def _claude(path):
    from sources import claude_desktop, history_index
    path = Path(path).resolve()
    link = claude_desktop.side_chat_link(path.stem)
    if link is None:
        return None

    def signature(name):
        try:
            return tuple(history_index.signature(name))
        except (OSError, TypeError):
            return None

    parents = [_find_record(path, record_id) for record_id in link['parent_records']]
    key = (str(path), repr(link), signature(path), tuple((str(p), signature(p)) for p in parents))
    with _KNOWN_LOCK:
        if key in _KNOWN:
            _KNOWN.move_to_end(key)
            return _KNOWN[key]
    info = _read_claude(path, link)
    if info['reason'] != 'unreadable':
        with _KNOWN_LOCK:
            _KNOWN[key] = info
            while len(_KNOWN) > _KNOWN_SIZE:
                _KNOWN.popitem(last=False)
    return info


def _read_claude(path, link):
    from sources import claude_history
    info = {'kind': 'side_chat', 'source': 'claude', 'session_id': None,
            'conversation_id': link['parent_conversation_id'], 'title': link['parent_title'],
            'verified': False, 'reason': None, 'cut': None, 'files': [], 'exchange': None}
    # A parent the Desktop app no longer describes is still named by the copied stamps.
    info['session_id'] = link['parent_records'][-1] if link['parent_records'] else None
    try:
        value = _summary(path)
        # One stamp in the file means nothing kept a foreign one; skip reading it again.
        rows = [row for row in value['rows'] if row['uuid']]
        stamps = _stamps(path, rows) if len(value['session_ids']) > 1 else {}
    except (OSError, ValueError):
        return dict(info, reason='unreadable')
    own_ids = set(link['records'])
    foreign = [stamps.get(row['line']) not in own_ids and bool(stamps.get(row['line'])) for row in rows]
    candidates = list(link['parent_records'])
    for row, flag in zip(rows, foreign):
        if flag and stamps[row['line']] not in candidates:
            candidates.insert(0, stamps[row['line']])

    parents = []  # (record id, path, {uuid: line}), the record to prefer last
    for record_id in candidates:
        found = _find_record(path, record_id)
        if found is None:
            continue
        try:
            parent = _summary(found)
        except (OSError, ValueError):
            continue
        parents.append((record_id, found, {r['uuid']: r['line'] for r in parent['rows'] if r['uuid']}))
    held = [any(row['uuid'] in lines for _, _, lines in parents) for row in rows]

    by_stamp, by_uuid = _leading_run(foreign), _leading_run(held)
    if by_stamp is None or (not any(foreign) and by_uuid is None):
        return dict(info, reason='copy_not_contiguous')
    count = by_stamp or by_uuid
    if not count:
        return dict(info, reason='no_copied_records')
    if any(held[count:]):
        return dict(info, reason='evidence_disagrees')

    info.update(verified=True, cut=rows[count - 1]['line'])
    # Point at the parent file that holds the last copied record it can hold.
    for row in reversed(rows[:count]):
        holder = next((p for p in reversed(parents) if row['uuid'] in p[2]), None)
        if holder:
            info['session_id'] = holder[0]
            info['files'] = [{'path': str(holder[1]), 'session_id': holder[0],
                              'first_line': 1, 'last_line': holder[2][row['uuid']]}]
            break
    else:
        info['session_id'] = stamps.get(rows[count - 1]['line']) or info['session_id']
    _, selected, _ = claude_history.selected(path)
    info['exchange'] = _claude_exchange(path, [r for r in selected if r['line'] <= info['cut']])
    return info


def _claude_exchange(path, rows):
    """The last thing a person said in these rows, and the last reply after it."""
    from sources import claude_messages
    from sources.claude_text import anchored_user_text, normalize_record

    def record(row):
        with Path(path).open('rb') as stream:
            stream.seek(row['offset'])
            return normalize_record(json.loads(stream.read(row['end'] - row['offset'])))

    reply = None
    for row in reversed(rows):
        if row['type'] == 'assistant' and reply is None:
            value = record(row)
            if (value.get('message') or {}).get('model') == '<synthetic>':
                continue  # a line the client wrote to close a turn, not a reply
            blocks = claude_messages.parse([(row['line'], value)])['records'][0].get('blocks') or []
            text = '\n'.join(b['text'] if b['kind'] == 'text' else b['message']['text'] for b in blocks
                             if b['kind'] == 'text' or (b['kind'] == 'tool' and b['message']
                                                        and b['message']['audience'] == 'human')).strip()
            if text:
                reply = {'text': text, 'timestamp': value.get('timestamp') or ''}
        elif row['user_turn']:
            value = record(row)
            text = anchored_user_text(value) or ''
            if text.lstrip().startswith('<side-sessions-event>'):
                continue  # the app reporting on other sessions, not a person
            return {'user': {'text': text, 'timestamp': value.get('timestamp') or ''}, 'assistant': reply}
    return None


def own_records(path, info, first=0):
    """The side chat's own `(line, record)` pairs, its `[U#]` numbered from 1."""
    from sources import claude_history
    value, rows = claude_history.selected_rows(path)
    if int(first) > value['physical_lines'] or int(first) < 0:
        raise ValueError('cursor is outside current source; reconcile context')
    kept, number = [], 0
    for row in rows:
        if row['line'] <= info['cut']:
            continue
        number += int(row['user_turn'])
        if row['line'] >= int(first):
            kept.append(dict(row, user_turn_number=number))
    return claude_history.read_rows(path, kept, value)


def own_overlap(path, info, sources):
    """The `describe()` sources that share one of the side chat's own records.

    Every other side chat of the same parent shares the parent's part; listing them all says
    nothing about this one.
    """
    own = {r['uuid'] for r in _summary(Path(path).resolve())['rows'] if r['uuid'] and r['line'] > info['cut']}
    return [f for f in sources if f['relation'] == 'selected'
            or any(r['uuid'] in own for r in _summary(Path(f['path']))['rows'])]


# ───────────────────────── Codex ─────────────────────────

def _codex(path):
    from sources import codex, codex_history
    if not (codex._read_session_meta(path) or {}).get('history_base'):
        return None
    return codex_info(codex_history.export_scope(path, codex_history.load(path)))


def codex_info(scope):
    """The same description from an `export_scope()` answer; None unless it is a side chat."""
    branch = (scope or {}).get('branch')
    if not branch or branch['kind'] != 'side_chat':
        return None
    return {**branch, 'source': 'codex', 'conversation_id': None, 'title': None, 'verified': True,
            'reason': None, 'cut': None, 'files': scope['parent_history']['files'],
            'exchange': scope.get('last_exchange')}


def codex_exchange(records):
    """The last exchange in a parent's effective records."""
    from sources import codex
    from sources.anchored_transcript import _codex_user_parts, _msg_text
    reply = None
    for entry in reversed(records):
        row = entry['record']
        payload = row.get('payload') or {}
        if row.get('type') != 'response_item' or payload.get('type') != 'message':
            continue
        if payload.get('role') == 'assistant' and reply is None:
            text = _msg_text(payload.get('content')).strip()
            if text:
                reply = {'text': text, 'timestamp': row.get('timestamp') or ''}
        elif payload.get('role') == 'user' and not codex._side_boundary(payload):
            text = _codex_user_parts(payload.get('content'))[1].strip()
            if text:
                return {'user': {'text': text, 'timestamp': row.get('timestamp') or ''}, 'assistant': reply}
    return None


# ───────────────────────── Shared ─────────────────────────

def describe(path, source):
    """What an export needs to know about a side chat; None for every other session."""
    if source == 'claude':
        return _claude(path)
    if source == 'codex':
        return _codex(path)
    return None


def public(info):
    """The fields an API or the CLI reports: no quoted text."""
    keys = ('kind', 'session_id', 'conversation_id', 'title', 'verified', 'reason')
    facts = {key: info[key] for key in keys}
    return {**facts, 'first_line': info['cut'] + 1 if info['cut'] else None, 'parent_files': info['files']}


def sentence(info, with_parent=False):
    """The pointer every surface prints: which session, where it left, what is left out."""
    from sources import codex_history
    if info['source'] == 'codex':
        if not with_parent:
            return codex_history.branch_sentence(info)
        return (f"This session is a side chat of Codex session {info['session_id']}. That session's part "
                "is included here at your request and comes first; it is not this side chat's own work.")
    parent = info['session_id'] or info['conversation_id'] or 'that was not recorded'
    title = f" (\"{info['title']}\")" if info['title'] else ''
    text = f"This session is a side chat of Claude Code session {parent}{title}"
    if not info['verified']:
        return (text + f". Where it left that session could not be determined: {REASONS[info['reason']]}. "
                "The whole file is included, so the earlier part belongs to that session.")
    if with_parent:
        return (text + f". That session's part is included here at your request: it is L1-L{info['cut']}, "
                "and the side chat's own records follow it.")
    at = f", opened after line {info['files'][0]['last_line']} of its log" if info['files'] else ''
    return (text + at + '. Everything before that point belongs to that session and is not included '
            'here; open that session to read it.')


def location(info):
    """Where the earlier part can be read on this computer."""
    if not info['files']:
        return "That session's log was not found on this computer."
    return 'The earlier part is on this computer: ' + '; '.join(
        f"{f['path']} L{f['first_line']}-L{f['last_line']}" for f in info['files']) + '.'


def quoted_exchange(info):
    """The parent's last exchange as a quoted block, or '' when there is none to show.

    Every quoted line starts with `> `, so nothing in it can be read as a turn or an anchor of
    this session.
    """
    exchange = info['exchange'] if info and info['verified'] else None
    if not exchange:
        return ''

    def quote(message):
        text = message['text']
        if len(text) > QUOTE_CHARS:
            text = text[:QUOTE_CHARS] + f' …[+{len(text) - QUOTE_CHARS} chars truncated]'
        return '\n'.join('> ' + line for line in text.splitlines())

    user, reply = exchange['user'], exchange['assistant']
    lines = ['--- Last exchange in the parent session before this side chat (for context) ---',
             f"PARENT USER {user['timestamp'][:19]}".rstrip() + ':', quote(user)]
    lines += ([f"PARENT ASSISTANT {reply['timestamp'][:19]}".rstrip() + ':', quote(reply)] if reply else
              ['PARENT ASSISTANT: no reply yet when the side chat was opened.'])
    return '\n'.join(lines + ['--- The side chat starts here ---'])


def preface(info, with_parent=False, with_paths=True):
    """Pointer, place and quoted exchange: what goes above a side chat with no digest header.

    `with_paths=False` is for a copy that leaves the machine, where a local path means nothing.
    """
    if with_parent or not info['verified']:
        return sentence(info, with_parent)
    return '\n'.join(part for part in (sentence(info), location(info) if with_paths else '', quoted_exchange(info)) if part)
